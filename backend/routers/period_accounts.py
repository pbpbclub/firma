"""Owner reports using the finance agent's historical accounting definitions."""
import sqlite3
from contextlib import closing
from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query

from db import FINANCE_DB, ANALYTICS_DB
import textsearch
from privacy import require_owner

router = APIRouter(dependencies=[Depends(require_owner)])
EXPENSES = ("salary", "materials", "rent", "logistics", "equipment", "marketing", "tax", "bank_fee", "other")


def read_db(path):
    conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=15)
    conn.row_factory = sqlite3.Row
    return conn


@router.get("/period")
def period(report: Literal["dds", "pl"], date_from: date, date_to: date):
    if date_to < date_from:
        raise HTTPException(422, "Конец периода раньше начала")
    bounds = (date_from.isoformat(), date_to.isoformat())
    with closing(read_db(FINANCE_DB)) as conn:
        if report == "dds":
            rows = conn.execute("""SELECT bank, account, direction, SUM(amount) amount, COUNT(*) count
                                 FROM transactions WHERE date BETWEEN ? AND ?
                                 GROUP BY bank, account, direction ORDER BY bank, account, direction""", bounds)
            detail = [dict(r) for r in rows]
            income = sum(r["amount"] for r in detail if r["direction"] == "in")
            expense = sum(r["amount"] for r in detail if r["direction"] == "out")
        else:
            conn.execute("ATTACH DATABASE ? AS ana", (ANALYTICS_DB.as_uri() + "?mode=ro",))
            rows = conn.execute("""SELECT CASE WHEN c.tx_id IS NOT NULL THEN c.category
                                      WHEN t.direction='in' THEN 'income' ELSE 'other' END category,
                                      SUM(t.amount) amount FROM transactions t
                                   LEFT JOIN ana.tx_categories c ON c.tx_id=t.id
                                   WHERE t.date BETWEEN ? AND ? GROUP BY 1 ORDER BY 1""", bounds)
            detail = [dict(r) for r in rows]
            income = sum(r["amount"] for r in detail if r["category"] == "income")
            expense = sum(r["amount"] for r in detail if r["category"] in EXPENSES)
    return dict(report=report, date_from=date_from, date_to=date_to, income=income,
                expense=expense, net=income-expense, rows=detail)


@router.get("/order-cost-detail")
def order_cost_detail(order_number: str = Query(pattern=r"^ORD-[0-9]+$"), offset: int = Query(0, ge=0)):
    base = FINANCE_DB.parent
    with closing(read_db(base / "delivery.db")) as delivery, closing(read_db(base / "design_costs.db")) as design:
        shipments = delivery.execute("""SELECT claim_id,date,status,cost,expense_id FROM yd_deliveries
                            WHERE order_id=? ORDER BY date,claim_id LIMIT 100 OFFSET ?""", (order_number, offset))
        sessions = design.execute("""SELECT id,work_date,model,hours,usd,usd_rate,rub,expense_id FROM design_sessions
                            WHERE order_number=? ORDER BY work_date,id LIMIT 100 OFFSET ?""", (order_number, offset))
        return {"order": order_number, "delivery": [dict(r) for r in shipments],
                "design": [dict(r) for r in sessions], "offset": offset}


@router.get("/contractor-history")
def contractor_history(name: str = Query(min_length=1), offset: int = Query(0, ge=0)):
    with closing(read_db(ANALYTICS_DB)) as conn:
        rows = conn.execute("""SELECT c.id contractor_id,c.name,e.* FROM contractors c
                              LEFT JOIN contractor_events e ON e.contractor_id=c.id
                              WHERE instr(lower(c.name),lower(?)) OR c.id=?
                              ORDER BY c.id,e.happened_at DESC,e.id LIMIT 100 OFFSET ?""", (name,name,offset))
        return [dict(row) for row in rows]


@router.get("/period-transactions")
def period_transactions(date_from: date, date_to: date, account: str | None = None,
                        search: str | None = None, direction: Literal["in", "out"] | None = None,
                        category: str | None = None, allocated: bool | None = None,
                        offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=500),
                        amount_min: float | None = None, amount_max: float | None = None,
                        with_allocation: bool = False):
    """Source bank rows for both legacy reports. Offset counts rows after all filters.

    11.12.2026 (MCP find_transactions): amount_min/amount_max; поиск — все слова запроса в
    контрагенте+назначении без учёта регистра (textsearch); with_allocation — у строки
    `allocated_to`: подписи карты разноски (alloc_map), пусто = не разнесена."""
    if date_to < date_from:
        raise HTTPException(422, "Конец периода раньше начала")
    allocation = {}
    if allocated is not None or with_allocation:
        from alloc_map import build
        result = build(with_transactions=False)
        if result["degraded"]:
            raise HTTPException(503, "Карта разноски неполна")
        allocation = result["map"]
    clauses = ["t.date BETWEEN ? AND ?"]
    params = [date_from.isoformat(), date_to.isoformat()]
    for column, value in (("t.account", account), ("t.direction", direction)):
        if value is not None:
            clauses.append(column + "=?")
            params.append(value)
    for op, value in ((">=", amount_min), ("<=", amount_max)):
        if value is not None:
            clauses.append(f"t.amount {op} ?")
            params.append(value)
    with closing(read_db(FINANCE_DB)) as conn:
        conn.execute("ATTACH DATABASE ? AS ana", (ANALYTICS_DB.as_uri() + "?mode=ro",))
        if search:
            textsearch.install(conn)
            cond, toks = textsearch.sql_match(search, ["t.counterparty", "t.purpose"])
            clauses.append(cond)
            params.extend(toks)
        grouping = "CASE WHEN c.tx_id IS NOT NULL THEN c.category WHEN t.direction='in' THEN 'income' ELSE 'other' END"
        if category is not None:
            clauses.append(grouping + "=?")
            params.append(category)
        query = f"""SELECT t.id,t.date,t.account,t.bank,t.direction,t.amount,t.counterparty,t.purpose,
                    {grouping} category FROM transactions t LEFT JOIN ana.tx_categories c ON c.tx_id=t.id
                    WHERE {' AND '.join(clauses)} ORDER BY t.date DESC,t.id DESC"""
        if allocated is None:
            rows = [dict(row) for row in conn.execute(query + " LIMIT ? OFFSET ?", (*params,limit+1,offset))]
        else:
            from itertools import islice
            matches = (dict(row) for row in conn.execute(query, params)
                       if bool(allocation.get(f"bank:{row['id']}")) == allocated)
            rows = list(islice(matches,offset,offset+limit+1))
    items = rows[:limit]
    if with_allocation:
        for row in items:
            row["allocated_to"] = [entry.get("label") for entry in allocation.get(f"bank:{row['id']}") or []]
    return {"items": items, "next_offset": offset+limit if len(rows)>limit else None}

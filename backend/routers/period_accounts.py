"""Owner reports using the finance agent's historical accounting definitions."""
import sqlite3
from contextlib import closing
from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query

from db import FINANCE_DB, ANALYTICS_DB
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

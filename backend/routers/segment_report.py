"""Отчёт по направлениям бизнеса: кассовый P&L и ДДС по сегментам/видам/брендам (ТЗ Баффета 11.12.2026).

Методика (отдаётся в ответе полем `method`, чтобы цифры можно было проверить):
- заказ → (activity, brand, segment) по segments.segment_of; бренд в канон (MeRA → MèRA);
- доход — платежи клиентов (`payments.paid_at` в периоде);
- расход — расходы по заказам (`expenses.expense_date` в периоде). Оплаченные обязательства,
  НЕ покрытые расходом (инвариант «одна оплата = один факт», тот же NOT EXISTS, что в
  _plan_fact), даты не имеют: при периоде они идут отдельным полем `undated_paid_obligations`,
  без периода — входят в расход;
- прибыль = доход − расход (кассовая, без УСН и накладных);
- дебиторка и обязательства — снимок на сегодня: правило дебиторки finance.get_debtors
  (выручка _margin − оплачено, живые заказы), остаток обязательств — obligations.open_rest_by_order;
- заказы — не архивные и не отменённые; средний чек — средняя выручка (_margin) заказов,
  по которым были платежи в периоде (без периода — всех учтённых заказов);
- транзит — отдельный сегмент, в operating (операционные итоги) не входит.
Своей формулы выручки/долга тут нет: _margin, open_rest_by_order и NOT EXISTS — общие.
"""
import logging
import sqlite3
from datetime import date
from typing import Literal, Optional

from fastapi import APIRouter, HTTPException, Query

import obligations
from db import get_production
from segments import SEGMENTS, SEGMENT_AXES, OPERATING, METHOD, brand_canon, segment_of

router = APIRouter()
logger = logging.getLogger(__name__)

_UNCOVERED = """NOT EXISTS (SELECT 1 FROM expenses e WHERE e.order_id = c.order_id AND (
        e.creditor_id = c.id
     OR (e.finance_tx_id  IS NOT NULL AND e.finance_tx_id  = c.finance_tx_id)
     OR (e.zenmoney_tx_id IS NOT NULL AND e.zenmoney_tx_id = c.zenmoney_tx_id)))"""


def _cols(conn, table) -> set:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def _check_filters(conn, activity: Optional[str], brand: Optional[str]) -> None:
    """Неизвестный вид или бренд — 400 со списком, а не нулевой отчёт («денег нет»).

    Допустимо то, что отчёт может показать ключом группы: справочник, значения из самих
    заказов (в т.ч. выпавшие из справочника) и оси сегментов общих расходов."""
    from routers.activities import codes
    from routers.orders import _valid_brands
    if activity:
        known = codes(conn) | {a for a, _ in SEGMENT_AXES.values()} | {
            r[0] for r in conn.execute("SELECT DISTINCT activity FROM orders WHERE COALESCE(activity,'') != ''")}
        if activity not in known:
            raise HTTPException(400, f"Неизвестный вид activity={activity}; допустимо: {', '.join(sorted(known))}")
    canon = brand_canon(brand)
    if canon is not None and canon != "none":
        known = _valid_brands(conn) | {
            brand_canon(r[0]) for r in conn.execute("SELECT DISTINCT brand FROM orders WHERE TRIM(COALESCE(brand,'')) != ''")}
        if canon not in known:
            raise HTTPException(400, f"Неизвестный бренд brand={brand}; допустимо: {', '.join(sorted(known))}, none")


def build(conn, date_from: Optional[str], date_to: Optional[str], view: str = "pnl",
          group_by: str = "segment", activity: Optional[str] = None, brand: Optional[str] = None,
          segment: Optional[str] = None) -> dict:
    from routers.orders import _margin, _transit_facts, _discounts, _extras_totals

    _check_filters(conn, activity, brand)
    period = bool(date_from or date_to)
    lo, hi = date_from or "0000-00-00", date_to or "9999-12-31"
    want_brand = None if brand is None else ("" if brand == "none" else brand_canon(brand))

    orders = {}
    for o in conn.execute("SELECT id, number, title, status, archived, settled_at, activity, brand, "
                          "price_plan, cost_plan FROM orders").fetchall():
        act = o["activity"] or "production"
        br = brand_canon(o["brand"])
        seg = segment_of(act, br)
        if activity and act != activity:
            continue
        if want_brand is not None and (br or "") != want_brand:
            continue
        if segment and seg != segment:
            continue
        key = {"segment": seg, "activity": act, "brand": br or "none"}[group_by]
        orders[o["id"]] = {"row": o, "key": key, "segment": seg}

    def slot(groups, key):
        if key not in groups:
            groups[key] = {"key": key, "income": 0.0, "expense": 0.0, "undated_paid_obligations": 0.0,
                           "general_expense": 0.0, "receivables": 0.0, "obligations_open": 0.0, "transit_fact_cost": 0.0, "orders_count": 0,
                           "orders_paid": 0, "_rev_paid": 0.0,
                           "in_by_channel": {}, "out_by_channel": {}}
            if group_by == "segment":
                groups[key]["label"] = SEGMENTS.get(key, key)
        return groups[key]

    groups: dict = {}
    buckets: dict = {}   # operating / transit — независимо от group_by

    def slots(o):
        return (slot(groups, o["key"]), slot(buckets, "transit" if o["segment"] == "transit" else "operating"))

    pay_cols = _cols(conn, "payments")
    zen_pay = "zenmoney_tx_id" in pay_cols
    paid_orders: set = set()
    for p in conn.execute(
            "SELECT order_id, amount, bank_tx_id" + (", zenmoney_tx_id" if zen_pay else "")
            + " FROM payments WHERE order_id IS NOT NULL AND substr(paid_at,1,10) BETWEEN ? AND ?", (lo, hi)):
        o = orders.get(p["order_id"])
        if not o:
            continue
        ch = "bank" if p["bank_tx_id"] else ("zen" if zen_pay and p["zenmoney_tx_id"] else "manual")
        for g in slots(o):
            g["income"] += p["amount"] or 0
            g["in_by_channel"][ch] = g["in_by_channel"].get(ch, 0) + (p["amount"] or 0)
        paid_orders.add(p["order_id"])

    for e in conn.execute(
            "SELECT order_id, amount, finance_tx_id, zenmoney_tx_id FROM expenses "
            "WHERE order_id IS NOT NULL AND substr(expense_date,1,10) BETWEEN ? AND ?", (lo, hi)):
        o = orders.get(e["order_id"])
        if not o:
            continue
        ch = "bank" if e["finance_tx_id"] else ("zen" if e["zenmoney_tx_id"] else "manual")
        for g in slots(o):
            g["expense"] += e["amount"] or 0
            g["out_by_channel"][ch] = g["out_by_channel"].get(ch, 0) + (e["amount"] or 0)

    # Общие расходы, явно отнесённые к сегменту (expenses.segment, 12.12.2026): отклики
    # Профи.ру под MèRA design и т.п. Не отнесённые (NULL) и выводы владельца сюда не идут.
    if "segment" in _cols(conn, "expenses"):
        for e in conn.execute(
                "SELECT segment, amount, finance_tx_id, zenmoney_tx_id FROM expenses "
                "WHERE order_id IS NULL AND segment IS NOT NULL AND COALESCE(purpose,'') != 'owner_draw' "
                "AND substr(expense_date,1,10) BETWEEN ? AND ?", (lo, hi)):
            seg = e["segment"]
            act, br = SEGMENT_AXES.get(seg, ("unclassified", None))
            if activity and act != activity:
                continue
            if want_brand is not None and (br or "") != want_brand:
                continue
            if segment and seg != segment:
                continue
            key = {"segment": seg, "activity": act, "brand": br or "none"}[group_by]
            ch = "bank" if e["finance_tx_id"] else ("zen" if e["zenmoney_tx_id"] else "manual")
            for g in (slot(groups, key), slot(buckets, "transit" if seg == "transit" else "operating")):
                g["expense"] += e["amount"] or 0
                g["general_expense"] += e["amount"] or 0
                g["out_by_channel"][ch] = g["out_by_channel"].get(ch, 0) + (e["amount"] or 0)

    for c in conn.execute(f"SELECT c.order_id, c.paid FROM creditors c WHERE c.order_id IS NOT NULL "
                          f"AND COALESCE(c.paid,0) > 0 AND {_UNCOVERED}"):
        o = orders.get(c["order_id"])
        if not o:
            continue
        for g in slots(o):
            if period:
                g["undated_paid_obligations"] += c["paid"] or 0
            else:
                g["expense"] += c["paid"] or 0
                g["out_by_channel"]["obligation"] = g["out_by_channel"].get("obligation", 0) + (c["paid"] or 0)

    # снимки: выручка, дебиторка, обязательства, число заказов
    tfacts, discounts, extras = _transit_facts(conn), _discounts(conn), _extras_totals(conn)
    paid_all = {r[0]: r[1] or 0 for r in conn.execute(
        "SELECT order_id, SUM(amount) FROM payments WHERE order_id IS NOT NULL GROUP BY order_id")}
    rest = obligations.open_rest_by_order(conn, list(orders)) if orders else {}

    def _snapshot(g, oid, r, rev, live):
        if (r["activity"] or "") == "transit":
            g["transit_fact_cost"] += (tfacts.get(oid) or {}).get("fact") or 0
        if live:
            g["orders_count"] += 1
            g["obligations_open"] += rest.get(oid, 0)
            in_debt = (r["settled_at"] is None and r["status"] != "awaiting_payment"
                       and (r["status"] in ("in_production", "completed") or paid_all.get(oid, 0) > 0))
            if in_debt:
                g["receivables"] += max(rev - paid_all.get(oid, 0), 0)
        if (oid in paid_orders) if period else live:
            g["orders_paid"] += 1
            g["_rev_paid"] += rev
    for oid, o in orders.items():
        r = o["row"]
        live = not r["archived"] and r["status"] != "cancelled"
        if not live and oid not in paid_orders:
            continue
        rev = _margin(conn, oid, r["price_plan"], r["cost_plan"], transit_facts=tfacts,
                      discounts=discounts, extras=extras)["revenue"] or 0
        for g in slots(o):
            _snapshot(g, oid, r, rev, live)

    def finish(g):
        out = {k: (round(v, 2) if isinstance(v, float) else v) for k, v in g.items() if not k.startswith("_")}
        out["profit"] = round(g["income"] - g["expense"], 2)
        out["avg_check"] = round(g["_rev_paid"] / g["orders_paid"], 2) if g["orders_paid"] else None
        out["in_by_channel"] = {k: round(v, 2) for k, v in g["in_by_channel"].items()}
        out["out_by_channel"] = {k: round(v, 2) for k, v in g["out_by_channel"].items()}
        if view == "pnl":
            out.pop("in_by_channel"), out.pop("out_by_channel")
        else:
            out["net_flow"] = out["profit"]
        return out

    order_keys = list(SEGMENTS) if group_by == "segment" else sorted(groups)
    rows = [finish(groups[k]) for k in order_keys if k in groups]
    empty = slot({}, "x")
    op = finish(buckets.get("operating") or empty)
    tr = finish(buckets["transit"]) if "transit" in buckets else None
    all_ = finish(_merge(buckets.values()) if buckets else empty)
    for t in (op, tr, all_):
        if t:
            t.pop("key", None); t.pop("label", None)

    result = {"view": view, "group_by": group_by, "date_from": date_from, "date_to": date_to,
              "filters": {"activity": activity, "brand": brand, "segment": segment},
              "groups": rows, "operating": op, "transit": tr, "all": all_,
              "method": METHOD + " Доход — платежи клиентов по дате; расход — расходы по заказам по дате; "
                        "оплаченные обязательства без покрывающего расхода даты не имеют — при периоде "
                        "они в undated_paid_obligations, без периода — в расходе. Дебиторка и обязательства — "
                        "снимок на сегодня. general_expense — общие расходы без заказа, явно отнесённые к сегменту "
                        "(expenses.segment), по дате; входят в expense. Средний чек — средняя выручка заказов с платежами в периоде. "
                        "transit_fact_cost — выплаты контрагентам транзита за всё время (_transit_facts: расходы + "
                        "zm_links), без даты; для маржи транзита сверяй с ним, а не только с expense."}
    if view == "dds":
        # None без периода — штатно; None при bank_unavailable=true — выписка не прочитана
        bank = _unallocated_bank(conn, lo, hi) if period else None
        result["unallocated_bank"] = bank
        result["bank_unavailable"] = period and bank is None
    return result


def _merge(gs) -> dict:
    out = None
    for g in gs:
        if out is None:
            out = {k: (dict(v) if isinstance(v, dict) else v) for k, v in g.items()}
            continue
        for k, v in g.items():
            if isinstance(v, dict):
                for ck, cv in v.items():
                    out[k][ck] = out[k].get(ck, 0) + cv
            elif isinstance(v, (int, float)) and k != "key":
                out[k] += v
    return out


def _unallocated_bank(conn, lo: str, hi: str) -> Optional[dict]:
    """Движения р/с периода, не привязанные ни к одному заказу (ДДС мимо сегментов).

    Привязка — платёж, расход или оплаченное обязательство заказа: последнее без покрывающего
    расхода уже стоит в undated_paid_obligations. None — выписка недоступна (в лог)."""
    from db import get_finance
    linked = {str(r[0]) for r in conn.execute(
        "SELECT bank_tx_id FROM payments WHERE bank_tx_id IS NOT NULL AND order_id IS NOT NULL "
        "UNION SELECT finance_tx_id FROM expenses WHERE finance_tx_id IS NOT NULL AND order_id IS NOT NULL "
        "UNION SELECT finance_tx_id FROM creditors WHERE finance_tx_id IS NOT NULL AND order_id IS NOT NULL "
        "AND COALESCE(paid,0) > 0 "
        "UNION SELECT p.tx_id FROM creditor_payments p JOIN creditors c ON c.id = p.creditor_id "
        "WHERE p.source = 'bank' AND c.order_id IS NOT NULL")}
    fin = None
    try:
        # sqlite открывает файл лениво: недоступность базы видна и на connect, и на запросе
        fin = get_finance()
        txs = fin.execute("SELECT id, direction, amount FROM transactions WHERE date BETWEEN ? AND ?",
                          (lo, hi)).fetchall()
    except sqlite3.Error:
        logger.exception("_unallocated_bank: finance.db недоступна (%s..%s)", lo, hi)
        return None
    finally:
        if fin is not None:
            fin.close()
    out = {"in": 0.0, "out": 0.0}
    for t in txs:
        if str(t["id"]) not in linked and t["direction"] in out:
            out[t["direction"]] += t["amount"] or 0
    return {k: round(v, 2) for k, v in out.items()}


@router.get("/segments")
def segments_report(
    date_from: Optional[date] = Query(None, description="Начало периода; без периода — за всё время"),
    date_to: Optional[date] = Query(None, description="Конец периода включительно"),
    view: Literal["pnl", "dds"] = Query("pnl", description="pnl — кассовый P&L; dds — то же с разбивкой по каналам денег"),
    group_by: Literal["segment", "activity", "brand"] = Query("segment"),
    activity: Optional[str] = Query(None, description="production | design | transit"),
    brand: Optional[str] = Query(None, description="MèRA | pbpb | none (без бренда); варианты Mera канонизируются"),
    segment: Optional[Literal["mera_production", "pbpb_catalog", "mera_design", "transit", "unclassified"]] = None,
):
    if date_from and date_to and date_to < date_from:
        raise HTTPException(422, "Конец периода раньше начала")
    conn = get_production()
    try:
        return build(conn, date_from and date_from.isoformat(), date_to and date_to.isoformat(),
                     view, group_by, activity, brand, segment)
    finally:
        conn.close()

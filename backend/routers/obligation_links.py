"""Привязка УЖЕ заведённых расходов к плановым строкам заказа (поручение Баффета 24.12.2026).

Живой случай: ORD-104 — расходов на 102 898 ₽, а обязательства показывают факт 0 и остаток 167 000:
выплаты заведены без creditor_id, и по имени получателя с планом не совпадают.

Пишется ТОЛЬКО expenses.creditor_id (покрытие L1, см. obligations.coverage). Обязательство не закрывается,
paid не двигается, приёмка не признаётся, смета, суммы, settled_by и tx-ссылки остаются как были.

🔒 До фиксации сверяются себестоимость заказа и лицевые счета ВСЕХ мастеров: ссылка не имеет права сдвинуть
ни то, ни другое — иначе отказ и откат. Предпросмотр (dry_run) — та же запись с откатом; запись требует
его preview_key."""
import hashlib
import json
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from audit import audit
from auth import get_current_user
from db import get_production
from obligations import _ALIEN_PURPOSES, coverage, creditor_masters, effective_debt
from routers.zen_split import _r, _refuse

router = APIRouter()


class ObligationLink(BaseModel):
    creditor_id: str
    expense_ids: List[str]
    expected_rest: Optional[float] = None   # каким должен стать остаток строки после привязки


class LinkObligationsIn(BaseModel):
    order_id: str
    links: List[ObligationLink]
    dry_run: bool = False
    preview_key: Optional[str] = None


def _ledgers(conn) -> dict:
    from routers.ledger import _entries_bulk, _totals
    masters = [dict(r) for r in conn.execute("SELECT id, name FROM masters").fetchall()]
    bulk = _entries_bulk(conn, masters)
    return {m["name"]: _totals(bulk.get(m["id"], [])) for m in masters}


def _rests(conn, oid: str) -> dict:
    """Остаток каждой живой строки плана — той же формулой, что «Осталось потратить»."""
    cov = coverage(conn, [oid])
    return {c["id"]: {"title": c["name"], "covered": _r(cov.get(c["id"], {}).get("covered")),
                      "rest": _r(effective_debt(dict(c), cov.get(c["id"], {})))}
            for c in conn.execute("SELECT * FROM creditors WHERE order_id = ? AND status IN ('open','partial')", (oid,))}


def _check_expense(e, creditor_id: str):
    why = (("expense_linked_elsewhere", f"уже закрывает другую строку плана ({e['creditor_id']})")
           if e["creditor_id"] and e["creditor_id"] != creditor_id
           else ("expense_is_extra", "относится к допработе, а не к смете") if e["extra_id"]
           else ("expense_not_order_cost", f"не себестоимость заказа (purpose={e['purpose']})")
           if e["purpose"] in _ALIEN_PURPOSES
           else ("expense_not_paid", "принят, но не оплачен (settled_by=none) — остаток к оплате уменьшать нечем")
           if e["settled_by"] == "none" else None)
    if why:
        _refuse(409, why[0], f"Расход «{e['title']}» ({e['id']}) {why[1]}")


@router.post("/link-obligations")
def link_obligations(body: LinkObligationsIn, user=Depends(get_current_user)):
    """Связать расходы заказа с его открытыми обязательствами: всё или ничего, повтор — `already_linked`."""
    from routers.orders import _plan_fact
    cids = [l.creditor_id for l in body.links]
    eids = [i for l in body.links for i in l.expense_ids]
    if not cids or any(not l.expense_ids for l in body.links):
        _refuse(400, "empty_links", "Нужна хотя бы одна строка плана, у каждой — хотя бы один расход")
    if len(set(cids)) != len(cids) or len(set(eids)) != len(eids):
        _refuse(400, "duplicate_ids", "Строка плана или расход указаны дважды — один расход закрывает одну строку")

    conn = get_production()
    try:
        conn.execute("BEGIN IMMEDIATE")
        order = conn.execute("SELECT id, number, title FROM orders WHERE id = ? OR number = ?", (body.order_id,) * 2).fetchone()
        if not order:
            raise HTTPException(404, "Заказ не найден")
        oid = order["id"]
        creds = {r["id"]: r for r in conn.execute("SELECT * FROM creditors WHERE order_id = ?", (oid,))}
        exps = {r["id"]: r for r in conn.execute("SELECT * FROM expenses WHERE order_id = ?", (oid,))}
        lost = [i for i in cids if i not in creds] + [i for i in eids if i not in exps]
        if lost:
            _refuse(404, "not_in_order", f"Нет в заказе {order['number']}: {', '.join(lost)}")

        for l in body.links:
            c = creds[l.creditor_id]
            for i in l.expense_ids:
                _check_expense(exps[i], c["id"])
            if c["status"] not in ("open", "partial"):
                _refuse(409, "obligation_not_open", f"Строка плана «{c['name']}» ({c['id']}) — статус {c['status']}"
                                                    f" ({c['closed_reason'] or 'без причины'}), привязывать можно к открытой")
            linked = _r(sum(e["amount"] or 0 for e in exps.values()
                            if e["creditor_id"] == c["id"] or e["id"] in l.expense_ids))
            if linked > _r(c["total"]):
                _refuse(409, "over_plan", f"«{c['name']}»: расходов {linked:g} ₽ больше плана {_r(c['total']):g} ₽")

        fact, before, ledgers = _r(_plan_fact(conn, oid, 0, 0)["cost_fact"]), _rests(conn, oid), _ledgers(conn)
        todo = [(l.creditor_id, i) for l in body.links for i in l.expense_ids if not exps[i]["creditor_id"]]
        for cid, eid in todo:
            conn.execute("UPDATE expenses SET creditor_id = ? WHERE id = ?", (cid, eid))
            audit(conn, "expense", eid, "link", f"Расход «{exps[eid]['title']}» связан со строкой плана "
                                                f"«{creds[cid]['name']}»", before_row=exps[eid])
        after_fact, after = _r(_plan_fact(conn, oid, 0, 0)["cost_fact"]), _rests(conn, oid)
        if after_fact != fact:
            _refuse(409, "cost_would_change", f"Себестоимость изменилась бы с {fact:g} на {after_fact:g} ₽: у строки плана уже "
                                              "отмечена своя оплата (paid) либо заказ транзитный — не привязано")
        after_ledgers = _ledgers(conn)
        moved = sorted(n for n in ledgers if ledgers[n] != after_ledgers[n])
        if moved:
            _refuse(409, "ledger_would_change", f"Сдвинулся бы лицевой счёт: {', '.join(moved)} — не привязано")

        bound, names = creditor_masters(conn, cids), {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM masters")}
        rows = []
        for l in body.links:
            c, rest = creds[l.creditor_id], after[l.creditor_id]["rest"]
            if l.expected_rest is not None and rest != _r(l.expected_rest):
                _refuse(409, "rest_mismatch", f"«{c['name']}»: остаток получился бы {rest:g} ₽, а ожидалось {l.expected_rest:g} ₽")
            rows.append({
                "creditor_id": c["id"], "title": c["name"], "planned": _r(c["total"]), "status": c["status"],
                "covered_before": before[c["id"]]["covered"], "covered_after": after[c["id"]]["covered"],
                "rest_before": before[c["id"]]["rest"], "rest_after": rest,
                "expenses": [{"id": i, "title": exps[i]["title"], "amount": _r(exps[i]["amount"]),
                              "action": "done" if exps[i]["creditor_id"] else "link",
                              "supplier": exps[i]["supplier"], "master": names.get(exps[i]["master_id"]),
                              # план за одним мастером, расход на другом: не отказ, но показать обязаны
                              "other_master": bool(bound.get(c["id"]) and exps[i]["master_id"]
                                                   and exps[i]["master_id"] not in bound[c["id"]]),
                              "zenmoney_tx_id": exps[i]["zenmoney_tx_id"], "finance_tx_id": exps[i]["finance_tx_id"]}
                             for i in l.expense_ids]})
        # Расход мог до этого по имени гасить соседнюю строку — её остаток вырастет, молчать нельзя.
        others = [{"creditor_id": i, "title": v["title"], "rest_before": before[i]["rest"], "rest_after": v["rest"]}
                  for i, v in after.items() if i not in cids and v["rest"] != before[i]["rest"]]
        result = {"order": dict(order), "obligations": rows, "other_obligations_changed": others,
                  "plan_rest_before": _r(sum(v["rest"] for v in before.values())),
                  "plan_rest_after": _r(sum(v["rest"] for v in after.values())),
                  "cost_fact": fact, "ledger_changed": False}
        if not todo:
            conn.rollback()
            return {"status": "already_linked", **result}
        state = [[l.model_dump() for l in body.links], result, [dict(exps[i]) for i in eids], [dict(creds[i]) for i in cids]]
        key = hashlib.sha256(json.dumps(state, sort_keys=True, default=str).encode()).hexdigest()
        if body.dry_run:
            conn.rollback()
            return {"status": "preview", **result, "preview_key": key}
        if body.preview_key != key:
            _refuse(409, "preview_changed", "Данные изменились после предпросмотра (или его не было) — сделай предпросмотр заново")
        conn.commit()
        return {"status": "linked", **result}
    finally:
        conn.close()

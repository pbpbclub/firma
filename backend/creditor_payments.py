"""Оплата обязательства банковской операцией: привязать, отвязать, откатить (28.12.2026, № 2 и 3).

`creditors.paid` двигает ТОЛЬКО сервер, и каждое движение по операции записано строкой
`creditor_payments`: сколько прибавили, столько и вычтем. До этого экраны присылали готовую
сумму: вторая оплата затирала первую, а «Отвязать» оставляло строку закрытой.

expense_id пуст  — операцию привязали к обязательству напрямую (экран «привязать»);
expense_id задан — оплату принесла «Разноска», и снимается она вместе со своим расходом.

`creditors.finance_tx_id / zenmoney_tx_id` остаются: по ним ключуется инвариант «одна оплата =
один факт». Там одна из привязанных операций, полный список — в creditor_payments.
Строки до 28.12.2026 записи не имеют — для них сумма выводится (см. _legacy_part).
Функции не коммитят: транзакция вызывающего."""
from uuid import uuid4

from fastapi import HTTPException

from audit import audit
from db import get_finance, get_zenmoney

COL = {"bank": "finance_tx_id", "zen": "zenmoney_tx_id"}
_EPS = 0.01


def _tx_amount(source: str, tx_id: str):
    """Сумма списания или None, если операции нет в выписке."""
    c = get_finance() if source == "bank" else get_zenmoney()
    try:
        if source == "bank":
            if not c.execute("SELECT 1 FROM sqlite_master WHERE name = 'transactions'").fetchone():
                return None
            tx = c.execute("SELECT * FROM transactions WHERE CAST(id AS TEXT) = ?", (tx_id,)).fetchone()
            if tx and tx["direction"] != "out":
                raise HTTPException(400, "Это поступление, а не списание — обязательство им не оплачивается")
            return round(tx["amount"] or 0, 2) if tx else None
        tx = c.execute("SELECT * FROM zm_transactions WHERE id = ?", (tx_id,)).fetchone()
        if not tx:
            return None
        from zm_scope import scope_for
        cur = scope_for(None, owner=True).row_currency(tx, "outcome")
        if cur != "RUB":
            raise HTTPException(400, f"foreign_currency_tx: операция не в рублях ({cur}) — обязательство ею не оплатить")
        return round(tx["outcome"] or 0, 2)
    finally:
        c.close()


def _creditor(conn, cid: str):
    row = conn.execute("SELECT * FROM creditors WHERE id = ?", (cid,)).fetchone()
    if not row:
        raise HTTPException(404, "Обязательство не найдено")
    return row


def reopen_if_unpaid(conn, before, paid: float, total: float | None = None) -> None:
    """Закрытое ОПЛАТОЙ и больше не оплаченное (или подорожавшее до total) снова открыто. Закрытое
    по другой причине (заказ завершён, признано, списано) не трогаем: её снимает своя дверь."""
    was_total = before["total"] or 0
    by_payment = before["closed_reason"] == "paid_in_full" or (
        before["closed_reason"] is None and (before["paid"] or 0) >= was_total - _EPS)
    if before["status"] == "closed" and by_payment and paid < (was_total if total is None else total) - _EPS:
        conn.execute("UPDATE creditors SET status = 'open', closed_at = NULL, closed_reason = NULL WHERE id = ?",
                     (before["id"],))


def _move_paid(conn, cid: str, delta: float) -> None:
    if not delta:
        return
    before = _creditor(conn, cid)
    paid = max(round((before["paid"] or 0) + delta, 2), 0)
    conn.execute("UPDATE creditors SET paid = ? WHERE id = ?", (paid, cid))
    if (before["total"] or 0) > 0 and paid >= before["total"] - _EPS:
        # С ПРИЧИНОЙ: без closed_reason лицевой счёт читает строку как списанную.
        conn.execute("""UPDATE creditors SET status = 'closed', closed_at = datetime('now'),
                               closed_reason = COALESCE(closed_reason, 'paid_in_full')
                         WHERE id = ? AND status != 'closed'""", (cid,))
    else:
        reopen_if_unpaid(conn, before, paid)


def record(conn, cid: str, source: str, tx_id: str, amount: float, expense_id: str | None = None) -> None:
    conn.execute("INSERT INTO creditor_payments (id, creditor_id, source, tx_id, amount, expense_id) VALUES (?,?,?,?,?,?)",
                 (str(uuid4()), cid, source, str(tx_id), round(amount, 2), expense_id))


def _release_tx(conn, cid: str, source: str, tx_id: str) -> None:
    """Снять ссылку на операцию, если этой операцией обязательство больше не оплачено."""
    col = COL[source]
    if conn.execute("SELECT 1 FROM creditor_payments WHERE creditor_id = ? AND source = ? AND tx_id = ?",
                    (cid, source, tx_id)).fetchone():
        return
    rest = conn.execute("SELECT tx_id FROM creditor_payments WHERE creditor_id = ? AND source = ? ORDER BY created_at, rowid LIMIT 1",
                        (cid, source)).fetchone()
    conn.execute(f"UPDATE creditors SET {col} = ? WHERE id = ? AND CAST({col} AS TEXT) = ?",
                 (rest["tx_id"] if rest else None, cid, tx_id))


def _legacy_part(conn, cred) -> float:
    """Часть paid, пришедшая до появления creditor_payments."""
    known = conn.execute("SELECT COALESCE(SUM(amount), 0) FROM creditor_payments WHERE creditor_id = ?",
                         (cred["id"],)).fetchone()[0]
    return max(round((cred["paid"] or 0) - known, 2), 0)


def _is_legacy_payment(conn, e, cred, source: str) -> bool:
    """Расход «Разноски» до 28.12.2026: paid он двигал, записи об этом нет. Привязки к плану,
    ставшие creditor_id позже (link-obligations, zen-split), ссылку на операцию обязательству не ставят."""
    return bool((e["source"] or "") in ("bank", "zenmoney") and e["matched_by"] in (None, "inbox")
                and str(cred[COL[source]] or "") == str(e[COL[source]])
                and not conn.execute("SELECT 1 FROM creditor_payments WHERE creditor_id = ? AND source = ? AND tx_id = ?",
                                     (cred["id"], source, str(e[COL[source]]))).fetchone())


def undo_expenses(conn, rows) -> list[str]:
    """Единственный откат на все входы: удаление расхода, группы, отвязка. Зовётся до DELETE; → id обязательств, снова ставших долгом."""
    touched: set = set()
    for e in rows:
        adopt_legacy(conn, e)
    for e in rows:
        touched.update(_undo_expense(conn, e))
    return sorted(touched)


def adopt_legacy(conn, e) -> None:
    """Записать оплату «Разноски», сделанной до появления creditor_payments, — дальше она живёт
    по общим правилам. Звать ДО правки, разбивки или удаления расхода: сразу за все его соседние
    части той же операции, иначе первая запись сделала бы остальные «новыми» и немыми."""
    source = "bank" if e["finance_tx_id"] else "zen" if e["zenmoney_tx_id"] else None
    cred = conn.execute("SELECT * FROM creditors WHERE id = ?", (e["creditor_id"],)).fetchone() if e["creditor_id"] else None
    if not source or not cred or not _is_legacy_payment(conn, e, cred, source):
        return
    tx_id = str(e[COL[source]])
    parts = [x for x in conn.execute(f"SELECT * FROM expenses WHERE creditor_id = ? AND CAST({COL[source]} AS TEXT) = ?",
                                     (cred["id"], tx_id)).fetchall() if _is_legacy_payment(conn, x, cred, source)]
    for x in parts:
        amount = min(x["amount"] or 0, _legacy_part(conn, cred))
        if amount > 0:
            record(conn, cred["id"], source, tx_id, amount, x["id"])


def _undo_expense(conn, e) -> list[str]:
    """Расход уходит (откат разноски, удаление, отвязка) — вернуть обязательству то, что он оплатил.
    e — строка расхода ДО изменения."""
    touched = []
    for p in conn.execute("SELECT * FROM creditor_payments WHERE expense_id = ?", (e["id"],)).fetchall():
        conn.execute("DELETE FROM creditor_payments WHERE id = ?", (p["id"],))
        if conn.execute("SELECT 1 FROM creditors WHERE id = ?", (p["creditor_id"],)).fetchone():
            touched.append((p["creditor_id"], p["source"], p["tx_id"], p["amount"]))
    for cid, source, tx_id, amount in touched:
        before = _creditor(conn, cid)
        _move_paid(conn, cid, -amount)
        # Ссылку держит только оставшаяся ОПЛАТА (старые части записал adopt_legacy). Расход той же
        # операции, который обязательство не оплачивал, её не держит: ссылка без записи читается
        # как оплата до 28.12.2026, и за неё приняли бы следующую отметку руками.
        _release_tx(conn, cid, source, tx_id)
        audit(conn, "creditor", cid, "unlink",
              f"Обязательство «{before['name']}»: оплата {amount:g} ₽ снята вместе с расходом", before_row=before)
    return [t[0] for t in touched]


def expense_edited(conn, old, new) -> None:
    """Правка расхода, который оплатил обязательство: сменили сумму — сдвинуть оплату,
    сняли операцию или обязательство — вернуть её. До UPDATE вызывающий зовёт adopt_legacy."""
    if any(old[k] != new[k] for k in ("creditor_id", "finance_tx_id", "zenmoney_tx_id")):
        undo_expenses(conn, [old])
        return
    delta = round((new["amount"] or 0) - (old["amount"] or 0), 2)
    p = conn.execute("SELECT * FROM creditor_payments WHERE expense_id = ?", (old["id"],)).fetchone()
    if delta and p:
        conn.execute("UPDATE creditor_payments SET amount = ? WHERE id = ?", (round(p["amount"] + delta, 2), p["id"]))
        _move_paid(conn, p["creditor_id"], delta)


def expense_split(conn, expense_id: str, parts: list[tuple[str, float]]) -> None:
    """Расход разбили на части: оплата делится по тем, что остались на обязательстве (id, сумма);
    ушедшее из заказа его больше не гасит. До разбивки вызывающий зовёт adopt_legacy."""
    p = conn.execute("SELECT * FROM creditor_payments WHERE expense_id = ?", (expense_id,)).fetchone()
    if not p:
        return
    conn.execute("DELETE FROM creditor_payments WHERE id = ?", (p["id"],))
    for eid, amount in parts:
        record(conn, p["creditor_id"], p["source"], p["tx_id"], amount, eid)
    _move_paid(conn, p["creditor_id"], round(sum(a for _, a in parts) - p["amount"], 2))
    _release_tx(conn, p["creditor_id"], p["source"], p["tx_id"])


def link(conn, cid: str, source: str, tx_id: str, amount: float | None = None,
         same_payment: bool | None = None) -> str:
    """Оплатить обязательство операцией: paid ПРИБАВЛЯЕТСЯ. Повтор — already_linked.

    same_payment=True — операция и есть оплата, уже отмеченная руками: запоминается связь, paid прежний."""
    from routers.expenses import _allocated_ids
    col, tx_id = COL[source], str(tx_id)
    cred = _creditor(conn, cid)
    if str(cred[col] or "") == tx_id or conn.execute(
            "SELECT 1 FROM creditor_payments WHERE creditor_id = ? AND source = ? AND tx_id = ?",
            (cid, source, tx_id)).fetchone():
        return "already_linked"
    tx_amount = _tx_amount(source, tx_id)
    if not tx_amount:
        raise HTTPException(404, "Операция не найдена в выписке")
    bank, zen, degraded = _allocated_ids()
    if degraded:
        raise HTTPException(503, "Список разнесённых операций прочитан не полностью — повтори через минуту")
    free = tx_amount
    if tx_id in (bank if source == "bank" else zen):
        same = conn.execute(f"SELECT order_id FROM expenses WHERE CAST({col} AS TEXT) = ?", (tx_id,)).fetchall()
        # Расход уже внесён, теперь отмечают само обязательство — законно, пока других оплат на нём нет:
        # факт узнаёт тот же платёж по общей ссылке. Иначе ссылок две, а поле одно — посчиталось бы дважды.
        if same and (any(r["order_id"] != cred["order_id"] for r in same) or (cred["paid"] or 0) > _EPS):
            raise HTTPException(409, "Операция уже разнесена расходом — обязательство ею второй раз не оплатить")
        others = conn.execute(
            f"""SELECT COALESCE((SELECT SUM(amount) FROM creditor_payments
                                        WHERE source = :s AND tx_id = :t AND creditor_id IN (SELECT id FROM creditors)), 0)
                     + COALESCE((SELECT SUM(paid) FROM creditors c WHERE CAST(c.{col} AS TEXT) = :t AND NOT EXISTS (
                           SELECT 1 FROM creditor_payments p WHERE p.creditor_id = c.id AND p.source = :s AND p.tx_id = :t)), 0)""",
            {"s": source, "t": tx_id}).fetchone()[0]
        if not same and not others:
            raise HTTPException(409, "Операция уже учтена в другом месте (лицевой счёт, подотчёт, разноска фин-агента)")
        free = round(tx_amount - others, 2)
        if free <= _EPS:
            raise HTTPException(409, "Операция уже целиком ушла на другое обязательство — сначала отвяжи её там")
    # Факт заказа не берёт creditors.paid, если обязательство покрыто расходом: оплата мимо
    # «Разноски» рядом с таким расходом выпала бы из себестоимости.
    if conn.execute("""SELECT 1 FROM expenses WHERE creditor_id = :c OR (order_id IS :o AND (
                           CAST(finance_tx_id AS TEXT) = :f OR CAST(zenmoney_tx_id AS TEXT) = :z))""",
                    {"c": cid, "o": cred["order_id"], "f": str(cred["finance_tx_id"] or "") or None,
                     "z": str(cred["zenmoney_tx_id"] or "") or None}).fetchone():
        past = paid_past_expenses(conn, cid)
        if past > _EPS:
            # «Разноска» здесь тоже откажет — сразу назвать выход, а не послать по кругу
            raise HTTPException(409, f"На обязательстве есть и расходы, и {past:g} ₽ оплаты без расхода. Верни «Оплачено» "
                                     f"к сумме расходов, внеси {past:g} ₽ расходом по этому обязательству, "
                                     "а операцию разнеси через «Разноску»")
        raise HTTPException(409, "Обязательство уже оплачивают расходами — разнеси операцию через «Разноску»")
    by_hand = 0 if cred["finance_tx_id"] or cred["zenmoney_tx_id"] else _legacy_part(conn, cred)
    if by_hand > _EPS and same_payment is None:
        raise HTTPException(409, {"code": "paid_by_hand", "paid": by_hand,
                                  "message": f"По обязательству уже отмечено руками {by_hand:g} ₽ — это та же оплата или новая?"})
    if by_hand > _EPS and same_payment:
        amount = min(by_hand, free)
        record(conn, cid, source, tx_id, amount)
        conn.execute(f"UPDATE creditors SET {col} = COALESCE({col}, ?) WHERE id = ?", (tx_id, cid))
        audit(conn, "creditor", cid, "link", f"Обязательство «{cred['name']}»: отмеченная оплата {amount:g} ₽ — это операция банка",
              before_row=cred)
        return "linked"
    rest = max(round((cred["total"] or 0) - (cred["paid"] or 0), 2), 0)
    if amount is None and free > rest + _EPS:
        # Молча положить всё — переплата, молча обрезать — остаток операции потеряется. Решает человек.
        raise HTTPException(409, {"code": "amount_needed", "free": free, "rest": rest,
                                  "message": f"От операции свободно {free:g} ₽, а по обязательству осталось {rest:g} ₽ — "
                                             "укажи, сколько из неё сюда"})
    amount = free if amount is None else round(amount, 2)
    if amount <= 0 or amount > free + _EPS:
        raise HTTPException(400, f"Сумма должна быть от 0 до {free:g} ₽ — столько от операции ещё свободно")
    record(conn, cid, source, tx_id, amount)
    conn.execute(f"UPDATE creditors SET {col} = COALESCE({col}, ?) WHERE id = ?", (tx_id, cid))
    _move_paid(conn, cid, amount)
    audit(conn, "creditor", cid, "link", f"Обязательство «{cred['name']}»: оплата {amount:g} ₽ привязана к операции",
          before_row=cred)
    return "linked"


def unlink(conn, cid: str, source: str, tx_id: str) -> str:
    """Снять оплату этой операцией: paid уменьшается на неё, строка снова открыта."""
    col, tx_id = COL[source], str(tx_id)
    cred = _creditor(conn, cid)
    rows = conn.execute("SELECT * FROM creditor_payments WHERE creditor_id = ? AND source = ? AND tx_id = ?",
                        (cid, source, tx_id)).fetchall()
    if not rows and str(cred[col] or "") != tx_id:
        raise HTTPException(404, "Эта операция к обязательству не привязана")
    if any(p["expense_id"] for p in rows) or any(
            _is_legacy_payment(conn, e, cred, source) for e in conn.execute(
                f"SELECT * FROM expenses WHERE creditor_id = ? AND CAST({col} AS TEXT) = ?", (cid, tx_id))):
        raise HTTPException(409, "Операция разнесена расходом — откати разноску, долг вернётся сам")
    if rows:
        amount = sum(p["amount"] for p in rows)
        conn.execute("DELETE FROM creditor_payments WHERE creditor_id = ? AND source = ? AND tx_id = ?", (cid, source, tx_id))
    else:
        amount = _legacy_part(conn, cred)
        known = _tx_amount(source, tx_id)
        if known is not None:
            amount = min(amount, known)
        elif cred[COL["zen" if source == "bank" else "bank"]]:
            raise HTTPException(409, "Операции нет в выписке, а оплат у обязательства две — поправь «Оплачено» вручную")
    _move_paid(conn, cid, -amount)
    _release_tx(conn, cid, source, tx_id)
    audit(conn, "creditor", cid, "unlink", f"Обязательство «{cred['name']}»: оплата {amount:g} ₽ отвязана от операции",
          before_row=cred)
    return "unlinked"


def paid_past_expenses(conn, cid: str) -> float:
    """Сколько оплачено НЕ расходами (прямая привязка, сумма руками). Факт заказа и лицевой счёт
    такую часть видят, только пока на обязательстве нет ни одного расхода."""
    paid = conn.execute("SELECT paid FROM creditors WHERE id = ?", (cid,)).fetchone()[0] or 0
    spent = conn.execute("SELECT COALESCE(SUM(amount), 0) FROM expenses WHERE creditor_id = ?", (cid,)).fetchone()[0]
    return max(round(paid - spent, 2), 0)


def refuse_beside_direct(conn, cid: str | None, finance_tx_id=None, zenmoney_tx_id=None) -> None:
    """Расход вешают на обязательство, оплаченное прямой привязкой ДРУГОЙ операции: факт перестал бы
    видеть ту оплату. Отметку руками не считаем: расход к ней — обычно тот же платёж."""
    cred = conn.execute("SELECT * FROM creditors WHERE id = ?", (cid,)).fetchone() if cid else None
    if not cred:
        return
    own = {("bank", str(finance_tx_id or "")), ("zen", str(zenmoney_tx_id or ""))}
    direct = sum(p["amount"] for p in conn.execute(
        "SELECT source, tx_id, amount FROM creditor_payments WHERE creditor_id = ? AND expense_id IS NULL", (cid,))
        if (p["source"], p["tx_id"]) not in own)
    # Привязка до 28.12.2026 записи не имеет: операция стоит только в поле обязательства.
    for source, col in COL.items():
        tx_id = str(cred[col] or "")
        if not tx_id or (source, tx_id) in own or conn.execute(
                "SELECT 1 FROM creditor_payments WHERE creditor_id = ? AND source = ? AND tx_id = ?",
                (cid, source, tx_id)).fetchone():
            continue
        # Операция уже стоит в заказе расходом — она в факте, прятать нечего.
        if conn.execute(f"SELECT 1 FROM expenses WHERE order_id IS ? AND CAST({col} AS TEXT) = ?",
                        (cred["order_id"], tx_id)).fetchone():
            continue
        direct += min(_legacy_part(conn, cred), paid_past_expenses(conn, cid))
        break  # старая часть paid одна на оба поля
    if direct > _EPS:
        raise HTTPException(409, f"Обязательство уже оплачено операцией на {direct:g} ₽ без расхода — с расходом она выпадет "
                                 "из себестоимости. Внеси расход без обязательства либо сначала отвяжи ту операцию")


def linked_txs(conn) -> dict[str, list[dict]]:
    """Все операции каждого обязательства: {creditor_id: [{source, tx_id, amount}]}; amount None — старая привязка."""
    out: dict[str, list[dict]] = {}
    for p in conn.execute("""SELECT creditor_id, source, tx_id, SUM(amount) AS amount FROM creditor_payments
                              GROUP BY creditor_id, source, tx_id ORDER BY MIN(rowid)"""):
        out.setdefault(p["creditor_id"], []).append({"source": p["source"], "tx_id": p["tx_id"], "amount": round(p["amount"], 2)})
    for source, col in COL.items():
        for c in conn.execute(f"SELECT id, {col} AS tx FROM creditors WHERE {col} IS NOT NULL AND {col} != ''"):
            rows = out.setdefault(c["id"], [])
            if not any(r["source"] == source and r["tx_id"] == str(c["tx"]) for r in rows):
                rows.append({"source": source, "tx_id": str(c["tx"]), "amount": None})
    return out

"""Разноска ОДНОЙ выплаты ZenMoney на несколько строк (поручение Баффета 24.12.2026).

Живой случай: Сергею Устинову ушло 10 500 одной суммой — 1 400 за работу, уже заведённую расходом
«принято, не оплачено», 6 000 за новую покраску другого заказа и 3 100 за Малафеева вне заказов.
from-tx умеет только новые строки (задвоил бы 1 400), link-zen-expense — только один расход на всю сумму.

Строка — одно из трёх:
  expense_id           уже заведённый расход: ссылка на выплату; `none` («ещё должны») становится `cash`.
                       Сумма меньше расхода — строка делится, остаток остаётся `none` отдельной строкой;
  order_id             новый расход заказа;
  purpose + master_id  оборот лицевого счёта вне заказа (contractor_third_party | _advance | _pay).

🔒 Каждая строка — ровно один факт. До фиксации сверяются себестоимость затронутых заказов (растёт только
на новые строки) и обороты мастеров (каждый рубль — один раз); расхождение — отказ и откат.
Предпросмотр (dry_run) — та же запись с откатом; запись требует его preview_key."""
import hashlib
import json
import sqlite3
from typing import List, Optional
from uuid import NAMESPACE_URL, uuid5

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from audit import audit
from db import get_production, get_zenmoney
from privacy import require_owner

router = APIRouter()


class SplitLine(BaseModel):
    amount: float
    expense_id: Optional[str] = None
    order_id: Optional[str] = None       # вместе с expense_id — проверка, что расход из этого заказа
    purpose: Optional[str] = None
    master_id: Optional[str] = None
    title: Optional[str] = None
    category: Optional[str] = None
    supplier: Optional[str] = None
    creditor_id: Optional[str] = None    # обязательство заказа, которое закрывает новая строка
    allow_duplicate: bool = False        # похожий расход уже есть, но это другая трата — осознанно


class SplitZenIn(BaseModel):
    transaction_id: str
    expected_amount: float
    lines: List[SplitLine]
    dry_run: bool = False
    preview_key: Optional[str] = None


def _r(x) -> float:
    return round(x or 0, 2)


def _refuse(code: int, error: str, message: str, **extra):
    raise HTTPException(code, {"error": error, "message": message, **extra})


def _check_shape(body: SplitZenIn):
    from routers.general_expenses import LEDGER_PURPOSES
    from routers.orders import EXPENSE_CATEGORIES
    if not body.lines:
        _refuse(400, "no_lines", "Нужна хотя бы одна строка")
    for n, l in enumerate(body.lines, 1):
        if not l.amount > 0 or abs(l.amount - _r(l.amount)) > 1e-6:
            _refuse(400, "bad_amount", f"Строка {n}: сумма должна быть больше нуля, не мельче копейки")
        if l.expense_id:
            if l.purpose or l.master_id or l.title or l.category or l.supplier or l.creditor_id:
                _refuse(400, "bad_line", f"Строка {n}: при expense_id остальные поля берутся из расхода — не передавай их")
            continue
        if bool(l.order_id) == bool(l.purpose):
            _refuse(400, "bad_line", f"Строка {n}: нужен expense_id, либо order_id (новый расход заказа), либо "
                                     "purpose + master_id (вне заказа)")
        if not (l.title or "").strip():
            _refuse(400, "bad_line", f"Строка {n}: новому расходу нужно название (title)")
        if l.purpose and (l.purpose not in LEDGER_PURPOSES or not l.master_id):
            _refuse(400, "bad_line", f"Строка {n}: purpose — {'|'.join(LEDGER_PURPOSES)}, и обязателен master_id")
        if l.purpose and l.creditor_id:
            _refuse(400, "bad_line", f"Строка {n}: обязательство бывает только у строки заказа")
        if l.order_id and l.category not in EXPENSE_CATEGORIES:
            _refuse(400, "bad_line", f"Строка {n}: category — {'|'.join(EXPENSE_CATEGORIES)}")
        if l.category and l.category not in EXPENSE_CATEGORIES:
            _refuse(400, "bad_line", f"Строка {n}: category — {'|'.join(EXPENSE_CATEGORIES)}")
    ids = [l.expense_id for l in body.lines if l.expense_id]
    if len(ids) != len(set(ids)):
        _refuse(400, "bad_line", "Один расход указан в двух строках")


def _transaction(tx_id: str) -> dict:
    conn = get_zenmoney()
    try:
        tx = conn.execute("SELECT * FROM zm_transactions WHERE id = ? AND deleted = 0", (tx_id,)).fetchone()
    finally:
        conn.close()
    if not tx:
        _refuse(404, "tx_not_found", "Выплата ZenMoney не найдена")
    return dict(tx)


def _check_free(conn, tx_id: str, resumed: bool, user):
    """Выплата свободна. resumed — часть строк ЭТОЙ разноски уже стоит (новые откатили группой в вебе):
    в очереди её нет законно, поэтому смотрим только остальные места учёта."""
    if not resumed:
        from routers.expenses import inbox
        queue = inbox(source="zen", date_from=None, date_to=None, search=None, amount_min=None, amount_max=None,
                      show_dismissed=False, transaction_id=tx_id, limit=1, user=user)
        if queue["degraded"]:
            _refuse(503, "degraded", "Фирма не смогла проверить существующие привязки — повтори через минуту")
        if not queue["items"]:
            _refuse(409, "tx_not_in_queue", "Выплаты нет в очереди разноски: она уже учтена в другом месте, скрыта, "
                                            "не в рублях или это перевод себе/личная регулярная трата")
        return
    busy = [t for t in ("creditors", "master_ledger", "accountable_ops", "payments")
            if conn.execute(f"SELECT 1 FROM {t} WHERE zenmoney_tx_id = ? LIMIT 1", (tx_id,)).fetchone()]
    zen = get_zenmoney()
    try:
        if zen.execute("SELECT 1 FROM zm_links WHERE zm_tx_id = ? LIMIT 1", (tx_id,)).fetchone():
            busy.append("zm_links")
    finally:
        zen.close()
    if busy:
        _refuse(409, "tx_not_in_queue", f"Выплата учтена ещё и в другом месте: {', '.join(busy)}")


def _similar(conn, line: SplitLine, order_id, date: str, used: list) -> list:
    """Уже заведённое, но не связанное с выплатой: новая строка рядом с ним — вероятный дубль."""
    skip = ",".join("?" * len(used)) or "''"
    free = f"""finance_tx_id IS NULL AND zenmoney_tx_id IS NULL AND id NOT IN ({skip})"""
    if order_id:
        rows = conn.execute(
            f"""SELECT id, title, amount, settled_by FROM expenses WHERE order_id = ? AND {free}
                AND (ABS(amount - ?) < 0.01 OR (settled_by = 'none' AND master_id = ?))""",
            [order_id, *used, line.amount, line.master_id]).fetchall()
    else:
        rows = conn.execute(
            f"""SELECT id, title, amount, settled_by FROM expenses WHERE order_id IS NULL AND master_id = ? AND {free}
                AND ABS(amount - ?) < 0.01 AND ABS(julianday(expense_date) - julianday(?)) <= 31""",
            [line.master_id, *used, line.amount, date]).fetchall()
    out = [{"where": "expense", **dict(r)} for r in rows]
    if line.master_id:
        out += [{"where": "master_ledger", **dict(r)} for r in conn.execute(
            """SELECT id, note AS title, amount, kind FROM master_ledger
                WHERE master_id = ? AND kind IN ('payment', 'third_party') AND expense_id IS NULL
                  AND finance_tx_id IS NULL AND zenmoney_tx_id IS NULL AND ABS(amount - ?) < 0.01
                  AND ABS(julianday(happened_at) - julianday(?)) <= 31""",
            (line.master_id, line.amount, date))]
    return out


def _ledger(conn, master_id: str) -> dict:
    from routers.ledger import _entries, _master, _totals
    master = _master(conn, master_id)
    entries = _entries(conn, master)
    totals = _totals(entries)
    return {"name": master["name"], "balance": totals["balance"], "state": totals["state"],
            "money_out": _r(sum(e["amount"] for e in entries if e["kind"] in ("payment", "advance", "third_party")))}


def _as_created(conn, expense_id: str, now) -> dict:
    """Строка, какой её завела разноска: снимок «до» самой ранней правки после создания; не правили — нынешняя."""
    first = conn.execute(
        """SELECT changes FROM audit_log WHERE entity_type = 'expense' AND entity_id = ? AND changes IS NOT NULL
              AND rowid > (SELECT COALESCE(MAX(rowid), 0) FROM audit_log
                            WHERE entity_type = 'expense' AND entity_id = ? AND action = 'create')
            ORDER BY rowid LIMIT 1""", (expense_id, expense_id)).fetchone()
    return {**dict(now), **(json.loads(first["changes"]) if first else {})}


def _plan_line(conn, n: int, line: SplitLine, tx: dict, new_id: str, used: list, claimed: dict) -> dict:
    """Проверить строку и сказать, что с ней будет. В базу не пишет.

    claimed — сколько из каждого обязательства уже забрали предыдущие новые строки этой же выплаты."""
    order = None
    if line.order_id:
        order = conn.execute("SELECT id, number, title FROM orders WHERE id = ? OR number = ?",
                             (line.order_id, line.order_id)).fetchone()
        if not order:
            _refuse(404, "order_not_found", f"Строка {n}: заказ {line.order_id} не найден")
    if line.expense_id:
        e = conn.execute("SELECT * FROM expenses WHERE id = ?", (line.expense_id,)).fetchone()
        if not e:
            _refuse(404, "expense_not_found", f"Строка {n}: расход {line.expense_id} не найден")
        e = dict(e)
        if order and e["order_id"] != order["id"]:
            _refuse(409, "wrong_order", f"Строка {n}: расход {e['id']} не из заказа {order['number']}")
        if e["order_id"] and not order:
            order = conn.execute("SELECT id, number, title FROM orders WHERE id = ?", (e["order_id"],)).fetchone()
        plan = {"id": e["id"], "row": e, "order": dict(order) if order else None, "master_id": e["master_id"],
                "title": e["title"], "amount": _r(line.amount), "cost": 0, "money": 0}
        if e["zenmoney_tx_id"] == tx["id"]:
            if _r(e["amount"]) != _r(line.amount):
                _refuse(409, "already_allocated_differently",
                        f"Строка {n}: расход уже связан с этой выплатой на {_r(e['amount']):g} ₽")
            return {**plan, "action": "done"}
        why = ("уже связан с другой операцией" if e["finance_tx_id"] or e["zenmoney_tx_id"]
               else "входит в групповую разноску" if e["group_id"]
               else "оплачен из кассы или подотчёта" if e["payment_source"]
               else f"закрыт не деньгами (settled_by={e['settled_by']})" if e["settled_by"] not in (None, "cash", "none")
               else None)
        if why:
            _refuse(409, "expense_busy", f"Строка {n}: расход «{e['title']}» {why}")
        rest = _r((e["amount"] or 0) - line.amount)
        if rest < 0:
            _refuse(409, "amount_exceeds_expense", f"Строка {n}: расход «{e['title']}» на {_r(e['amount']):g} ₽, "
                                                   f"а относишь на него {line.amount:g} ₽")
        if rest and e["settled_by"] != "none":
            _refuse(409, "partial_paid_expense", f"Строка {n}: расход на {_r(e['amount']):g} ₽ уже считается "
                                                 "оплаченным целиком — частью выплаты его не закрыть")
        # `none` денег не двигал — теперь двигает; cash/NULL уже стоит выплатой в лицевом счёте.
        money = _r(line.amount) if e["settled_by"] == "none" else 0
        return {**plan, "action": "link", "money": money, "rest": rest}

    if line.master_id and not conn.execute("SELECT 1 FROM masters WHERE id = ?", (line.master_id,)).fetchone():
        _refuse(404, "master_not_found", f"Строка {n}: подрядчик {line.master_id} не найден")
    oid = order["id"] if order else None
    plan = {"id": new_id, "order": dict(order) if order else None, "master_id": line.master_id,
            "title": line.title.strip(), "amount": _r(line.amount), "cost": _r(line.amount) if order else 0,
            "money": _r(line.amount) if line.master_id else 0}
    own = conn.execute("SELECT amount, category, supplier, creditor_id FROM expenses WHERE id = ? AND zenmoney_tx_id = ?", (new_id, tx["id"])).fetchone()
    if own:
        if _r(own["amount"]) != _r(line.amount):
            _refuse(409, "already_allocated_differently", f"Строка {n}: уже заведена и потом исправлена на {_r(own['amount']):g} ₽")
        # Эти поля в id строки не входят: без сверки исправленный повтор ответил бы «уже разнесено», а правка пропала.
        # Точный повтор — это совпадение с ИСХОДНОЙ строкой: привязку и категорию потом законно меняют другие ручки.
        born = _as_created(conn, new_id, own)
        differs = [f"{what} {own[k] or 'нет'}, а передано {sent or 'нет'}" for what, k, sent in (
            ("категория", "category", line.category or "other"),
            ("обязательство", "creditor_id", line.creditor_id),
            ("поставщик", "supplier", line.supplier or own["supplier"]))
            if (sent or None) not in (own[k] or None, born[k] or None)]
        if differs:
            _refuse(409, "already_allocated_differently", f"Строка {n}: уже заведена расходом {new_id}, но отличается: "
                    + "; ".join(differs) + ". Повтор её не меняет — правь сам расход")
        return {**plan, "action": "done", "cost": 0, "money": 0}
    similar = _similar(conn, line, oid, tx["date"], used)
    if similar and not line.allow_duplicate:
        _refuse(409, "possible_duplicate", f"Строка {n}: похожая запись уже есть — "
                + "; ".join(f"{x['where']} {x['id']} «{(x['title'] or '')[:60]}» {_r(x['amount']):g} ₽" for x in similar[:3])
                + ". Если это она — передай её expense_id; если другая трата — allow_duplicate=true", similar=similar)
    if line.creditor_id:
        c = conn.execute("SELECT * FROM creditors WHERE id = ? AND order_id = ?", (line.creditor_id, oid)).fetchone()
        if not c:
            _refuse(404, "creditor_not_found", f"Строка {n}: в заказе нет обязательства {line.creditor_id}")
        covered = conn.execute("SELECT COALESCE(SUM(amount), 0) FROM expenses WHERE creditor_id = ?", (c["id"],)).fetchone()[0]
        left = _r((c["total"] or 0) - max(c["paid"] or 0, covered) - claimed.get(c["id"], 0))
        if c["status"] not in ("open", "partial") or line.amount - left > 0.01:
            _refuse(409, "creditor_not_payable", f"Строка {n}: обязательство «{c['description'] or c['name']}» — статус "
                                                 f"{c['status']}, не покрыто {left:g} ₽"
                                                 + (" (с учётом других строк этой выплаты)" if claimed.get(c["id"]) else ""))
        claimed[c["id"]] = _r(claimed.get(c["id"], 0) + line.amount)
    elif oid and line.master_id:
        # Не отказ: оплатить можно и мимо обязательства, но об открытом надо сказать.
        plan["open_obligations"] = [dict(r) for r in conn.execute(
            """SELECT c.id, c.description, c.total, c.paid FROM creditors c
                 LEFT JOIN estimate_lines el ON el.id = c.estimate_line_id
                WHERE c.order_id = ? AND c.status IN ('open', 'partial')
                  AND COALESCE(el.master_id, (SELECT id FROM masters WHERE name = c.name)) = ?""",
            (oid, line.master_id))]
    return {**plan, "action": "create", "line": line}


def _write_line(conn, p: dict, tx: dict, group_id):
    if p["action"] == "link":
        e = p["row"]
        conn.execute(
            """UPDATE expenses SET amount = ?, zenmoney_tx_id = ?, matched_by = 'zen-split',
                                   settled_by = CASE WHEN settled_by = 'none' THEN 'cash' ELSE settled_by END
                WHERE id = ?""", (p["amount"] if p["rest"] else e["amount"], tx["id"], e["id"]))
        audit(conn, "expense", e["id"], "link",
              f"Расход «{e['title']}» оплачен выплатой ZenMoney от {tx['date']}: {p['amount']:g} ₽"
              + (f", ещё должны {p['rest']:g} ₽" if p["rest"] else ""), before_row=e)
        if p["rest"]:
            # Остаток — копия строки: тот же заказ, мастер, обязательство и допработа, всё ещё «должны».
            row = {k: v for k, v in e.items() if k not in ("created_at", "updated_at")}
            row.update(id=p["rest_id"], amount=p["rest"], matched_by="zen-split")
            conn.execute(f"INSERT INTO expenses ({','.join(row)}, created_at) "
                         f"VALUES ({','.join('?' * len(row))}, datetime('now'))", list(row.values()))
            audit(conn, "expense", p["rest_id"], "create", f"Неоплаченный остаток расхода «{e['title']}»: {p['rest']:g} ₽")
    elif p["action"] == "create":
        line = p["line"]
        conn.execute(
            """INSERT INTO expenses (id, order_id, title, amount, category, supplier, master_id, expense_date, source,
                                     creditor_id, zenmoney_tx_id, group_id, purpose, match_status, matched_by, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'zenmoney', ?, ?, ?, ?, 'manual', 'zen-split', datetime('now'))""",
            (p["id"], p["order"]["id"] if p["order"] else None, p["title"], p["amount"], line.category or "other",
             line.supplier or tx["payee"], line.master_id, tx["date"][:10], line.creditor_id, tx["id"], group_id, line.purpose))
        audit(conn, "expense", p["id"], "create",
              f"Расход «{p['title']}» {p['amount']:g} ₽ — часть выплаты ZenMoney от {tx['date']}")


@router.post("/split-zen")
def split_zen(body: SplitZenIn, user=Depends(require_owner)):
    """Разнести выплату ZenMoney целиком: существующие расходы + новые строки, всё или ничего.

    Повтор того же набора — `already_allocated` без записи. Новые строки получают общий group_id (откат
    группой); существующим он НЕ ставится — откат группы удаляет расходы. После такого отката повторный
    вызов дописывает недостающее."""
    from routers.orders import _plan_fact
    _check_shape(body)
    tx = _transaction(body.transaction_id)
    amount = _r(tx["outcome"])
    if amount != _r(body.expected_amount):
        _refuse(409, "amount_changed", f"Сумма выплаты {amount:g} ₽, а ожидалось {body.expected_amount:g} ₽")
    total = _r(sum(l.amount for l in body.lines))
    if total != amount:
        _refuse(400, "sum_mismatch", f"Сумма строк {total:g} ₽ не равна выплате {amount:g} ₽ (разница {_r(amount - total):g} ₽)")

    # id новых строк выводятся из выплаты и содержания: повтор узнаёт свои строки без журнала.
    seen, new_ids = {}, []
    conn = get_production()
    try:
        conn.execute("BEGIN IMMEDIATE")
        for l in body.lines:
            o = l.order_id and conn.execute("SELECT id FROM orders WHERE id = ? OR number = ?", (l.order_id,) * 2).fetchone()
            what = json.dumps([o["id"] if o else None, l.purpose, l.master_id, (l.title or "").strip(), _r(l.amount)])
            seen[what] = seen.get(what, 0) + 1
            new_ids.append(str(uuid5(NAMESPACE_URL, f"firma:zen-split:{tx['id']}:{what}:{seen[what]}")))
        used = [l.expense_id for l in body.lines if l.expense_id]
        linked = {r["id"] for r in conn.execute("SELECT id FROM expenses WHERE zenmoney_tx_id = ?", (tx["id"],))}
        extra = sorted(linked - {*used, *new_ids})
        if extra:
            _refuse(409, "already_allocated_differently", f"Выплата уже разнесена иначе — расходы {', '.join(extra)}")
        claimed = {}
        plans = [_plan_line(conn, n, l, tx, new_ids[n - 1], used, claimed) for n, l in enumerate(body.lines, 1)]

        def answer(status, **more):
            return {"status": status, "transaction": {"id": tx["id"], "date": tx["date"], "amount": amount, "payee": tx["payee"]},
                    "lines": [{"expense_id": p["id"], "action": p["action"], "amount": p["amount"], "title": p["title"],
                               "order_id": p["order"]["id"] if p["order"] else None,
                               "order_number": p["order"]["number"] if p["order"] else None,
                               "order_title": p["order"]["title"] if p["order"] else None,
                               "master_id": p["master_id"], "cost_added": p["cost"], "ledger_paid": p["money"],
                               **({"unpaid_rest": p["rest"], "unpaid_rest_expense_id": p["rest_id"]} if p.get("rest") else {}),
                               **({"open_obligations": p["open_obligations"]} if p.get("open_obligations") else {})}
                              for p in plans], **more}

        if all(p["action"] == "done" for p in plans):
            return answer("already_allocated")
        _check_free(conn, tx["id"], bool(linked), user)
        for p in plans:
            if p.get("rest"):
                p["rest_id"] = str(uuid5(NAMESPACE_URL, f"firma:zen-split-rest:{tx['id']}:{p['id']}"))

        before_marks = conn.execute(f"SELECT COUNT(*) FROM audit_log WHERE entity_id IN ({','.join('?' * len(plans))})",
                                    [p["id"] for p in plans]).fetchone()[0]
        orders = {p["order"]["id"]: p["order"] for p in plans if p["order"]}
        masters = sorted({p["master_id"] for p in plans if p["master_id"]})
        fact0 = {oid: _r(_plan_fact(conn, oid, 0, 0)["cost_fact"]) for oid in orders}
        led0 = {mid: _ledger(conn, mid) for mid in masters}
        group_id = str(uuid5(NAMESPACE_URL, f"firma:zen-split-group:{tx['id']}")) if len(plans) > 1 else None
        try:
            for p in plans:
                _write_line(conn, p, tx, group_id)
        except sqlite3.IntegrityError as e:
            _refuse(400, "db_refused", f"База отклонила строку: {e}")

        cost, ledger = [], []
        for oid, o in orders.items():
            after, want = _r(_plan_fact(conn, oid, 0, 0)["cost_fact"]), _r(sum(p["cost"] for p in plans if p["order"] and p["order"]["id"] == oid))
            if _r(after - fact0[oid]) != want:
                _refuse(409, "cost_mismatch", f"{o['number']}: себестоимость изменилась бы на {_r(after - fact0[oid]):g} ₽ вместо "
                                              f"{want:g} ₽ — часть уже учтена (оплата в обязательстве) либо заказ транзитный "
                                              "и считает одну строку на операцию")
            cost.append({"order_id": oid, "order_number": o["number"], "order_title": o["title"],
                         "before": fact0[oid], "after": after})
        for mid in masters:
            after, want = _ledger(conn, mid), _r(sum(p["money"] for p in plans if p["master_id"] == mid))
            got = _r(after["money_out"] - led0[mid]["money_out"])
            if got != want:
                _refuse(409, "ledger_mismatch", f"{after['name']}: в лицевом счёте выплат прибавилось бы {got:g} ₽ вместо {want:g} ₽ — "
                                                "эта выплата уже учтена там другой записью")
            ledger.append({"master_id": mid, "name": after["name"], "paid_added": got,
                           "balance_before": led0[mid]["balance"], "balance_after": after["balance"],
                           "state_before": led0[mid]["state"], "state_after": after["state"]})
        effects = {"cost_fact": cost, "ledger": ledger, "group_id": group_id}
        state = [body.model_dump(exclude={"dry_run", "preview_key"}), answer("", **effects),
                 [p["row"] for p in plans if p.get("row")],
                 # след прошлых записей этих строк: разнесли → откатили → заново — это уже другой предпросмотр
                 before_marks]
        key = hashlib.sha256(json.dumps(state, sort_keys=True, default=str).encode()).hexdigest()
        if body.dry_run:
            conn.rollback()
            return answer("preview", **effects, preview_key=key)
        if body.preview_key != key:
            _refuse(409, "preview_changed", "Данные изменились после предпросмотра (или его не было) — сделай предпросмотр заново")
        conn.commit()
        return answer("allocated", **effects)
    finally:
        conn.close()

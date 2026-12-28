"""Разноска прошлых трат: банковские и ZenMoney-списания → expenses по заказам.

Инбокс показывает только НЕразнесённые списания. «Разнесено» — это не флаг на
транзакции (его негде хранить: finance.db и zenmoney.db веб только читает), а
производный признак: id транзакции встречается в expenses / creditors / zm_links.
Три разных файла БД, ATTACH в проекте не используется → анти-джойн делаем в Python.
"""
import logging
import sqlite3

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from typing import Optional, List
from uuid import uuid4
from datetime import date, timedelta

from auth import get_current_user
from audit import audit
from privacy import require_owner
from db import get_production, get_finance, get_zenmoney
from routers.zenmoney import _load_payee_rules, _resolve_payee, _CATEGORY_RU, contractor_tokens


def _load_masters_matching():
    """Мастера для похожести: список [{name, tokens, id}] + карта name→id."""
    contractors, name_to_id = [], {}
    try:
        conn = get_production()
        try:
            for m in conn.execute("SELECT id, name FROM masters").fetchall():
                nm = m["name"] or ""
                contractors.append({"name": nm, "tokens": contractor_tokens(nm), "id": m["id"]})
                name_to_id[nm] = m["id"]
        finally:
            conn.close()
    except Exception:
        pass
    return contractors, name_to_id


def _payee_fields(res: dict, name_to_id: dict) -> dict:
    """master_id (из правила, уверенно) / master_suggested (похожесть, предложение) / match_source."""
    if res.get("entity_type") == "master" and res.get("entity_id"):
        return {"master_id": res["entity_id"], "master_suggested": None, "match_source": "rule"}
    # Алгоритм вернул имя — это предложение; резолвим имя→id мастера.
    if res.get("matched_via") == "algorithm" and res.get("display_name"):
        nm = res["display_name"]
        mid = name_to_id.get(nm)
        if mid:
            return {"master_id": None, "master_suggested": {"id": mid, "name": nm}, "match_source": "suggest"}
    return {"master_id": None, "master_suggested": None, "match_source": None}

router = APIRouter()

# ZenMoney — 3.5к исходящих за всё время. Без окна инбокс бесполезен;
# Юра заполняет «от какой-то даты», поэтому окно расширяемое фильтром.
ZEN_DEFAULT_DAYS = 90

# Категория расхода по подсказке из payee_rules / тега ZenMoney.
_CATEGORY_GUESS = {
    "материал": "material", "материалы": "material", "metal": "material",
    "работа": "work", "работы": "work", "услуга": "work", "услуги": "work",
    "доставка": "delivery", "транспорт": "delivery", "transport": "delivery",
}


def _guess_category(hint: Optional[str]) -> str:
    return _CATEGORY_GUESS.get((hint or "").strip().lower(), "other")


def _allocated_ids() -> tuple[set, set, bool]:
    """id уже разнесённых транзакций: (банк, zenmoney, degraded).

    Источники: expenses (наша разноска), creditors (привязка обязательств),
    accountable_ops (выдачи под отчёт — учтены, разносить нельзя),
    zm_links (разноска фин-агента, expenses не создаёт).

    degraded=True — какой-то источник прочитать не удалось, набор НЕПОЛНЫЙ.
    Молчать об этом нельзя: инбокс покажет уже разнесённую транзакцию как
    свежую, а from-tx заведёт второй расход на тот же перевод. Отсутствие
    колонки на старой схеме деградацией не считается."""
    bank, zen = set(), set()
    degraded = False
    try:
        conn = get_production()
        try:
            # master_ledger (11.09.2026): выплата с лицевого счёта — та же разноска,
            # инбокс предлагал разнести уже выплаченное Малафееву/Спектру
            for tbl in ("expenses", "creditors", "accountable_ops", "master_ledger"):
                for col, dest in (("finance_tx_id", bank), ("zenmoney_tx_id", zen)):
                    try:
                        for r in conn.execute(f"SELECT DISTINCT {col} FROM {tbl} WHERE {col} IS NOT NULL AND {col} != ''"):
                            dest.add(str(r[0]))
                    except sqlite3.OperationalError as e:
                        if "no such column" not in str(e) and "no such table" not in str(e):
                            degraded = True
            try:
                # вторая и следующие оплаты одного обязательства в его поле не помещаются (28.12.2026)
                for r in conn.execute("SELECT DISTINCT source, tx_id FROM creditor_payments WHERE creditor_id IN (SELECT id FROM creditors)"):
                    (bank if r[0] == "bank" else zen).add(str(r[1]))
            except sqlite3.OperationalError as e:
                if "no such table" not in str(e):
                    degraded = True
        finally:
            conn.close()
    except Exception:
        degraded = True
    try:
        conn = get_production()
        try:
            for r in conn.execute("SELECT DISTINCT zenmoney_tx_id FROM payments WHERE zenmoney_tx_id IS NOT NULL AND zenmoney_tx_id != ''"):
                zen.add(str(r[0]))
            for r in conn.execute("SELECT DISTINCT bank_tx_id FROM payments WHERE bank_tx_id IS NOT NULL AND bank_tx_id != ''"):
                bank.add(str(r[0]))
        finally:
            conn.close()
    except Exception:
        degraded = True
    try:
        zc = get_zenmoney()
        try:
            for r in zc.execute("SELECT DISTINCT zm_tx_id FROM zm_links WHERE zm_tx_id IS NOT NULL AND zm_tx_id != ''"):
                zen.add(str(r[0]))
        finally:
            zc.close()
    except sqlite3.OperationalError as e:
        if "no such table" not in str(e):
            degraded = True
    except Exception:
        degraded = True
    return bank, zen, degraded


# Скрытие списаний из инбокса (внутренние переводы между своими счетами, возвраты).
# Та же таблица inbox_dismissed, что у поступлений (source='bank-in'), но свои ключи.
_DISMISS_OUT = {"bank": "bank-out", "zen": "zen-out"}


def _dismissed_out_map(source: str) -> dict:
    """tx_id → причина скрытия для инбокса списаний."""
    conn = get_production()
    try:
        return {
            str(r["tx_id"]): r["reason"]
            for r in conn.execute(
                "SELECT tx_id, reason FROM inbox_dismissed WHERE source = ?",
                (_DISMISS_OUT[source],),
            )
        }
    finally:
        conn.close()


def _day(s) -> Optional[date]:
    """День из строки базы; битая или пустая дата — None, а не сбой всей очереди."""
    try:
        return date.fromisoformat((s or "")[:10])
    except ValueError:
        return None


def _last_time_hints(items: list) -> dict:
    """«Как в прошлый раз»: куда разнесли предыдущий платёж этому же получателю.

    Только подсказка, ничего не пишет. Берётся последний разнесённый платёж р/с не позже
    самой операции (мартовский платёж не едет в декабрьский заказ), и
    лишь когда он целиком ушёл в один заказ, который ещё в производстве: заказ
    закрыт или платёж делили — подсказки нет, пусть решает человек. Строка сметы
    предлагается, если она та же, открыта и вмещает весь платёж.

    Мастер — из правила получателя, иначе из прошлого платежа: расход без master_id
    лицевой счёт не видит, и долг остался бы висеть. Подсказки нет, когда разнести
    одним нажатием значило бы ошибиться: прошлый платёж был по допработе или закрыт
    не деньгами; правило и прошлый платёж указывают на разных людей; мастер лишь угадан
    по похожести; в заказе уже есть расход, который может быть этой же оплатой — «ещё
    должны» у этого мастера либо внесённый руками без операции на ту же сумму в те же
    две недели: второй расход задвоил бы себестоимость (28.12.2026)."""
    names = {(t["counterparty"] or "").strip().casefold() for t in items} - {""}
    if not names:
        return {}
    fin = get_finance()
    try:
        who = {str(r["id"]): ((r["counterparty"] or "").strip().casefold(), r["date"] or "")
               for r in fin.execute("SELECT id, counterparty, date FROM transactions WHERE direction = 'out'")}
    finally:
        fin.close()
    conn = get_production()
    try:
        parts: dict = {}
        for e in conn.execute(
                """SELECT e.finance_tx_id AS tx, e.order_id, e.category, e.master_id, e.supplier, e.creditor_id,
                          e.extra_id, e.settled_by, o.title, o.status, COALESCE(o.archived, 0) AS archived
                     FROM expenses e LEFT JOIN orders o ON o.id = e.order_id
                    WHERE e.finance_tx_id IS NOT NULL"""):
            name = who.get(str(e["tx"]), ("", ""))[0]
            if name in names:
                parts.setdefault(name, {}).setdefault(str(e["tx"]), []).append(dict(e))
        last = {}
        for t in items:
            txs = {i: rows for i, rows in parts.get((t["counterparty"] or "").strip().casefold(), {}).items()
                   if _day(t["date"]) and _day(who[i][1]) and _day(who[i][1]) <= _day(t["date"])}
            if not txs:
                continue
            rows = txs[max(txs, key=lambda i: (who[i][1], int(i) if i.isdigit() else 0))]
            if (len(rows) == 1 and rows[0]["order_id"] and rows[0]["status"] == "in_production" and not rows[0]["archived"]
                    and not rows[0]["extra_id"] and (rows[0]["settled_by"] or "cash") == "cash"):
                last[t["id"]] = rows[0]
        if not last:
            return {}
        from obligations import coverage, effective_debt
        orders = list({e["order_id"] for e in last.values()})
        cov = coverage(conn, orders)
        owed = {(r["order_id"], r["master_id"]) for r in conn.execute(
            f"SELECT order_id, master_id FROM expenses WHERE settled_by = 'none' AND order_id IN ({','.join('?' * len(orders))})", orders)}
        by_hand = [dict(r) for r in conn.execute(
            f"""SELECT order_id, amount, substr(COALESCE(expense_date, created_at), 1, 10) AS day FROM expenses
                 WHERE finance_tx_id IS NULL AND zenmoney_tx_id IS NULL AND payment_source IS NULL
                   AND order_id IN ({','.join('?' * len(orders))})""", orders)]

        def same_payment(oid, t) -> bool:
            # День у внесённого руками не читается — считаем, что это может быть та же оплата.
            return any(e["order_id"] == oid and abs((e["amount"] or 0) - t["amount"]) <= 1
                       and (not _day(e["day"]) or abs((_day(e["day"]) - _day(t["date"])).days) <= 14) for e in by_hand)

        names = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM masters")}
        # Обязательства и названия строк сметы — пачкой, не запросом на каждую операцию
        cids = list({e["creditor_id"] for e in last.values() if e["creditor_id"]})
        creds = {r["id"]: r for r in conn.execute(
            f"SELECT * FROM creditors WHERE status IN ('open','partial') AND id IN ({','.join('?' * len(cids))})", cids)}
        lids = list({c["estimate_line_id"] for c in creds.values() if c["estimate_line_id"]})
        titles = {r["id"]: r["title"] for r in conn.execute(
            f"SELECT id, title FROM estimate_lines WHERE id IN ({','.join('?' * len(lids))})", lids)}
        out = {}
        for t in items:
            e = last.get(t["id"])
            if not e:
                continue
            rule, was = t.get("master_id"), e["master_id"]
            master = rule or was
            if (rule and was and rule != was) or (not master and t.get("master_suggested")) \
                    or (master and (e["order_id"], master) in owed) or same_payment(e["order_id"], t):
                continue
            c = creds.get(e["creditor_id"])
            rest = effective_debt(c, cov.get(c["id"], {})) if c else 0
            line = c if c and rest + 0.01 >= t["amount"] else None
            out[t["id"]] = {"order_id": e["order_id"], "order_title": e["title"], "category": e["category"],
                            "master_id": master, "supplier": e["supplier"] if was or not rule else names.get(rule),
                            "creditor_id": line["id"] if line else None,
                            "line_rest": round(rest, 2) if line else None,
                            "line_title": titles.get(line["estimate_line_id"], line["name"]) if line else None}
        return out
    finally:
        conn.close()


@router.get("/inbox")
def inbox(
    source: str = Query("bank", pattern="^(bank|zen)$"),
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    search: Optional[str] = None,
    amount_min: Optional[float] = None,
    amount_max: Optional[float] = None,
    show_dismissed: bool = False,
    transaction_id: Optional[str] = None,
    limit: int = Query(100, le=2000),
    user=Depends(get_current_user),
):
    """Неразнесённые списания. payee_hint — подсказка поставщика/категории.

    Заграничные карты в инбокс не попадают: это личные деньги другой валюты,
    расходом по заказу они быть не могут (валютный замок 22.09.2026)."""
    bank_done, zen_done, degraded = _allocated_ids()
    dismissed = _dismissed_out_map(source)
    rules = _load_payee_rules()
    masters_match, name_to_id = _load_masters_matching()
    out = []
    truncated = False

    if source == "bank":
        conn = get_finance()
        try:
            # Авто-распределённые мимо инбокса: налоги → раздел «Налоги», переводы
            # между своими — не расход бизнеса, комиссии банка → «Регулярные траты»
            # (на заказы их не разнести).
            from routers.taxes import TAX_TX_SQL
            from routers.finance import OWN_TRANSFER_SQL, BANK_FEE_SQL
            sql = (f"SELECT * FROM transactions WHERE direction = 'out'"
                   f" AND NOT {TAX_TX_SQL} AND NOT {OWN_TRANSFER_SQL} AND NOT {BANK_FEE_SQL}")
            params: list = []
            if transaction_id is not None:
                sql += " AND CAST(id AS TEXT) = ?"; params.append(transaction_id)
            if date_from:
                sql += " AND date >= ?"; params.append(date_from)
            if date_to:
                sql += " AND date <= ?"; params.append(date_to)
            if amount_min is not None:
                sql += " AND amount >= ?"; params.append(amount_min)
            if amount_max is not None:
                sql += " AND amount <= ?"; params.append(amount_max)
            if search:
                sql += " AND (counterparty LIKE ? OR purpose LIKE ?)"; params += [f"%{search}%"] * 2
            # Разнесённые/скрытые отсеиваются в Python (разные файлы БД) → читаем
            # страницами, пока не набрали limit. «Запас limit*3» терял старые
            # неразнесённые, когда разнесённых большинство (тот же приём, что в payments).
            sql += " ORDER BY date DESC, id DESC LIMIT ? OFFSET ?"
            CHUNK, offset, done = 500, 0, False
            while not done and len(out) < limit:
                page = conn.execute(sql, params + [CHUNK, offset]).fetchall()
                if len(page) < CHUNK:
                    done = True
                offset += CHUNK
                for r in page:
                    if str(r["id"]) in bank_done:
                        continue
                    if str(r["id"]) in dismissed and not show_dismissed:
                        continue
                    res = _resolve_payee(r["counterparty"] or "", rules, masters_match)
                    # Контрагент помечен «личное» правилом — не бизнес-расход, мимо Разноски.
                    # «self» — перевод себе (11.09.2026): с р/с ИП это owner_draw, заводится
                    # скриптом/фин-агентом, в инбоксе не висит.
                    if res.get("entity_type") in ("personal", "self") and not show_dismissed:
                        continue
                    out.append({
                        "id": str(r["id"]), "source": "bank", "date": r["date"], "amount": r["amount"],
                        "counterparty": r["counterparty"], "purpose": r["purpose"], "bank": r["bank"],
                        "payee_hint": res.get("display_name"),
                        "category_hint": _guess_category(res.get("category")),
                        "dismissed_reason": dismissed.get(str(r["id"])),
                        **_payee_fields(res, name_to_id),
                    })
                    if len(out) >= limit:
                        truncated = not (done and r is page[-1])
                        break
        finally:
            conn.close()
    else:
        if not date_from and transaction_id is None:
            date_from = (date.today() - timedelta(days=ZEN_DEFAULT_DAYS)).isoformat()
        from zm_scope import scope_for
        import abroad_routes
        zscope = scope_for(user)
        route_scope = scope_for(None, owner=True)
        conn = get_zenmoney()
        try:
            # both_legs: в разноске кросс-строке делать нечего — это не расход
            frag, fparams = zscope.tx_sql(both_legs=True)
            sql = "SELECT * FROM zm_transactions WHERE outcome > 0 AND income = 0 AND deleted = 0" + frag
            params: list = list(fparams)
            if transaction_id is not None:
                sql += " AND id = ?"; params.append(transaction_id)
            if date_from:
                sql += " AND date >= ?"; params.append(date_from)
            if date_to:
                sql += " AND date <= ?"; params.append(date_to)
            if amount_min is not None:
                sql += " AND outcome >= ?"; params.append(amount_min)
            if amount_max is not None:
                sql += " AND outcome <= ?"; params.append(amount_max)
            if search:
                sql += " AND (payee LIKE ? OR comment LIKE ?)"; params += [f"%{search}%"] * 2
            sql += " ORDER BY date DESC, id DESC LIMIT ? OFFSET ?"
            import json as _json
            from routers.finance import zen_recurring_category
            from alloc_map import is_self, self_patterns
            pconn = get_production()
            try:
                zen_self_patterns = self_patterns(pconn)
            finally:
                pconn.close()
            # Переводы себе одиночными строками: подтверждённые Юрой и автопары
            # (self_transfers, 12.12.2026) — не деньги дела, в разноску не идут.
            import self_transfers
            # Сбой распознавания — fail-open: ничего не прячем (строки остаются в разноске),
            # признак degraded поднимается, как у неполного набора «уже разнесённых».
            try:
                st_skip = self_transfers.excluded_ids(self_transfers.status_map(zscope, date_from, date_to))
            except Exception:
                st_skip = set()
                degraded = True
            CHUNK, offset, done = 500, 0, False
            while not done and len(out) < limit:
                page = conn.execute(sql, params + [CHUNK, offset]).fetchall()
                if len(page) < CHUNK:
                    done = True
                offset += CHUNK
                for r in page:
                    if str(r["id"]) in zen_done:
                        continue
                    if str(r["id"]) in st_skip:
                        continue
                    # Не рублёвая нога — расходом по заказу быть не может.
                    if zscope.row_currency(r, "outcome") != "RUB":
                        continue
                    # Вывод себе за границу (Avosend, Корона…) — не расход
                    if abroad_routes.route_of(r, route_scope):
                        continue
                    # Перевод себе — не расход. Признак один: payee_rules
                    # entity_type='self' (ZEN_OWN_PAYEES убран 22.09.2026).
                    if is_self(r["payee"], zen_self_patterns):
                        continue
                    # Личные регулярки (подписки/связь/услуги карт) → «Регулярные траты».
                    if zen_recurring_category(r["payee"]):
                        continue
                    if str(r["id"]) in dismissed and not show_dismissed:
                        continue
                    res = _resolve_payee(r["payee"] or "", rules, masters_match)
                    # Контрагент помечен «личное» (друг, разовое) или «перевод себе» —
                    # в личном ZM-леджере трата остаётся, а из Разноски убираем.
                    if res.get("entity_type") in ("personal", "self") and not show_dismissed:
                        continue
                    try:
                        tags = _json.loads(r["tags"] or "[]")
                    except Exception:
                        tags = []
                    zen_cat = tags[0] if tags else ""
                    out.append({
                        "id": str(r["id"]), "source": "zen", "date": r["date"], "amount": r["outcome"],
                        "counterparty": r["payee"], "purpose": r["comment"], "account": r["outcome_account"],
                        "payee_hint": res.get("display_name"),
                        "category_hint": _guess_category(res.get("category") or _CATEGORY_RU.get(zen_cat) or zen_cat),
                        "zen_tag": _CATEGORY_RU.get(zen_cat) or zen_cat or None,
                        "dismissed_reason": dismissed.get(str(r["id"])),
                        **_payee_fields(res, name_to_id),
                    })
                    if len(out) >= limit:
                        truncated = not (done and r is page[-1])
                        break
        finally:
            conn.close()

    month, hints_failed = None, False
    if source == "bank" and transaction_id is None:
        # Подсказки — удобство: их сбой не должен ронять саму разноску, но виден в журнале и на экране.
        try:
            hints = _last_time_hints([t for t in out if not t["dismissed_reason"]]) if not degraded else {}
        except Exception:
            logging.getLogger(__name__).exception("Разноска: подсказки «как в прошлый раз» не посчитались")
            hints, hints_failed = {}, True
        for t in out:
            t["last_time"] = hints.get(t["id"])
        # «Месяц разнесён на N %» — по тому же набору списаний, что и очередь (без
        # налогов, своих переводов и комиссий). Только когда видна вся очередь.
        # Скрытое и личное — не разнесено: в доле не участвует, отдаётся отдельно.
        if not (degraded or truncated or show_dismissed or search or date_from or date_to
                or amount_min is not None or amount_max is not None):
            ym = date.today().strftime("%Y-%m")
            conn = get_finance()
            try:
                txs = conn.execute(
                    "SELECT id, amount FROM transactions WHERE direction = 'out' AND substr(date, 1, 7) = ?"
                    f" AND NOT {TAX_TX_SQL} AND NOT {OWN_TRANSFER_SQL} AND NOT {BANK_FEE_SQL}", (ym,)).fetchall()
            finally:
                conn.close()
            left = sum(t["amount"] for t in out if (t["date"] or "")[:7] == ym)
            done_sum = sum(r["amount"] or 0 for r in txs if str(r["id"]) in bank_done)
            month = {"month": ym, "total": round(done_sum + left, 2), "left": round(left, 2), "done": round(done_sum, 2),
                     "hidden": round(sum(r["amount"] or 0 for r in txs) - done_sum - left, 2)}

    # degraded: набор «уже разнесённых» неполный — часть строк может быть
    # ложно-свежей. UI обязан показать предупреждение вместо тихого списка.
    return {"items": out, "count": len(out), "truncated": truncated, "source": source,
            "degraded": degraded, "month": month, "hints_failed": hints_failed}


class LinkZenExpense(BaseModel):
    order_id: str
    expense_id: str
    transaction_id: str


@router.post("/link-zen-expense")
def link_zen_expense(body: LinkZenExpense, user=Depends(require_owner)):
    """Связать существующий расход с выплатой без второй строки в плане-факте."""
    conn = get_production()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            """SELECT e.* FROM expenses e JOIN orders o ON o.id=e.order_id
               WHERE e.id=? AND (o.id=? OR o.number=?)""",
            (body.expense_id, body.order_id, body.order_id),
        ).fetchone()
        if row is None:
            raise HTTPException(404, "Расход не найден в заказе")
        if row["zenmoney_tx_id"] == body.transaction_id:
            return dict(row)
        if row["zenmoney_tx_id"] or row["finance_tx_id"] or row["group_id"] or row["payment_source"] or row["settled_by"] not in (None, "cash"):
            raise HTTPException(409, "Расход уже связан или учтён в другом контуре расчётов")
        candidates = inbox(source="zen", transaction_id=body.transaction_id, limit=1, user=user)
        if candidates["degraded"]:
            raise HTTPException(503, "Фирма не смогла проверить существующие привязки")
        if not candidates["items"]:
            raise HTTPException(409, "Выплата ZenMoney отсутствует в очереди разноски")
        transaction = candidates["items"][0]
        if round(row["amount"], 2) != round(transaction["amount"], 2):
            raise HTTPException(409, "Суммы выплаты и расхода различаются")
        conn.execute("UPDATE expenses SET zenmoney_tx_id=?, matched_by='zen-reconcile' WHERE id=?",
                     (body.transaction_id, body.expense_id))
        audit(conn, "expense", body.expense_id, "update", "Расход связан с выплатой ZenMoney", before_row=row)
        updated = conn.execute("SELECT * FROM expenses WHERE id=?", (body.expense_id,)).fetchone()
        conn.commit()
        return dict(updated)
    finally:
        conn.close()


class LinkBankExpenses(BaseModel):
    order_id: str
    tx_id: str
    expense_ids: List[str]
    expected_amount: float


@router.post("/link-bank-expenses")
def link_bank_expenses(body: LinkBankExpenses, user=Depends(get_current_user)):
    """Связать списание банка с 1..N УЖЕ заведёнными расходами заказа (поручение Баффета 24.12.2026).

    Новых расходов не создаёт, суммы и обязательства не трогает — ставит только tx-ссылку.
    Всё или ничего; повтор с тем же набором — `already_linked` без записи и без следа в журнале.
    group_id намеренно НЕ ставится: откат группы (DELETE /groups/{id}) УДАЛЯЕТ расходы, а эти
    строки существовали до привязки."""
    from routers.orders import _plan_fact

    ids = list(dict.fromkeys(body.expense_ids))
    if not ids or len(ids) != len(body.expense_ids):
        raise HTTPException(400, "expense_ids: нужен непустой список без повторов")
    tx_id = str(body.tx_id)
    marks = ",".join("?" * len(ids))
    fin = get_finance()
    try:
        tx = fin.execute("SELECT * FROM transactions WHERE CAST(id AS TEXT) = ?", (tx_id,)).fetchone()
    finally:
        fin.close()
    if not tx:
        raise HTTPException(404, "Банковская операция не найдена")
    if tx["direction"] != "out":
        raise HTTPException(400, "Это поступление, а не списание — к расходам не привязывается")
    tx_amount = round(tx["amount"] or 0, 2)
    if tx_amount != round(body.expected_amount, 2):
        raise HTTPException(409, f"Сумма операции {tx_amount:g} ₽, а ожидалось {body.expected_amount:g} ₽")

    conn = get_production()
    try:
        conn.execute("BEGIN IMMEDIATE")
        order = conn.execute("SELECT id FROM orders WHERE id = ? OR number = ?",
                             (body.order_id, body.order_id)).fetchone()
        if not order:
            raise HTTPException(404, "Заказ не найден")
        oid = order["id"]

        def load():
            by_id = {r["id"]: r for r in conn.execute(
                f"SELECT * FROM expenses WHERE order_id = ? AND id IN ({marks})", [oid, *ids])}
            return [by_id[i] for i in ids if i in by_id]

        def answer(status, rows, fact):
            return {"status": status, "transaction_id": tx_id, "order_id": oid, "amount": tx_amount,
                    "cost_fact": fact, "items": [dict(r) for r in rows]}

        rows = load()
        if len(rows) != len(ids):
            missing = sorted(set(ids) - {r["id"] for r in rows})
            raise HTTPException(404, f"Нет таких расходов в заказе: {', '.join(missing)}")
        fact = _plan_fact(conn, oid, 0, 0)["cost_fact"]
        linked = {r["id"] for r in conn.execute("SELECT id FROM expenses WHERE finance_tx_id = ?", (tx_id,))}
        if linked == set(ids):
            return answer("already_linked", rows, fact)
        if linked:
            raise HTTPException(409, f"Операция уже привязана к другому набору расходов: {', '.join(sorted(linked))}")
        for r in rows:
            why = ("уже связан с другой операцией" if r["finance_tx_id"] or r["zenmoney_tx_id"]
                   else "входит в групповую разноску" if r["group_id"]
                   else "оплачен из кассы или подотчёта" if r["payment_source"]
                   else f"закрыт не деньгами (settled_by={r['settled_by']})" if r["settled_by"] not in (None, "cash")
                   else None)
            if why:
                raise HTTPException(409, f"Расход «{r['title']}» ({r['id']}) {why}")
        total = round(sum(r["amount"] or 0 for r in rows), 2)
        if total != tx_amount:
            raise HTTPException(409, f"Сумма расходов {total:g} ₽ не равна операции {tx_amount:g} ₽")
        # Те же правила, что у «Разноски»: занятые, скрытые, налоги, комиссии, переводы себе — мимо.
        queue = inbox(source="bank", date_from=None, date_to=None, search=None, amount_min=None, amount_max=None,
                      show_dismissed=False, transaction_id=tx_id, limit=1, user=user)
        if queue["degraded"]:
            raise HTTPException(503, "Фирма не смогла проверить существующие привязки — повтори через минуту")
        if not queue["items"]:
            raise HTTPException(409, "Операции нет в очереди разноски: она уже учтена в другом месте "
                                     "(обязательство, лицевой счёт, подотчёт), скрыта или это налог/комиссия/перевод себе")
        for r in rows:
            conn.execute("UPDATE expenses SET finance_tx_id = ?, matched_by = 'bank-reconcile' WHERE id = ?",
                         (tx_id, r["id"]))
            audit(conn, "expense", r["id"], "link",
                  f"Расход «{r['title']}» связан со списанием банка от {tx['date']}", before_row=r)
        # 🔒 Ссылка не имеет права двигать себестоимость. У транзита _transit_facts берёт одну строку
        # на пару (tx, заказ), и вторая выпала бы из факта — тогда откат (транзакцию закроет close()).
        after = _plan_fact(conn, oid, 0, 0)["cost_fact"]
        if round(after - fact, 2):
            raise HTTPException(409, f"cost_would_change: себестоимость заказа изменилась бы с {fact:g} на {after:g} ₽ "
                                     "(транзитный заказ считает одну строку на операцию) — не привязано")
        result = answer("linked", load(), after)
        conn.commit()
        return result
    finally:
        conn.close()


class Allocation(BaseModel):
    # order_id пуст → строка уходит «без заказа» с назначением purpose
    # (запас / собственный образец / общехозяйственное, ТЗ stock_and_samples 01.08.2026).
    order_id: Optional[str] = None
    purpose: Optional[str] = None       # stock | sample | overhead | contractor_pay | contractor_third_party
    amount: float
    # Гранулярность по строке: своя категория/подрядчик/поставщик на каждый заказ.
    # Если не заданы — берём из тела (обратная совместимость со старым форматом).
    category: Optional[str] = None
    master_id: Optional[str] = None
    supplier: Optional[str] = None
    creditor_id: Optional[str] = None   # какое обязательство гасит эта строка
    # Расход по допработе заказа (order_extras.id, ТЗ extra_works 01.08.2026):
    # «это по допу», а не по смете — в план-факт основной сметы такой расход не идёт.
    extra_id: Optional[str] = None


class FromTxIn(BaseModel):
    source: str                      # bank | zen
    tx_id: str
    title: Optional[str] = None
    category: str = "other"
    supplier: Optional[str] = None
    master_id: Optional[str] = None
    expense_date: Optional[str] = None
    allocations: List[Allocation]


@router.post("/from-tx", status_code=201)
def create_from_tx(body: FromTxIn):
    """Разнести транзакцию на 1..N заказов. N>1 — одна поездка на несколько заказов."""
    from routers.orders import EXPENSE_CATEGORIES, _check_extra
    from routers.general_expenses import PURPOSES, LEDGER_PURPOSES
    from creditor_payments import paid_past_expenses, record as record_payment

    if body.source not in ("bank", "zen"):
        raise HTTPException(status_code=400, detail="source must be bank|zen")
    if body.category not in EXPENSE_CATEGORIES:
        raise HTTPException(status_code=400, detail=f"category must be one of {'|'.join(EXPENSE_CATEGORIES)}")
    if not body.allocations:
        raise HTTPException(status_code=400, detail="allocations required")
    if any(a.amount is None or a.amount <= 0 for a in body.allocations):
        raise HTTPException(status_code=400, detail="each allocation amount must be > 0")
    for a in body.allocations:
        if a.category and a.category not in EXPENSE_CATEGORIES:
            raise HTTPException(status_code=400, detail=f"category must be one of {'|'.join(EXPENSE_CATEGORIES)}")
        if not a.order_id and not a.purpose:
            raise HTTPException(status_code=400, detail=f"строке нужен order_id либо purpose ({'|'.join(PURPOSES)})")
        if a.order_id and a.purpose:
            # purpose заполняется ТОЛЬКО при order_id IS NULL (см. general_expenses).
            # Молча уронить его в заказной ветке нельзя: клиент считает, что завёл
            # запас, а строка легла в себестоимость заказа.
            raise HTTPException(
                status_code=400,
                detail="order_id и purpose взаимоисключающие: расход либо на заказ, либо общий "
                       f"({'|'.join(PURPOSES)})")
        if a.purpose and a.purpose not in PURPOSES:
            raise HTTPException(status_code=400, detail=f"purpose must be {'|'.join(PURPOSES)}")
        if a.purpose in LEDGER_PURPOSES and not (a.master_id or body.master_id):
            # Оборот лицевого счёта без мастера повис бы в воздухе: деньги ушли,
            # ни заказ, ни лицевой счёт их не видят.
            raise HTTPException(status_code=400,
                                detail=f"purpose={a.purpose} требует master_id (чей это лицевой счёт)")

    # Транзакция должна существовать и быть ещё не разнесённой
    bank_done, zen_done, degraded = _allocated_ids()
    if degraded:
        # Набор «уже разнесённых» неполный — создание расхода сейчас рискует
        # дублем на тот же перевод. Тот же паттерн, что в payments.py.
        raise HTTPException(status_code=503, detail="Список разнесённых транзакций прочитан не полностью — попробуй ещё раз через минуту")
    if body.source == "bank":
        if str(body.tx_id) in bank_done:
            raise HTTPException(status_code=409, detail="Транзакция уже разнесена")
        c = get_finance()
        try:
            tx = c.execute("SELECT * FROM transactions WHERE id = ?", (body.tx_id,)).fetchone()
        finally:
            c.close()
        if not tx:
            raise HTTPException(status_code=404, detail="Транзакция не найдена")
        tx_amount, tx_date = tx["amount"], tx["date"]
        tx_payee, tx_note = tx["counterparty"], tx["purpose"]
    else:
        if str(body.tx_id) in zen_done:
            raise HTTPException(status_code=409, detail="Транзакция уже разнесена")
        c = get_zenmoney()
        try:
            tx = c.execute("SELECT * FROM zm_transactions WHERE id = ?", (body.tx_id,)).fetchone()
        finally:
            c.close()
        if not tx:
            raise HTTPException(status_code=404, detail="Транзакция не найдена")
        # 🔒 Себестоимость заказа ведётся в рублях. Трата с заграничной карты
        # (или со счёта, валюта которого ещё не назначена) расходом по заказу
        # стать не может: курс у неё свой, и в план-факт она пришла бы как рубли.
        from zm_scope import scope_for
        zcur = scope_for(None, owner=True).row_currency(tx, "outcome")
        if zcur != "RUB":
            raise HTTPException(
                status_code=400,
                detail="foreign_currency_tx: транзакция не в рублях (%s) — расходом по заказу не заводится"
                       % (zcur if zcur != "unknown" else "валюта счёта не назначена"),
            )
        tx_amount, tx_date = tx["outcome"], tx["date"]
        tx_payee, tx_note = tx["payee"], tx["comment"]

    total = round(sum(a.amount for a in body.allocations), 2)
    if abs(total - round(tx_amount or 0, 2)) > 0.01:
        raise HTTPException(
            status_code=400,
            detail=f"Сумма разноски {total} не сходится с транзакцией {round(tx_amount or 0, 2)}"
        )

    title = (body.title or tx_payee or tx_note or "Расход").strip()
    supplier = body.supplier or tx_payee
    exp_date = body.expense_date or (tx_date or "")[:10] or None
    group_id = str(uuid4()) if len(body.allocations) > 1 else None
    fin_id = body.tx_id if body.source == "bank" else None
    zen_id = body.tx_id if body.source == "zen" else None
    src = "bank" if body.source == "bank" else "zenmoney"

    conn = get_production()
    try:
        conn.execute("BEGIN IMMEDIATE")
        fresh_bank, fresh_zen, degraded = _allocated_ids()
        if degraded:
            raise HTTPException(503, "Фирма не смогла проверить существующие привязки")
        if str(body.tx_id) in (fresh_bank if body.source == "bank" else fresh_zen):
            raise HTTPException(409, "Транзакция уже разнесена")
        # Мастер обязан существовать: непустой, но выдуманный id создавал расход,
        # который не виден ни в заказе (order_id IS NULL), ни на одном лицевом счёте
        # (_entries ищет по master_id) — ровно то, что проверка должна была исключить.
        for mid in {a.master_id or body.master_id for a in body.allocations
                    if a.purpose in LEDGER_PURPOSES}:
            if not conn.execute("SELECT 1 FROM masters WHERE id = ?", (mid,)).fetchone():
                raise HTTPException(status_code=404, detail=f"Подрядчик не найден: {mid}")
        col = "finance_tx_id" if body.source == "bank" else "zenmoney_tx_id"
        created = []
        for a in body.allocations:
            if a.purpose and not a.order_id:
                # Часть перевода не относится ни к какому заказу: запас/образец/общехоз.
                # Обязательства не гасит (они у заказов), tx-ссылка остаётся — иначе
                # инбокс посчитает транзакцию неразнесённой и заведёт дубль.
                eid = str(uuid4())
                conn.execute(
                    """INSERT INTO expenses (id, order_id, title, amount, category, supplier, master_id,
                                             expense_date, source, finance_tx_id, zenmoney_tx_id,
                                             group_id, purpose, match_status, matched_by, created_at)
                       VALUES (?, NULL, ?, ?, ?, ?, ?, COALESCE(?, date('now')), ?, ?, ?, ?, ?, 'manual', 'inbox', datetime('now'))""",
                    (eid, title, a.amount, a.category or body.category, a.supplier or supplier,
                     a.master_id or body.master_id, exp_date, src, fin_id, zen_id, group_id, a.purpose))
                created.append(eid)
                continue
            o = conn.execute("SELECT id FROM orders WHERE id = ? OR number = ?", (a.order_id, a.order_id)).fetchone()
            if not o:
                raise HTTPException(status_code=404, detail=f"Заказ не найден: {a.order_id}")
            oid = o["id"]
            # Per-row поля с откатом на тело (обратная совместимость)
            row_cat = a.category or body.category
            row_master = a.master_id or body.master_id
            row_supplier = a.supplier or supplier

            # Гашение обязательства. Явный creditor_id из строки, иначе авто-поиск
            # открытого обязательства этого заказа с тем же подрядчиком (по имени)
            # или уже привязанного к этой транзакции.
            cred, paid_cred = a.creditor_id, None
            if cred:
                # Строка гасит конкретное обязательство — двигаем paid и линкуем tx.
                c = conn.execute("SELECT id, name, total, paid FROM creditors WHERE id = ? AND order_id = ?", (cred, oid)).fetchone()
                if c:
                    # Первый же расход на обязательстве выключает его paid из факта и лицевого счёта:
                    # прежняя оплата мимо расходов пропала бы, и мастеру заплатили бы дважды.
                    past = paid_past_expenses(conn, cred)
                    if past > 0.01:
                        raise HTTPException(409, f"По обязательству «{c['name']}» уже оплачено {past:g} ₽ без расхода. "
                                                 "Если оплата привязана операцией — привяжи и эту в «Обязательствах» либо отвяжи ту и "
                                                 "разнеси обе. Если отмечена руками — верни «Оплачено» к сумме расходов, разнеси "
                                                 "операцию, а прежнюю оплату внеси расходом")
                    new_paid = round((c["paid"] or 0) + a.amount, 2)
                    # Погашено целиком — закрываем С ПРИЧИНОЙ: строка без closed_reason
                    # читалась лицевым счётом как «списано», а не «оплачено».
                    conn.execute(
                        f"""UPDATE creditors
                            SET paid = ?, {col} = COALESCE({col}, ?),
                                closed_at = CASE WHEN ? >= total - 0.01 AND status != 'closed'
                                                 THEN datetime('now') ELSE closed_at END,
                                closed_reason = CASE WHEN ? >= total - 0.01
                                                     THEN COALESCE(closed_reason, 'paid_in_full') ELSE closed_reason END,
                                status = CASE WHEN ? >= total - 0.01 THEN 'closed' ELSE status END
                            WHERE id = ?""",
                        (new_paid, body.tx_id, new_paid, new_paid, new_paid, cred)
                    )
                    paid_cred = cred
                else:
                    cred = None  # чужое/несуществующее обязательство — не гасим
            if not cred:
                # Связать с обязательством, уже привязанным к этой транзакции (только линк).
                cr = conn.execute(f"SELECT id FROM creditors WHERE order_id = ? AND {col} = ?", (oid, body.tx_id)).fetchone()
                if cr:
                    cred = cr["id"]

            eid = str(uuid4())
            conn.execute(
                """INSERT INTO expenses (id, order_id, title, amount, category, supplier, master_id,
                                         expense_date, source, creditor_id, finance_tx_id, zenmoney_tx_id,
                                         group_id, extra_id, match_status, matched_by, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, COALESCE(?, date('now')), ?, ?, ?, ?, ?, ?, 'manual', 'inbox', datetime('now'))""",
                (eid, oid, title, a.amount, row_cat, row_supplier, row_master,
                 exp_date, src, cred, fin_id, zen_id, group_id,
                 # Доп обязан быть допом ЭТОГО заказа — как и creditor_id выше:
                 # чужой id увёл бы траты в cost_fact допа другого заказа.
                 _check_extra(conn, oid, a.extra_id))
            )
            if paid_cred:
                # сколько эта строка прибавила обязательству — столько вернёт откат
                record_payment(conn, paid_cred, body.source, body.tx_id, a.amount, eid)
            created.append(eid)
        # Разнесли по-настоящему → скрытие (если было) снимаем, как в payments.
        conn.execute(
            "DELETE FROM inbox_dismissed WHERE tx_id = ? AND source = ?",
            (str(body.tx_id), _DISMISS_OUT.get(body.source, "bank-out")),
        )
        conn.commit()
        rows = [dict(r) for r in conn.execute(
            f"SELECT * FROM expenses WHERE id IN ({','.join('?' * len(created))})", created
        ).fetchall()]
        return {"ok": True, "group_id": group_id, "created": len(rows), "items": rows}
    finally:
        conn.close()


class DismissOutIn(BaseModel):
    source: str = "bank"             # bank | zen
    reason: Optional[str] = None


@router.post("/inbox/{tx_id}/dismiss")
def dismiss_out_tx(tx_id: str, body: Optional[DismissOutIn] = None):
    """Скрыть списание из инбокса: внутренний перевод между своими счетами, возврат…
    Транзакция уходит из Разноски; помеченные «Перевод между своими» ещё и
    исключаются из оборотов ДДС (finance._transfer_tx_ids)."""
    src = (body.source if body else "bank")
    if src not in _DISMISS_OUT:
        raise HTTPException(status_code=400, detail="source must be bank|zen")
    conn = get_production()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO inbox_dismissed (tx_id, source, reason) VALUES (?, ?, ?)",
            (str(tx_id), _DISMISS_OUT[src], body.reason if body else None),
        )
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


@router.delete("/inbox/{tx_id}/dismiss")
def undismiss_out_tx(tx_id: str, source: str = Query("bank", pattern="^(bank|zen)$")):
    conn = get_production()
    try:
        conn.execute(
            "DELETE FROM inbox_dismissed WHERE tx_id = ? AND source = ?",
            (str(tx_id), _DISMISS_OUT[source]),
        )
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


@router.get("/map")
def expenses_map():
    """Куда разнесены СПИСАНИЯ — зеркало orders.payments-map для поступлений.

    В ДДС было видно, к каким заказам привязаны приходы, но не расходы: транзакция
    выглядела неразнесённой, хотя деньги давно разложены по заказам, а откатить
    ошибочную разноску можно было только зайдя в один из затронутых заказов.

    Ключ — id транзакции строкой (в finance.db он INTEGER, в zenmoney UUID),
    с префиксом источника, чтобы id банка и ZenMoney не столкнулись."""
    conn = get_production()
    try:
        rows = conn.execute(
            """SELECT e.id AS expense_id, e.amount, e.expense_date, e.category, e.title,
                      e.group_id, e.finance_tx_id, e.zenmoney_tx_id, e.purpose, e.matched_by,
                      o.id AS order_id, o.number, o.title AS order_title
               FROM expenses e LEFT JOIN orders o ON o.id = e.order_id
               WHERE e.finance_tx_id IS NOT NULL OR e.zenmoney_tx_id IS NOT NULL"""
        ).fetchall()
        out = {}
        for r in rows:
            d = dict(r)
            key = (f"bank:{d['finance_tx_id']}" if d["finance_tx_id"]
                   else f"zen:{d['zenmoney_tx_id']}")
            out.setdefault(key, []).append(d)
        return out
    finally:
        conn.close()


@router.delete("/groups/{group_id}")
def delete_group(group_id: str):
    """Откат всей разноски одной поездки/платежа. Обязательства, которые она оплатила,
    снова становятся долгом (creditor_payments.undo_expenses)."""
    from creditor_payments import undo_expenses
    conn = get_production()
    try:
        conn.execute("BEGIN IMMEDIATE")
        returned = undo_expenses(conn, conn.execute("SELECT * FROM expenses WHERE group_id = ?", (group_id,)).fetchall())
        # Касса фондов: снять связанные движения, иначе после отката группы
        # в кассе остаются фантомные списания (образец — delete_expense).
        conn.execute(
            "DELETE FROM fund_transactions WHERE expense_id IN (SELECT id FROM expenses WHERE group_id = ?)",
            (group_id,))
        cur = conn.execute("DELETE FROM expenses WHERE group_id = ?", (group_id,))
        conn.commit()
        if not cur.rowcount:
            raise HTTPException(status_code=404, detail="Not found")
        return {"ok": True, "deleted": cur.rowcount, "obligations_returned": returned}
    finally:
        conn.close()

from fastapi import APIRouter, Query, HTTPException, Depends
from typing import Optional
from auth import get_current_user
from audit import audit
from pydantic import BaseModel
from db import get_zenmoney, get_analytics, get_production
from privacy import require_owner
import third_party
from zm_scope import ABROAD_LABEL, CURRENCY_SIGNS, scope_for
import abroad_routes
import textsearch
import zm_merge
import json
import logging
import re
import subprocess
from datetime import datetime, timedelta

router = APIRouter()
logger = logging.getLogger(__name__)


def _is_transfer(row) -> bool:
    """Строка с двумя ногами — перевод/обмен между счетами.

    🔒 Считается по СЫРЫМ суммам строки, а не по остатку после вычета чужих
    денег (`third_party.own_legs`): помеченная нога обнуляется, и перевод
    иначе переезжает в расходы (или доходы) на всю встречную сумму."""
    return float(row["income"] or 0) > 0 and float(row["outcome"] or 0) > 0


_CATEGORY_RU: dict[str, str] = {
    "Entertainment":       "Развлечения",
    "Food & Drink":        "Еда",
    "Food and Drink":      "Еда",
    "Transport":           "Транспорт",
    "Shopping":            "Покупки",
    "Health & Fitness":    "Здоровье",
    "Health and Fitness":  "Здоровье",
    "Travel":              "Путешествия",
    "Home":                "Дом",
    "Education":           "Образование",
    "Personal Care":       "Личный уход",
    "Bills & Utilities":   "Коммунальные",
    "Bills and Utilities": "Коммунальные",
    "Clothing":            "Одежда",
    "Groceries":           "Продукты",
    "Auto & Transport":    "Авто/транспорт",
    "Business Services":   "Услуги",
    "Transfers":           "Переводы",
    "Income":              "Доходы",
    "Delivery":            "Доставка",
    "Taxi":                "Такси",
    "Restaurants":         "Рестораны",
    "Coffee Shops":        "Кофе",
    "Gas & Fuel":          "Топливо",
    "Parking":             "Парковка",
    "Gym":                 "Спортзал",
    "Pharmacy":            "Аптека",
    "Electronics":         "Электроника",
    "Supermarkets":        "Супермаркеты",
    "General":             "Разное",
    "Cash & ATM":          "Наличные",
    "Fees & Charges":      "Комиссии",
    "Insurance":           "Страхование",
    "Investments":         "Инвестиции",
    "Loans":               "Кредиты",
    "Salary":              "Зарплата",
    "Freelance":           "Фриланс",
}


@router.post("/sync")
def sync_zenmoney(user=Depends(require_owner)):
    """Принудительная синхронизация с ZenMoney API."""
    try:
        result = subprocess.run(
            ["python3", "/opt/fin-agent/tools/zenmoney.py", "sync"],
            capture_output=True, text=True, timeout=60
        )
        if result.returncode != 0:
            return {"ok": False, "error": result.stderr.strip() or "sync failed"}
        return {"ok": True, "output": result.stdout.strip()}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "timeout (60s)"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@router.get("/accounts")
def get_accounts(region: Optional[str] = None, user=Depends(get_current_user)):
    """Счета, видимые пользователю, КАЖДЫЙ со своей валютой.

    По умолчанию — ТОЛЬКО домашний контур: заграничные карты живут в своём
    разделе (решение Юры 23.09.2026), иначе один и тот же остаток показывается
    в двух местах. `?region=ge` — счета конкретной страны (для её раздела).

    Форма ответа прежняя (id/title/type/balance) плюс `currency` — фронт не ломается.
    type='cash' исключён: отрицательный «кэш» — артефакт трекинга ZenMoney."""
    return [a.as_dict() for a in scope_for(user).accounts(region=region or None)]


@router.get("/accounts-summary")
def get_accounts_summary(region: Optional[str] = None, user=Depends(get_current_user)):
    """Итоги ПО ВАЛЮТАМ вместо одного числа: сложить лари с рублями нельзя.
    Как и /accounts — по умолчанию домашний контур."""
    s = scope_for(user)
    reg = region or None
    return {"totals": s.totals(region=reg),
            "pending_count": s.pending_count(region=reg) if s.is_owner else 0,
            # Счета с одинаковым названием: остатки считаются, строки — нет.
            "ambiguous_count": s.ambiguous_count() if s.is_owner else 0,
            # Скрытые владельцем: в итогах их нет, вернуть можно из «Личных».
            "hidden_accounts": [a.as_dict() for a in s.accounts(include_cash=True, region=reg, include_hidden=True)
                                if a.hidden] if s.is_owner else [],
            "is_owner": s.is_owner}


class AccountMetaUpdate(BaseModel):
    currency: Optional[str] = None
    region: Optional[str] = None
    visibility: Optional[str] = None
    note: Optional[str] = None
    hidden: Optional[bool] = None     # убрать из списка и итогов (только домашний счёт)


@router.get("/account-meta")
def get_account_meta(user=Depends(require_owner)):
    """Реестр счетов: валюта, регион, видимость, «не настроено». Только владельцу —
    это карта личного контура, а не справочник."""
    s = scope_for(user)
    return {
        "accounts": [a.as_dict() for a in s.accounts(include_cash=True, include_hidden=True)],
        "currencies": list(CURRENCY_SIGNS.keys()),
        "pending_count": s.pending_count(),
    }


@router.patch("/account-meta/{account_id}")
def set_account_meta(account_id: str, body: AccountMetaUpdate, user=Depends(require_owner)):
    """Назначить счёту валюту / регион / видимость.

    Неоднозначное название («Universal Account» у трёх счетов BOG) валюту не
    оживит: линза всё равно держит такой счёт как pending, потому что в
    zm_transactions ноги хранятся НАЗВАНИЕМ. Сначала переименование в ZenMoney
    и полный пересинк, потом уже назначение."""
    fields = {k: v for k, v in body.model_dump(exclude_unset=True).items() if v is not None}
    if not fields:
        raise HTTPException(status_code=400, detail="Нечего менять")
    if "currency" in fields and fields["currency"] not in CURRENCY_SIGNS and fields["currency"] != "unknown":
        raise HTTPException(status_code=400, detail=f"Валюта должна быть из списка: {', '.join(CURRENCY_SIGNS)}")
    if "visibility" in fields and fields["visibility"] not in ("public", "private", "pending"):
        raise HTTPException(status_code=400, detail="visibility: public | private | pending")

    zconn = get_zenmoney()
    try:
        acc = zconn.execute("SELECT id, title FROM zm_accounts WHERE id = ?", (account_id,)).fetchone()
    finally:
        zconn.close()
    if not acc:
        raise HTTPException(status_code=404, detail="Счёт не найден в ZenMoney")

    conn = get_production()
    try:
        before = conn.execute("SELECT * FROM zm_account_meta WHERE account_id = ?", (account_id,)).fetchone()
        old = dict(before) if before else {}
        # Операции раздела страны отбираются по списку её счетов: скрытый счёт
        # унёс бы с собой и траты.
        if fields.get("hidden", old.get("hidden")) and fields.get("region", old.get("region")):
            raise HTTPException(status_code=400, detail="Скрыть можно только домашний счёт, не счёт раздела страны")
        if not before:
            conn.execute("INSERT INTO zm_account_meta (account_id, title) VALUES (?, ?)", (account_id, acc["title"]))
        sets = ", ".join(f"{k} = ?" for k in fields)
        conn.execute(f"UPDATE zm_account_meta SET {sets}, title = ?, updated_at = datetime('now') WHERE account_id = ?",
                     list(fields.values()) + [acc["title"], account_id])
        audit(conn, "zm_account", account_id, "update",
              f"Счёт «{acc['title']}»: {', '.join(f'{k}={v}' for k, v in fields.items())}", before_row=before)
        conn.commit()
        row = conn.execute("SELECT * FROM zm_account_meta WHERE account_id = ?", (account_id,)).fetchone()
        return dict(row)
    finally:
        conn.close()


@router.get("/balance-at-date")
def get_balance_at_date(date: str, user=Depends(get_current_user)):
    """Остаток на дату D (включительно) = текущий баланс − движения ПОСЛЕ D (истории баланса нет)."""
    try:
        datetime.strptime(date, "%Y-%m-%d")
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="date должна быть в формате YYYY-MM-DD")
    scope = scope_for(user)
    conn = get_zenmoney()
    try:
        # Счета берём из линзы: приватные и ненастроенные сюда не попадают,
        # а у каждого известна валюта (type='cash' линза отсекает сама).
        # Домашний контур: заграничные карты показываются в своём разделе.
        rows = [a for a in scope.home_accounts() if a.configured]
        accounts = []
        for r in rows:
            # В zm_transactions income_account/outcome_account хранят НАЗВАНИЕ счёта (title), не id.
            inflow = conn.execute(
                "SELECT COALESCE(SUM(income),0) s FROM zm_transactions WHERE income_account=? AND date>? AND deleted=0",
                (r.title, date),
            ).fetchone()["s"]
            outflow = conn.execute(
                "SELECT COALESCE(SUM(outcome),0) s FROM zm_transactions WHERE outcome_account=? AND date>? AND deleted=0",
                (r.title, date),
            ).fetchone()["s"]
            accounts.append({
                "id": r.id, "title": r.title, "currency": r.currency,
                "balance": round(r.balance - (inflow - outflow), 2),
            })
        # `total` остаётся, но считается ТОЛЬКО по рублям: экран остатка на дату
        # рублёвый, а складывать ₾ с ₽ нельзя. Полная раскладка — в `totals`.
        totals = {}
        for a in accounts:
            totals[a["currency"]] = round(totals.get(a["currency"], 0) + a["balance"], 2)
        return {"accounts": accounts, "total": totals.get("RUB", 0.0), "date": date,
                "totals": [{"currency": c, "total": t, "sign": CURRENCY_SIGNS.get(c, "")}
                           for c, t in sorted(totals.items())]}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"zenmoney.db недоступна: {e}")
    finally:
        conn.close()


def _decorate(r, scope, currency, rules, route_scope, unmerged) -> dict:
    """Строка ленты «как видит пользователь»: маска, валюты ног, категория, маршрут.
    Общая для /transactions и /statement."""
    split = zm_merge.is_split(r, route_scope, unmerged)
    # Маска — последним действием: она обнуляет вторую ногу, а это
    # признак расхода во всём проекте (см. zm_scope.Scope.mask).
    d = scope.mask(r, split=split)
    if split:
        d["unmerged"] = True
    d["currency"] = currency
    if not d.get("masked"):
        # У замаскированной кросс-строки валюты ног проставила сама
        # маска (вторая нога — None). Пересчёт из сырой строки вернул
        # бы наружу валюту приватной ноги.
        d["outcome_currency"] = scope.row_currency(r, "outcome")
        d["income_currency"] = scope.row_currency(r, "income")
    d["tags"] = json.loads(d.get("tags") or "[]")
    resolved = _resolve_payee((d.get("payee") or "").strip(), rules, [])
    zen_cat = d["tags"][0] if d["tags"] else ""
    d["display_category"] = resolved.get("category") or _CATEGORY_RU.get(zen_cat) or (zen_cat or None)
    route = abroad_routes.route_of(r, route_scope, unmerged)
    if route:
        d["abroad"] = True
        if scope.is_owner:
            d["abroad_route"] = abroad_routes.TITLES[route]
            title = abroad_routes.TITLES[route]
            d["display_category"] = (
                title if route in abroad_routes.SELF_TITLED
                else f"{ABROAD_LABEL} · {title}")
        else:
            # Маршрут, получатель и назначение — личный контур владельца
            d["payee"], d["comment"], d["display_category"] = ABROAD_LABEL, None, ABROAD_LABEL
    return d


def _account_match(conn, account: str) -> tuple[str, list[str]]:
    """Счёт любой из ног по части названия. LIKE в SQLite не сворачивает регистр кириллицы,
    поэтому обе стороны приводит textsearch; название ищем фразой, а не словами вразброс."""
    textsearch.install(conn)
    return ("(instr(fnorm(outcome_account), ?) > 0 OR instr(fnorm(income_account), ?) > 0)",
            [textsearch.norm(account)] * 2)


@router.get("/transactions")
def get_transactions(
    month: Optional[str] = None,
    account: Optional[str] = None,
    search: Optional[str] = None,
    currency: Optional[str] = None,
    limit: int = Query(200, le=1000),
    user=Depends(get_current_user),
):
    """Лента личных транзакций.

    `currency` — валютный контур (по умолчанию рублёвый): строка попадает в ленту,
    если хотя бы одна её нога в этой валюте. Без фильтра лента смешивала бы
    рублёвые покупки с лари, а суммы внизу экрана считались бы по разным деньгам.
    """
    scope = scope_for(user)
    currency = (currency or "RUB").upper()
    conn = get_zenmoney()
    try:
        frag, fparams = scope.tx_sql()
        sql = "SELECT * FROM zm_transactions WHERE deleted=0" + frag
        params = list(fparams)

        if month:
            y, m = int(month[:4]), int(month[5:7])
            m2, y2 = (m + 1, y) if m < 12 else (1, y + 1)
            sql += " AND date >= ? AND date < ?"
            params += [f"{month}-01", f"{y2}-{m2:02d}-01"]

        if account:
            # Фильтр проверяем линзой: поиск по чужому названию иначе работал бы
            # как «прощупать» приватный счёт по ответу (пусто/не пусто).
            if not scope.title_visible(account):
                return []
            cond, vals = _account_match(conn, account)
            sql += f" AND {cond}"
            params += vals

        if search:
            textsearch.install(conn)
            cond, vals = textsearch.sql_match(search, ["payee", "comment", "tags"])
            sql += f" AND {cond}"
            params += vals

        # Лимит применяем ПОСЛЕ валютного отбора: иначе 200 строк выбирались бы
        # по всем контурам сразу и рублёвая лента редела бы на глазах.
        sql += " ORDER BY date DESC LIMIT ?"
        params.append(limit * 5)

        rows = conn.execute(sql, params).fetchall()
        rules = _load_payee_rules()
        route_scope = scope_for(None, owner=True)
        unmerged = zm_merge.load_marks()
        result = []
        for r in rows:
            if not scope.row_in_currency(r, currency):
                continue
            if not scope.visible(r):
                continue
            d = _decorate(r, scope, currency, rules, route_scope, unmerged)
            result.append(d)
            if len(result) >= limit:
                break
        return result
    finally:
        conn.close()


@router.get("/statement")
def get_statement(
    date_from: str,
    date_to: str,
    account: Optional[str] = None,
    direction: Optional[str] = Query(None, pattern="^(in|out|transfer)$"),
    currency: Optional[str] = None,
    search: Optional[str] = None,
    offset: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
    user=Depends(get_current_user),
):
    """Построчная выписка ZenMoney для разноски (поручение Баффета 12.12.2026).

    Та же линза, что у ленты (`_decorate`: маска, валюты ног, категория), плюс
    направление строки, признак «перевод между своими» и связь с записью Фирмы
    (`alloc_map`). Валюта — по умолчанию ВСЕ: у каждой ноги своя. Пустой ответ
    при `available=true` = операций нет; недоступная база — 503, а не пусто."""
    import sqlite3
    from datetime import date as _date
    import alloc_map
    try:
        d1, d2 = _date.fromisoformat(date_from), _date.fromisoformat(date_to)
    except ValueError:
        raise HTTPException(400, "date_from/date_to — YYYY-MM-DD")
    if d1 > d2:
        raise HTTPException(400, "date_from позже date_to")
    if (d2 - d1).days > 366:
        raise HTTPException(400, "период не длиннее года — листай по частям")
    cur = (currency or "").upper() or None
    scope = scope_for(user)
    try:
        conn = get_zenmoney()
    except sqlite3.Error as e:
        raise HTTPException(503, f"zenmoney.db недоступна: {e}")
    try:
        frag, fparams = scope.tx_sql()
        sql = "SELECT * FROM zm_transactions WHERE deleted=0 AND date >= ? AND date <= ?" + frag
        params = [d1.isoformat(), d2.isoformat(), *fparams]
        if account:
            if not scope.title_visible(account):
                raise HTTPException(404, "счёт не найден среди доступных")
            cond, vals = _account_match(conn, account)
            sql += f" AND {cond}"
            params += vals
        if search:
            textsearch.install(conn)
            cond, vals = textsearch.sql_match(search, ["payee", "comment"])
            sql += f" AND {cond}"
            params += vals
        sql += " ORDER BY date DESC, changed DESC, id"
        rows = conn.execute(sql, params).fetchall()
        meta = dict(conn.execute("SELECT key, value FROM zm_meta WHERE key IN ('last_success_at')").fetchall())
        latest = conn.execute("SELECT MAX(date) FROM zm_transactions WHERE deleted=0").fetchone()[0]
    except sqlite3.Error as e:
        raise HTTPException(503, f"zenmoney.db недоступна: {e}")
    finally:
        conn.close()

    rules = _load_payee_rules()
    route_scope = scope_for(None, owner=True)
    unmerged = zm_merge.load_marks()
    built = alloc_map.build(scope=scope)
    amap, degraded = built.get("map", {}), built.get("degraded") or []
    pconn = get_production()
    try:
        self_pats = alloc_map.self_patterns(pconn)
    finally:
        pconn.close()

    import self_transfers
    # Пометка «перевод себе» — надстройка над выпиской: её сбой не роняет выписку, а
    # показывается деградацией (smap пуст → ничего не скрыто, own_transfer по прочим признакам).
    try:
        smap = self_transfers.status_map(scope, d1.isoformat(), d2.isoformat())
    except Exception as e:
        smap = {}
        degraded = list(degraded) + [f"self_transfers: {e}"]

    items = []
    for r in rows:
        if cur and not scope.row_in_currency(r, cur):
            continue
        if not scope.visible(r):
            continue
        d = _decorate(r, scope, cur, rules, route_scope, unmerged)
        inc, out = float(d.get("income") or 0), float(d.get("outcome") or 0)
        kind = "transfer" if inc > 0 and out > 0 and not d.get("unmerged") else ("in" if inc > 0 else "out")
        if direction and kind != direction:
            continue
        links = amap.get(f"zen:{r['id']}") or []
        own = (kind == "transfer" or bool(d.get("abroad"))
               or alloc_map.is_self(d.get("payee"), self_pats)
               or any(l.get("kind") == "self_transfer" for l in links))
        st = smap.get(str(r["id"]))
        own = own or bool(st and st["status"] in ("confirmed", "auto"))
        items.append({
            "id": r["id"], "date": d.get("date"), "direction": kind,
            "outcome": out or None, "outcome_account": d.get("outcome_account") if out else None,
            "outcome_currency": d.get("outcome_currency") if out else None,
            "income": inc or None, "income_account": d.get("income_account") if inc else None,
            "income_currency": d.get("income_currency") if inc else None,
            "payee": d.get("payee"), "comment": d.get("comment"),
            "category": d.get("display_category"), "tags": d.get("tags") or [],
            "own_transfer": own, "masked": bool(d.get("masked")),
            # confirmed — Юра подтвердил; auto — пара сверена; ambiguous — кандидаты есть, НЕ склеено
            "self_transfer": st,
            "repair": r["repair"] if "repair" in r.keys() else None,
            "firma": [{k: v for k, v in l.items() if v is not None} for l in links],
        })
    page = items[offset:offset + limit]
    return {
        "available": True, "date_from": d1.isoformat(), "date_to": d2.isoformat(),
        "currency": cur or "ALL", "total": len(items), "offset": offset,
        "next_offset": offset + limit if offset + limit < len(items) else None,
        "last_sync_at": meta.get("last_success_at"), "latest_operation_date": latest,
        "firma_links_degraded": degraded or None,
        "items": page,
    }


@router.get("/report")
def get_report(month: Optional[str] = None, currency: Optional[str] = None,
               user=Depends(get_current_user)):
    """Расходы по категориям за месяц — в ОДНОЙ валюте (по умолчанию рубли).

    Категории считаются по ноге расхода: «Еда» из лари и «Еда» из рублей — разные
    деньги, и складывать их в одну строку нельзя."""
    scope = scope_for(user)
    currency = (currency or "RUB").upper()
    conn = get_zenmoney()
    try:
        from datetime import datetime
        month = month or datetime.now().strftime("%Y-%m")
        y, m = int(month[:4]), int(month[5:7])
        m2, y2 = (m + 1, y) if m < 12 else (1, y + 1)
        date_from, date_to = f"{month}-01", f"{y2}-{m2:02d}-01"

        route_scope = scope_for(None, owner=True)   # маршрут не зависит от доступа
        frag, fparams = scope.tx_sql()
        rows = conn.execute(
            "SELECT * FROM zm_transactions WHERE date >= ? AND date < ? AND deleted=0" + frag,
            [date_from, date_to] + list(fparams)).fetchall()

        by_cat: dict[str, dict] = {}
        expenses = incomes = transfers = 0.0
        marks = third_party.load_marks()
        unmerged = zm_merge.load_marks()
        foreign = 0.0
        for r in rows:
            out_cur, in_cur = scope.row_currency(r, "outcome"), scope.row_currency(r, "income")
            # «Чужие деньги» — не доход и не трата Юры (ТЗ 23.09.2026)
            inc, out = third_party.own_legs(r, marks)
            if (inc, out) != (r["income"] or 0, r["outcome"] or 0):
                foreign += 1
            if not inc and not out:
                continue
            # Вывод себе за границу (Avosend, Корона, Узбекистан…) — перевод,
            # а не расход, даже если записан одной ногой (решение Юры 23.09.2026)
            abroad_route = abroad_routes.route_of(r, route_scope, unmerged)
            # Склейка ZenMoney (кэшбэк на Black + покупка в Турции) — не перевод:
            # обе ноги считаются сами по себе, каждая в своей валюте (`zm_merge`).
            split = zm_merge.is_split(r, route_scope, unmerged)
            # 🔒 Форма строки (перевод / расход) — по СЫРЫМ ногам: помеченная
            # чужой нога обнуляется в own_legs, и перевод иначе молча становился
            # бы расходом на всю встречную сумму.
            if (_is_transfer(r) and not split) or abroad_route:
                if out_cur == currency:
                    transfers += out
                continue
            if out > 0 and out_cur == currency:
                expenses += out
                tags = json.loads(r["tags"] or "[]")
                raw = tags[0] if tags else ""
                name = _CATEGORY_RU.get(raw, raw) if raw else "Без категории"
                slot = by_cat.setdefault(name, {"category": name, "total": 0.0, "count": 0})
                slot["total"] += out
                slot["count"] += 1
            # Не `elif`: у расклеенной строки обе ноги живые. У обычной строки
            # (не перевод) вторая нога нулевая — разницы нет.
            if inc > 0 and in_cur == currency:
                incomes += inc

        categories = sorted(({**c, "total": round(c["total"], 2)} for c in by_cat.values()),
                            key=lambda c: -c["total"])
        return {
            "month": month,
            "currency": currency,
            "sign": CURRENCY_SIGNS.get(currency, ""),
            "expenses": round(expenses, 2),
            "incomes": round(incomes, 2),
            "transfers": round(transfers, 2),
            "third_party_count": int(foreign),
            "categories": categories,
        }
    finally:
        conn.close()


@router.get("/cashflow")
def get_cashflow(months: int = Query(6, le=24), currency: Optional[str] = None,
                 user=Depends(get_current_user)):
    """ДДС по месяцам — для графика, в одной валюте (по умолчанию рубли)."""
    scope = scope_for(user)
    currency = (currency or "RUB").upper()
    conn = get_zenmoney()
    try:
        frag, fparams = scope.tx_sql()
        rows = conn.execute(
            "SELECT id, date, income, outcome, income_account, outcome_account, payee, comment"
            " FROM zm_transactions WHERE deleted=0" + frag, list(fparams)).fetchall()
        route_scope = scope_for(None, owner=True)
        agg: dict[str, dict] = {}
        marks = third_party.load_marks()
        unmerged = zm_merge.load_marks()
        for r in rows:
            inc, out = third_party.own_legs(r, marks)   # чужие деньги — не доход/расход
            if not inc and not out:
                continue
            split = zm_merge.is_split(r, route_scope, unmerged)   # склейка ZenMoney — две операции
            if (_is_transfer(r) and not split) or abroad_routes.route_of(r, route_scope, unmerged):
                continue                      # переводы, в т.ч. вывод за границу — не расход
            month = (r["date"] or "")[:7]
            if not month:
                continue
            if out > 0 and scope.row_currency(r, "outcome") == currency:
                agg.setdefault(month, {"month": month, "expenses": 0.0, "incomes": 0.0})["expenses"] += out
            if inc > 0 and scope.row_currency(r, "income") == currency:
                agg.setdefault(month, {"month": month, "expenses": 0.0, "incomes": 0.0})["incomes"] += inc
        out_rows = [{**v, "expenses": round(v["expenses"], 2), "incomes": round(v["incomes"], 2)}
                    for v in agg.values()]
        out_rows.sort(key=lambda v: v["month"])
        return out_rows[-months:]
    finally:
        conn.close()


_OWNER_TOKENS = {"некрасов", "некрасова", "юрий"}
_NAME_ALIASES: dict[str, list[str]] = {
    "саша": ["александр"], "александр": ["саша"],
    "миша": ["михаил"],    "михаил":    ["миша"],
    "юра":  ["юрий"],      "юрий":      ["юра"],
    "настя": ["анастасия"],"анастасия": ["настя"],
    "серёжа": ["сергей"],  "сергей":    ["серёжа"],
}
_EXPLICIT_INITIALS: dict[tuple[str, str], str] = {
    ("александр", "ш"): "Александр ЛДСП",
    ("александр", "м"): "Александр Нержавейщик (Мельник)",
    ("александр", "с"): "Самсонов Саша",
}

_CONTRACTOR_SKIP_TOKENS = {"ооо", "ип", "ао", "нкп", "зао", "пао"}

def contractor_tokens(name: str) -> list[str]:
    """Токены имени подрядчика для матчинга похожести (кириллица ≥3, без юр-форм)."""
    return [t.lower() for t in re.findall(r"[А-Яа-яЁё]{3,}", name or "")
            if t.lower() not in _CONTRACTOR_SKIP_TOKENS]


def _match_payee_zm(payee: str, contractors: list) -> str | None:
    """Матчинг по целым словам (не подстрокам), с алиасами и явными инициалами."""
    if not payee:
        return None
    pl = payee.lower()
    words = set(re.findall(r"[а-яёa-z]{2,}", pl))
    # пропустить транзакции владельца
    if words & _OWNER_TOKENS:
        return None
    initials = re.findall(r"[а-яё](?=\.)", pl)
    # явное разрешение однофамильцев
    for (name_tok, init), cname in _EXPLICIT_INITIALS.items():
        if name_tok in words and init in initials:
            return cname
    # расширить алиасами
    expanded = set(words)
    for w in words:
        expanded.update(_NAME_ALIASES.get(w, []))
    scores: list[tuple[int, str]] = []
    for c in contractors:
        score = 0
        matched_inits: set[str] = set()
        for tok in c["tokens"]:
            variants = {tok} | set(_NAME_ALIASES.get(tok, []))
            # полное совпадение слова (не подстрока)
            if variants & expanded:
                score += 2
            else:
                for init in initials:
                    if tok.startswith(init) and init not in matched_inits:
                        score += 1
                        matched_inits.add(init)
                        break
        if score >= 2:
            scores.append((score, c["name"]))
    if not scores:
        return None
    scores.sort(key=lambda x: -x[0])
    if len(scores) >= 2 and scores[0][0] == scores[1][0]:
        return None
    return scores[0][1]


def _load_payee_rules() -> list[dict]:
    """Загрузить все правила сопоставления из production.db."""
    try:
        conn = get_production()
        try:
            rows = conn.execute("SELECT * FROM payee_rules").fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()
    except Exception:
        return []


def _resolve_payee(payee: str, rules: list[dict], contractors: list[dict]) -> dict:
    """
    Разрешить payee: сначала по явным правилам, потом алгоритмически.
    Возвращает dict с полями: display_name, matched_contractor, rule_id, matched_via.
    """
    if not payee:
        return {"display_name": None, "matched_contractor": None, "rule_id": None, "matched_via": None}

    pl = payee.lower()

    # Слой 1: явные правила (exact → prefix → contains)
    for mtype in ("exact", "prefix", "contains"):
        for rule in rules:
            if rule["match_type"] != mtype:
                continue
            pat = rule["pattern"]
            if mtype == "exact" and pl == pat:
                pass
            elif mtype == "prefix" and pl.startswith(pat):
                pass
            elif mtype == "contains" and pat in pl:
                pass
            else:
                continue
            # Правило найдено
            if rule["entity_type"] == "skip":
                return {"display_name": None, "matched_contractor": None, "rule_id": rule["id"], "matched_via": "rule", "skip": True}
            name = rule["display_name"] or rule["entity_name"] or payee
            return {
                "display_name": name,
                "matched_contractor": name,
                "rule_id": rule["id"],
                "matched_via": "rule",
                "entity_type": rule["entity_type"],
                "entity_id": rule["entity_id"],
                "entity_name": rule["entity_name"],
                "category": rule.get("category") or None,
            }

    # Слой 2: алгоритм
    algo = _match_payee_zm(payee, contractors)
    if algo:
        return {"display_name": algo, "matched_contractor": algo, "rule_id": None, "matched_via": "algorithm"}

    return {"display_name": None, "matched_contractor": None, "rule_id": None, "matched_via": None}


@router.get("/business")
def get_business_transactions(months: int = Query(3, le=12), user=Depends(get_current_user)):
    """Транзакции с личных карт, связанные с бизнесом (подрядчики + ИП).

    Только рублёвый публичный контур: траты в Грузии бизнесу не принадлежат
    и в разноску попадать не должны."""
    SKIP = {"ооо", "ип", "ао", "нкп", "зао", "пао"}

    rules = _load_payee_rules()

    contractors: list[dict] = []

    def _add(name: str):
        toks = [t.lower() for t in re.findall(r"[А-Яа-яЁё]{3,}", name)
                if t.lower() not in SKIP]
        if toks:
            contractors.append({"name": name, "tokens": toks})

    try:
        prod = get_production()
        try:
            for row in prod.execute("SELECT name FROM creditors").fetchall():
                _add(row["name"])
        finally:
            prod.close()
    except Exception:
        pass

    try:
        aconn = get_analytics()
        try:
            for row in aconn.execute(
                "SELECT name FROM contractors WHERE status != 'blocked'"
            ).fetchall():
                _add(row["name"])
        finally:
            aconn.close()
    except Exception:
        pass

    scope = scope_for(user)
    conn = get_zenmoney()
    try:
        date_from = (datetime.now() - timedelta(days=30 * months)).strftime("%Y-%m-%d")
        frag, fparams = scope.tx_sql(both_legs=True)
        rows = conn.execute(
            "SELECT * FROM zm_transactions WHERE deleted=0 AND date >= ?" + frag + " ORDER BY date DESC",
            [date_from] + list(fparams),
        ).fetchall()

        result = []
        for r in rows:
            if not scope.row_in_currency(r, "RUB"):
                continue
            d = dict(r)
            if d.get("income", 0) > 0 and d.get("outcome", 0) > 0:
                continue  # skip transfers
            payee = (d.get("payee") or "").strip()
            resolved = _resolve_payee(payee, rules, contractors)

            if resolved.get("skip"):
                continue

            is_biz_income = any(
                kw in ((payee + " " + (d.get("comment") or "")).lower())
                for kw in ["некрасов", "pbpb", "пбпб"]
            )
            if resolved["matched_contractor"] or is_biz_income:
                d["tags"] = json.loads(d.get("tags") or "[]")
                d["matched_contractor"] = resolved["matched_contractor"]
                d["matched_via"] = resolved["matched_via"]
                d["rule_id"] = resolved["rule_id"]
                d["entity_type"] = resolved.get("entity_type")
                d["entity_id"] = resolved.get("entity_id")
                d["is_business_income"] = is_biz_income
                zen_cat = d["tags"][0] if d["tags"] else ""
                d["display_category"] = resolved.get("category") or _CATEGORY_RU.get(zen_cat) or (zen_cat or None)
                result.append(d)

        return result
    finally:
        conn.close()


@router.get("/suggest")
def suggest_for_creditor(name: str = "", amount: float = 0, limit: int = Query(10, le=50),
                         user=Depends(get_current_user)):
    """Suggest ZenMoney expense transactions for linking to a creditor."""
    def _name_score(a: str, b: str) -> float:
        if not a or not b:
            return 0.0
        a_words = set(a.lower().split())
        b_words = set(b.lower().split())
        union = a_words | b_words
        return len(a_words & b_words) / len(union) if union else 0.0

    def _amount_score(a: float, b: float) -> float:
        denom = max(a, b)
        return max(0.0, 1.0 - abs(a - b) / denom) if denom else 0.0

    scope = scope_for(user)
    conn = get_zenmoney()
    try:
        frag, fparams = scope.tx_sql(both_legs=True)
        rows = conn.execute(
            "SELECT * FROM zm_transactions WHERE deleted=0 AND outcome > 0 AND income = 0" + frag
            + " ORDER BY date DESC LIMIT 500", list(fparams)
        ).fetchall()
        scored = []
        for r in rows:
            if not scope.row_in_currency(r, "RUB"):
                continue
            tx = dict(r)
            label = (tx.get("payee") or "") + " " + (tx.get("comment") or "")
            ns = _name_score(name, label)
            as_ = _amount_score(amount, tx.get("outcome") or 0)
            score = 0.6 * ns + 0.4 * as_
            tx["score"] = round(score, 3)
            tx["amount"] = tx.get("outcome") or 0
            tx["direction"] = "out"
            try:
                tx["tags"] = json.loads(tx.get("tags") or "[]")
            except Exception:
                tx["tags"] = []
            scored.append(tx)
        scored.sort(key=lambda x: x["score"], reverse=True)
        return scored[:limit]
    finally:
        conn.close()


# ── Ошибочные склейки ZenMoney (`zm_repair`, 11.12.2026) ────────────────────
class MergeKeepBody(BaseModel):
    note: Optional[str] = None


def _current_repairs() -> list[dict]:
    """Ремонты склеек; предохранители не прочитаны — 503, а не «ремонтов нет»."""
    import zm_repair
    conn = get_zenmoney(repair=False)
    try:
        return zm_repair.current(conn)
    except Exception as e:
        logger.warning("merge-repairs: список исправлений не посчитан (%s)", e)
        raise HTTPException(status_code=503, detail="Список исправлений склеек сейчас не посчитать: "
                                                    "источник недоступен, повтори позже")
    finally:
        conn.close()


@router.get("/merge-repairs")
def merge_repairs(fixes: bool = False, user=Depends(require_owner)):
    """Что исправлено на чтении: ZenMoney склеил в перевод не ту операцию
    (`wrong_pair`) или две чужие операции (`false_transfer`).

    `status`: `applied` — данные Фирмы читаются исправленными; `skipped` —
    `reason` `keep` (выключено вручную) или `referenced` (на строку, которую
    ремонт спрятал бы, уже стоит запись Фирмы — решать человеку).

    `fixes=1` — плюс построчные правки `[{id, repair, deleted?, income?, …}]`, готовые
    к наложению на `zm_transactions`: так их применяют скрипты фин-агента, читающие
    zenmoney.db напрямую (`weekly_report.py`, `zm_reconcile.py`). Своё правило там не
    заводится — только наложение."""
    import zm_repair
    reps = _current_repairs()
    items = []
    for r in sorted(reps, key=lambda r: r["date"], reverse=True):
        d = {k: v for k, v in r.items() if k != "fixes"}
        d["label"] = zm_repair.LABELS[r["kind"]]
        items.append(d)
    out = {
        "items": items,
        "applied": sum(1 for r in items if r["status"] == "applied"),
        "skipped": sum(1 for r in items if r["status"] == "skipped"),
    }
    if fixes:
        out["fixes"] = [{"id": tx_id, **f} for tx_id, f in zm_repair.applied_fixes(reps).items()]
    return out


@router.put("/merge-repairs/{tx_id}/keep")
def merge_repair_keep(tx_id: str, body: MergeKeepBody, user=Depends(require_owner)):
    """Не исправлять эту склейку — читать строку так, как её отдал ZenMoney.

    `tx_id` — `transfer_id` из списка исправлений; любой другой id ничего не
    выключил бы, поэтому 404, а не «keep: true»."""
    import zm_repair
    if tx_id not in {r["transfer_id"] for r in _current_repairs()}:
        raise HTTPException(status_code=404, detail="Исправления с таким transfer_id нет — "
                                                    "возьми его из списка merge-repairs")
    conn = get_production()
    try:
        conn.execute("INSERT OR REPLACE INTO zm_merge_keep (tx_id, note, created_by) VALUES (?, ?, ?)",
                     (tx_id, body.note,
                      (user or {}).get("email") if isinstance(user, dict) else getattr(user, "email", None)))
        audit(conn, "zm_merge_keep", tx_id, "create", "Автоисправление склейки ZenMoney выключено")
        conn.commit()
    finally:
        conn.close()
    zm_repair.invalidate()
    return {"tx_id": tx_id, "keep": True}


@router.delete("/merge-repairs/{tx_id}/keep")
def merge_repair_unkeep(tx_id: str, user=Depends(require_owner)):
    """Вернуть автоисправление склейки."""
    import zm_repair
    conn = get_production()
    try:
        row = conn.execute("SELECT * FROM zm_merge_keep WHERE tx_id = ?", (tx_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Исправление этой склейки не выключено")
        conn.execute("DELETE FROM zm_merge_keep WHERE tx_id = ?", (tx_id,))
        audit(conn, "zm_merge_keep", tx_id, "delete", "Автоисправление склейки ZenMoney включено",
              before_row=row)
        conn.commit()
    finally:
        conn.close()
    zm_repair.invalidate()
    return {"tx_id": tx_id, "keep": False}


# ─── Переводы себе одиночными строками (self_transfers, 12.12.2026) ─────────────────────
class SelfTransferExpected(BaseModel):
    date: str
    amount: float


class SelfTransferConfirm(BaseModel):
    tx_id: str
    note: str
    expected: SelfTransferExpected
    pair_tx_id: Optional[str] = None


def _user_email(user):
    return (user or {}).get("email") if isinstance(user, dict) else getattr(user, "email", None)


@router.get("/self-transfers")
def self_transfers_list(date_from: str, date_to: str, user=Depends(get_current_user)):
    """Распознанное за период: подтверждённые Юрой (`confirmed`), автопары (`auto`, с
    `pair_id` и `basis`) и неоднозначные (`ambiguous` — НЕ склеены, в разноске остаются)."""
    import self_transfers
    from datetime import date as _d
    try:
        d1, d2 = _d.fromisoformat(date_from), _d.fromisoformat(date_to)
    except ValueError:
        raise HTTPException(400, "date_from/date_to — YYYY-MM-DD")
    if (d2 - d1).days > 366 or d1 > d2:
        raise HTTPException(400, "период — от date_from до date_to, не длиннее года")
    scope = scope_for(user)
    smap = self_transfers.status_map(scope, d1.isoformat(), d2.isoformat())
    z = get_zenmoney()
    try:
        ids = list(smap)
        rows = {}
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            for r in z.execute(f"SELECT * FROM zm_transactions WHERE id IN ({','.join('?' * len(chunk))})", chunk):
                rows[str(r["id"])] = r
    finally:
        z.close()
    items = []
    for tid, st in smap.items():
        r = rows.get(tid)
        if r is None or not (d1.isoformat() <= r["date"] <= d2.isoformat()) or not scope.visible(r):
            continue
        leg = self_transfers.home_leg(r, scope) or {}
        items.append({"id": tid, "date": r["date"], "side": leg.get("side"), "account": leg.get("account"),
                      "amount": leg.get("amount"), "currency": leg.get("currency"), "payee": r["payee"],
                      "comment": r["comment"], **st})
    items.sort(key=lambda x: (x["date"], x["id"]), reverse=True)
    counts = {s: sum(1 for x in items if x["status"] == s) for s in ("confirmed", "auto", "ambiguous")}
    return {"date_from": d1.isoformat(), "date_to": d2.isoformat(), "counts": counts, "items": items}


@router.post("/self-transfers", status_code=201)
def self_transfer_confirm(body: SelfTransferConfirm, user=Depends(get_current_user)):
    """Подтвердить одиночную строку как перевод между своими — без выдуманной пары.

    Отказы: 404 строки нет; 400 `not_single_home_leg` (перевод из двух ног, заграничный
    или неизвестный счёт); 409 `tx_changed` (дата/сумма не совпали с expected),
    `payee_is_third_party`, `tx_has_firma_record`, `already_confirmed`, `bad_pair`."""
    import self_transfers
    from alloc_map import is_self, self_patterns
    note = (body.note or "").strip()
    if len(note) < 3:
        raise HTTPException(400, "note обязателен: кто и когда подтвердил перевод")
    scope = scope_for(user)
    z = get_zenmoney()
    try:
        row = z.execute("SELECT * FROM zm_transactions WHERE id = ? AND deleted = 0", (body.tx_id,)).fetchone()
        pair = (z.execute("SELECT * FROM zm_transactions WHERE id = ? AND deleted = 0", (body.pair_tx_id,)).fetchone()
                if body.pair_tx_id else None)
    finally:
        z.close()
    if row is None or not scope.visible(row):
        raise HTTPException(404, "операция ZenMoney не найдена")
    leg = self_transfers.home_leg(row, scope)
    if not leg:
        raise HTTPException(400, {"error": "not_single_home_leg", "message":
                                  "подтверждается одиночная строка на домашнем счёте реестра; перевод из двух ног "
                                  "уже читается переводом, заграничный счёт — разделом страны"})
    if row["date"] != body.expected.date or abs(leg["amount"] - body.expected.amount) > 0.005:
        raise HTTPException(409, {"error": "tx_changed", "message": "дата или сумма строки не совпали с expected",
                                  "current": {"date": row["date"], "amount": leg["amount"]}})
    conn = get_production()
    try:
        # «Строка — не больше чем в одной записи» (ни tx_id, ни pair_tx_id) держится на
        # SELECT перед INSERT, а UNIQUE поперёк двух колонок SQLite не выразит. Поэтому
        # проверки и запись — под одной блокировкой записи: иначе два одновременных
        # подтверждения (X с парой P и сам P) оба проходят проверку и оба пишутся.
        conn.execute("BEGIN IMMEDIATE")
        pats = self_patterns(conn)
        payee = (row["payee"] or "").strip()
        if payee and not is_self(payee, pats):
            raise HTTPException(409, {"error": "payee_is_third_party", "message":
                                      f"получатель «{payee}» — не вы; если это ваш счёт, заведите правило «себе» "
                                      "(payee_rules entity_type='self')"})
        if body.tx_id in self_transfers.referenced_ids(conn):
            raise HTTPException(409, {"error": "tx_has_firma_record", "message":
                                      "по строке уже есть запись Фирмы (расход/платёж/проводка) — сначала откатите её"})
        # пара подтверждается симметрично (self_transfers.load_confirmed): строка, уже
        # названная чьей-то парой, тоже «уже подтверждена»
        if conn.execute("SELECT 1 FROM zm_self_transfer WHERE tx_id = ? OR pair_tx_id = ?",
                        (body.tx_id, body.tx_id)).fetchone():
            raise HTTPException(409, {"error": "already_confirmed", "message": "строка уже подтверждена"})
        if body.pair_tx_id:
            pl = (self_transfers.home_leg(pair, scope)
                  if pair is not None and scope.visible(pair) and body.pair_tx_id != body.tx_id else None)
            if (not pl or pl["side"] == leg["side"] or pl["account"] == leg["account"]
                    or pl["currency"] != leg["currency"] or abs(pl["amount"] - leg["amount"]) > 0.005):
                raise HTTPException(409, {"error": "bad_pair", "message":
                                          "пара — встречная одиночная строка на ДРУГОМ своём счёте той же валюты и суммы"})
            pair_payee = (pair["payee"] or "").strip()
            if pair_payee and not is_self(pair_payee, pats):
                raise HTTPException(409, {"error": "payee_is_third_party", "message":
                                          f"у строки-пары получатель «{pair_payee}» — не вы; встречный приход/расход "
                                          "постороннего переводом себе не подтверждается"})
            if body.pair_tx_id in self_transfers.referenced_ids(conn):
                raise HTTPException(409, {"error": "tx_has_firma_record", "message":
                                          "по строке-паре уже есть запись Фирмы — сначала откатите её"})
            if conn.execute("SELECT 1 FROM zm_self_transfer WHERE tx_id = ? OR pair_tx_id = ?",
                            (body.pair_tx_id, body.pair_tx_id)).fetchone():
                raise HTTPException(409, {"error": "already_confirmed", "message": "строка-пара уже подтверждена"})
        conn.execute("INSERT INTO zm_self_transfer (tx_id, pair_tx_id, note, created_by) VALUES (?, ?, ?, ?)",
                     (body.tx_id, body.pair_tx_id, note, _user_email(user)))
        audit(conn, "zm_self_transfer", body.tx_id, "create",
              f"Перевод себе подтверждён: {row['date']} {'приход' if leg['side'] == 'income' else 'списание'} "
              f"{leg['amount']:.2f} {leg['currency']} «{leg['account']}»"
              + (f", пара {body.pair_tx_id}" if body.pair_tx_id else ", пары нет") + f" — {note}")
        conn.commit()
    finally:
        if conn.in_transaction:
            conn.rollback()   # 409 после BEGIN IMMEDIATE не держит блокировку записи
        conn.close()
    return {"tx_id": body.tx_id, "status": "confirmed", "pair_id": body.pair_tx_id, "note": note,
            "date": row["date"], "side": leg["side"], "account": leg["account"],
            "amount": leg["amount"], "currency": leg["currency"]}


@router.delete("/self-transfers/{tx_id}")
def self_transfer_unconfirm(tx_id: str, user=Depends(get_current_user)):
    """Снять подтверждение — строка вернётся в бизнес-разноску (если не автопара).

    Видимость — как у подтверждения: строку, скрытую линзой (приватные счета),
    узкий доступ не снимает и по коду ответа о ней не узнаёт (тот же 404).
    tx_id может быть и названной парой — снимается вся запись, обе ноги."""
    scope = scope_for(user)
    conn = get_production()
    try:
        rows = conn.execute("SELECT * FROM zm_self_transfer WHERE tx_id = ? OR pair_tx_id = ? "
                            "ORDER BY (tx_id = ?) DESC", (tx_id, tx_id, tx_id)).fetchall()
        # Видимость — ДО любого ответа о найденных записях: 409 ниже называет их tx_id.
        if rows and not scope.is_owner:
            ids = sorted({i for r in rows for i in (r["tx_id"], r["pair_tx_id"]) if i})
            z = get_zenmoney()
            try:
                txs = z.execute(f"SELECT * FROM zm_transactions WHERE id IN ({','.join('?' * len(ids))})",
                                ids).fetchall()
            finally:
                z.close()
            # каждая нога каждой записи должна существовать и быть видна (fail-closed)
            if len(txs) != len(ids) or not all(scope.visible(t) for t in txs):
                rows = []
        if not rows:
            raise HTTPException(404, "подтверждения нет")
        # Строка в нескольких записях (наследие до BEGIN IMMEDIATE в подтверждении) —
        # отказ, а не снятие одной записи: load_confirmed отмечает строку подтверждённой
        # и по своей записи, и по чужой, где она названа парой. Сними одну — вторая тут же
        # вернёт подтверждение при ответе 200 «снято».
        # Исключение — взаимная пара (X с парой P и P с парой X): это одно подтверждение,
        # записанное дважды, снимаются обе записи. Отказать нельзя — он сработал бы и по X,
        # и по P, и снять подтверждение было бы нечем.
        mutual = len(rows) == 2 and rows[0]["tx_id"] == tx_id and rows[0]["pair_tx_id"] == rows[1]["tx_id"]
        if len(rows) > 1 and not mutual:
            raise HTTPException(409, {"error": "ambiguous_confirmation", "message":
                                      "строка входит в несколько подтверждений — снимите лишние по их tx_id, "
                                      "затем эту", "tx_ids": [r["tx_id"] for r in rows]})
        for row in rows:
            conn.execute("DELETE FROM zm_self_transfer WHERE tx_id = ?", (row["tx_id"],))
            audit(conn, "zm_self_transfer", row["tx_id"], "delete", "Подтверждение «перевод себе» снято"
                  + (f" (вместе с парой {row['pair_tx_id']})" if row["pair_tx_id"] else ""), before_row=row)
        conn.commit()
    finally:
        conn.close()
    return {"tx_id": tx_id, "status": None}

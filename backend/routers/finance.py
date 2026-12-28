from fastapi import APIRouter, Depends, HTTPException, Query
from auth import get_current_user
from pydantic import BaseModel
from typing import Literal, Optional, List
from audit import audit
from db import get_finance, get_production, get_analytics, get_zenmoney
from datetime import datetime, timezone
import sqlite3
import uuid

router = APIRouter()

ACCOUNT_NAMES = {
    "40802810400004306154": "Т-Банк",
    "40802810113000047460": "Сбербанк",
}


@router.get("/balance")
def get_balance():
    """Текущий остаток = реальные балансы от банка (account_balances), а не разница по транзакциям."""
    conn = get_finance()
    try:
        accounts = []
        for acc, name in ACCOUNT_NAMES.items():
            row = conn.execute(
                "SELECT balance, updated_at FROM account_balances WHERE account=? ORDER BY updated_at DESC LIMIT 1",
                (acc,),
            ).fetchone()
            bal = round(row["balance"], 2) if row else 0.0
            accounts.append({"account": acc, "name": name, "balance": bal,
                             "balance_updated_at": row["updated_at"] if row else None,
                             "balance_available": row is not None})
        total = round(sum(a["balance"] for a in accounts), 2)
        return {"accounts": accounts, "total": total}
    except Exception as e:
        # 503, а не 200-с-нулями: «на счетах 0 ₽» и «база недоступна» — разные вещи,
        # фронт обязан их различать (экран покажет ошибку, а не враньё).
        raise HTTPException(status_code=503, detail=f"База недоступна: {e}")
    finally:
        conn.close()


@router.get("/source-freshness")
def get_source_freshness():
    """Время успешной загрузки и период выписки, отдельно от времени запроса."""
    sources = {}
    fin = get_finance()
    try:
        for key, source in (("tbank", "tbank_api"), ("sber", "sber_1c")):
            row = fin.execute(
                """SELECT imported_at, date_from, date_to FROM import_log
                   WHERE source=? ORDER BY imported_at DESC, id DESC LIMIT 1""", (source,),
            ).fetchone()
            sources[key] = {"last_success_at": row["imported_at"] if row else None,
                            "statement_from": row["date_from"] if row else None,
                            "statement_to": row["date_to"] if row else None}
    finally:
        fin.close()
    zen = get_zenmoney()
    try:
        meta = dict(zen.execute("SELECT key,value FROM zm_meta WHERE key IN ('server_ts','last_success_at')"))
    finally:
        zen.close()
    ts = meta.get("server_ts")
    checkpoint = datetime.fromtimestamp(int(ts), timezone.utc).isoformat() if ts and ts.isdigit() and int(ts) > 0 else None
    sources["zenmoney"] = {"last_success_at": meta.get("last_success_at"), "server_checkpoint_at": checkpoint}
    return sources


@router.get("/free-cash")
def get_free_cash():
    """Свободные деньги = остаток по счетам − активные резервы заказов − балансы фондов.

    Ключевая цифра ТЗ-1: сколько денег реально мои, а сколько уже отложено (под
    материалы заказов, налоги, зарплату). Уходит в минус — кассовый разрыв виден сразу."""
    # Остаток — из finance.db
    fin = get_finance()
    try:
        balance = 0.0
        for acc in ACCOUNT_NAMES:
            row = fin.execute(
                "SELECT balance FROM account_balances WHERE account=? ORDER BY updated_at DESC LIMIT 1",
                (acc,),
            ).fetchone()
            balance += row["balance"] if row else 0.0
        balance = round(balance, 2)
    finally:
        fin.close()

    # Резервы и фонды — из production.db
    prod = get_production()
    try:
        reserves = [
            {"order_id": r["id"], "number": r["number"], "title": r["title"],
             "amount": round(r["reserved_amount"], 2)}
            for r in prod.execute(
                """SELECT id, number, title, reserved_amount FROM orders
                   WHERE reserved_amount > 0 AND reserve_released_at IS NULL AND status != 'cancelled'
                   ORDER BY reserved_amount DESC"""
            ).fetchall()
        ]
        reserved_total = round(sum(x["amount"] for x in reserves), 2)

        # Касса (kind='cash') — физические наличные ВНЕ банка: в резервы поверх
        # банковского остатка не входит, иначе свободные деньги занизятся дважды.
        funds = [
            {"name": f["name"], "balance": round(f["balance"] or 0, 2)}
            for f in prod.execute(
                """SELECT fu.name,
                          COALESCE(SUM(CASE WHEN ft.direction='in' THEN ft.amount ELSE -ft.amount END), 0) AS balance
                   FROM funds fu LEFT JOIN fund_transactions ft ON ft.fund_id = fu.id
                   WHERE COALESCE(fu.kind, 'reserve') != 'cash'
                   GROUP BY fu.id ORDER BY fu.created_at"""
            ).fetchall()
        ]
        funds_total = round(sum(x["balance"] for x in funds), 2)
    finally:
        prod.close()

    free = round(balance - reserved_total - funds_total, 2)
    return {
        "balance": balance,
        "reserved_total": reserved_total,
        "funds_total": funds_total,
        "free": free,
        "negative": free < 0,
        "reserves": reserves,
        "funds": funds,
    }


def _valid_date(date: str) -> bool:
    try:
        from datetime import datetime
        datetime.strptime(date, "%Y-%m-%d")
        return True
    except (ValueError, TypeError):
        return False


@router.get("/balance-at-date")
def get_balance_at_date(date: str):
    """Остаток на дату D (включительно) = реальный остаток − движения ПОСЛЕ D."""
    if not _valid_date(date):
        raise HTTPException(status_code=400, detail="date должна быть в формате YYYY-MM-DD")
    conn = get_finance()
    try:
        accounts = []
        for acc, name in ACCOUNT_NAMES.items():
            row = conn.execute(
                "SELECT balance FROM account_balances WHERE account=? ORDER BY updated_at DESC LIMIT 1",
                (acc,),
            ).fetchone()
            current = row["balance"] if row else 0.0
            after = conn.execute(
                """
                SELECT COALESCE(SUM(CASE WHEN direction='in' THEN amount ELSE -amount END), 0) AS s
                FROM transactions WHERE account=? AND date > ?
                """,
                (acc, date),
            ).fetchone()["s"]
            accounts.append({"account": acc, "name": name, "balance": round(current - after, 2)})
        total = round(sum(a["balance"] for a in accounts), 2)
        return {"accounts": accounts, "total": total, "date": date}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"База недоступна: {e}")
    finally:
        conn.close()


TRANSFER_REASON = "Перевод между своими"

# ── Авто-детектор переводов между своими (решение Юры 24.07.2026) ────────────
# Банк: вывод с ИП на личные карты идёт двумя маршрутами — «Перевод собственных
# …средств» и через зарплатный реестр Сбера «Перевод средств ИП на личный счет
# по реестру №…». Матчим по назначению («еревод» без первой буквы — чтобы не
# зависеть от регистра П/п). НЕ матчить по контрагенту «Некрасов» вообще: там
# же прилетают его платежи как клиента.
OWN_TRANSFER_SQL = "(purpose LIKE '%еревод собственных%' OR purpose LIKE '%ИП на личный счет%')"

# ZenMoney: переводы себе на карты ВНЕ ZenMoney (Райффайзен и т.п.) выглядят
# расходом с получателем-Юрой без парной ноги. Матчить payee ТОЧНО — рядом
# есть чужой «Юрий Николаевич Г.».

# Под-категории личных трат (градация «Личное» в Разноске). «Прочее» — фолбэк
# для неразмеченного. Держать в синхроне с PERSONAL_SUBCATS во фронте (ExpensesInbox.tsx).
PERSONAL_SUBCATS = ["Подписки", "Еда", "Друзья", "Развлечения", "Прочее"]


def is_own_transfer_tx(counterparty, purpose) -> bool:
    p = purpose or ""
    return "еревод собственных" in p or "ИП на личный счет" in p


# ── Регулярные траты: раздельная статистика по категориям (Юра 24.07.2026:
# «не сливать в одну категорию — важно видеть объёмы и оправданность»). ─────────
# Комиссии банков по ИП-счетам: платы/комиссии самих банков. Реальный расход
# бизнеса — из оборотов НЕ исключается, только из Разноски (не по заказам).
# «нформирован» — плата за СМС-информирование: до сентября 2024 Сбер писал её
# как «Информирование об операциях…», без слова «комиссия», и такие строки
# висели в Разноске как расходы и не попадали в статистику услуг банка.
BANK_FEE_SQL = ("((purpose LIKE '%омисси%' OR purpose LIKE '%лата за%'"
                " OR purpose LIKE '%нформирован%')"
                " AND (counterparty LIKE '%ТБанк%' OR counterparty LIKE '%Сбербанк%'"
                " OR counterparty LIKE '%СБЕРБАНК%'))")


def is_bank_fee_tx(counterparty, purpose) -> bool:
    c, p = counterparty or "", purpose or ""
    return (("омисси" in p or "лата за" in p or "нформирован" in p)
            and ("ТБанк" in c or "Сбербанк" in c or "СБЕРБАНК" in c))


# Личные регулярки в ZenMoney: категория по payee. Матчи консервативные (точные
# строки/узкие префиксы) — такси/доставку не трогаем, они бывают бизнесовыми.
_ZEN_RECURRING_EXACT = {
    "Яндекс.Плюс": "subscriptions",
    "Sportbox.ru": "subscriptions",
    "МегаФон": "telecom",
    "PAO MegaFon": "telecom",
    "За услугу «Уведомления»": "card_fees",
    "Обслуживание карты": "card_fees",
}
_ZEN_RECURRING_PREFIX = [
    ("YM*OKKO", "subscriptions"),
    ("YM*MATCHTV", "subscriptions"),
    ("MEGAFON", "telecom"),
]

RECURRING_LABELS = {
    "subscriptions": "Подписки",
    "telecom": "Связь",
    "card_fees": "Услуги банка · личные карты",
    "bank_fees": "Комиссии банка · ИП",
}


def zen_recurring_category(payee) -> str | None:
    p = (payee or "").strip()
    if p in _ZEN_RECURRING_EXACT:
        return _ZEN_RECURRING_EXACT[p]
    # Яндекс.Плюс в банковской выписке: YANDEX*XXXX*PLUS
    if p.startswith("YANDEX*") and p.endswith("*PLUS"):
        return "subscriptions"
    for pref, cat in _ZEN_RECURRING_PREFIX:
        if p.startswith(pref):
            return cat
    return None


def _accountable_issue_tx_ids() -> set:
    """Банковские транзакции, оформленные как «выдача под отчёт» — бейдж в ДДС."""
    conn = get_production()
    try:
        # accountable_ops гарантированно создаётся ensure-схемой на старте (db.py),
        # поэтому не глушим ошибку в except: пропавшая таблица/колонка обязана
        # всплыть, а не молча выкидывать бейдж из ДДС (см. код-правило 2026-07-21).
        return {
            str(r["finance_tx_id"])
            for r in conn.execute(
                "SELECT finance_tx_id FROM accountable_ops WHERE finance_tx_id IS NOT NULL"
            )
        }
    finally:
        conn.close()


def _transfer_tx_ids() -> set:
    """Банковские транзакции, помеченные ВРУЧНУЮ «Перевод между своими» (обе
    ноги: bank-in/bank-out). Итоговый признак перевода = ручные ∪ авто-детект
    (is_own_transfer_tx). Такие не являются оборотом бизнеса — /summary и футер
    ДДС их исключают; балансы счетов не трогаются (они от банка)."""
    conn = get_production()
    try:
        return {
            str(r["tx_id"])
            for r in conn.execute(
                "SELECT tx_id FROM inbox_dismissed WHERE reason = ? AND source IN ('bank-in','bank-out')",
                (TRANSFER_REASON,),
            )
        }
    finally:
        conn.close()


@router.get("/abroad-summary")
def abroad_summary(months: int = Query(12, le=36), user=Depends(get_current_user)):
    """Сколько ушло себе за границу — по месяцам и строками, в рублях.

    Вывод опознаётся по МАРШРУТУ (`abroad_routes`): Avosend, Золотая корона,
    Узбекистан, прямые переводы — до 23.09.2026 считались только строки «одной
    записью», и сентябрь показывал 1 500 ₽ вместо ~156 тыс. через Avosend.

    Видно всем, включая бухгалтера (решение Юры 22.09.2026): деньги уходят
    с рублёвой карты, и без этой строки у неё не сойдётся остаток. Маршрут,
    получатель и назначение — только владельцу; из-за границы не отдаётся ничего."""
    from db import get_zenmoney
    from zm_scope import scope_for
    import abroad_routes
    scope = scope_for(user)
    service = scope_for(None, owner=True)       # классификация не зависит от доступа
    conn = get_zenmoney()
    try:
        rows = conn.execute("SELECT * FROM zm_transactions WHERE deleted = 0 ORDER BY date DESC").fetchall()
    finally:
        conn.close()
    items = abroad_routes.outflows(rows, service)

    by_month: dict[str, dict] = {}
    for i in items:
        period = (i["date"] or "")[:7]
        slot = by_month.setdefault(period, {"period": period, "amount_rub": 0.0, "count": 0, "routes": {}})
        slot["amount_rub"] = round(slot["amount_rub"] + i["amount_rub"], 2)
        slot["count"] += 1
        r = slot["routes"].setdefault(i["route"], {"route": i["route"], "title": i["route_title"],
                                                   "amount_rub": 0.0, "count": 0})
        r["amount_rub"] = round(r["amount_rub"] + i["amount_rub"], 2)
        r["count"] += 1

    periods = sorted(by_month.values(), key=lambda m: m["period"])[-months:]
    keep = {p["period"] for p in periods}
    items = [i for i in items if (i["date"] or "")[:7] in keep]
    for p in periods:
        p["routes"] = sorted(p["routes"].values(), key=lambda r: -r["amount_rub"])
    totals: dict[str, dict] = {}
    for i in items:
        t = totals.setdefault(i["route"], {"route": i["route"], "title": i["route_title"], "amount_rub": 0.0, "count": 0})
        t["amount_rub"] = round(t["amount_rub"] + i["amount_rub"], 2)
        t["count"] += 1

    if not scope.is_owner:
        # Бухгалтеру — сумма и дата, без маршрута и деталей (решение 22.09.2026)
        for p in periods:
            p.pop("routes", None)
        items = [{"id": i["id"], "date": i["date"], "amount_rub": i["amount_rub"]} for i in items]
        route_totals = None
    else:
        route_totals = sorted(totals.values(), key=lambda r: -r["amount_rub"])
    return {
        "months": periods,
        "rows": items,
        "routes": route_totals,
        "total": round(sum(p["amount_rub"] for p in periods), 2),
        "count": sum(p["count"] for p in periods),
    }


@router.get("/alloc-map")
def alloc_map(user=Depends(get_current_user)):
    """Единая карта «чем разнесена транзакция» для ДДС и «Личных» (аудит 11.09.2026):
    расходы, платежи, лицевой счёт, привязки фин-агента, обязательства, подотчёт,
    счета, скрытое, переводы себе, служебное. См. backend/alloc_map.py."""
    from alloc_map import build
    from zm_scope import scope_for
    return build(scope=scope_for(user))


@router.get("/transactions")
def list_transactions(
    account: Optional[str] = None,
    direction: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    search: Optional[str] = None,
    limit: int = Query(100, le=500),
):
    conn = get_finance()
    bank_rows = []
    try:
        sql = "SELECT * FROM transactions WHERE 1=1"
        params = []
        if account:
            sql += " AND account = ?"
            params.append(account)
        if direction:
            sql += " AND direction = ?"
            params.append(direction)
        if date_from:
            sql += " AND date >= ?"
            params.append(date_from)
        if date_to:
            sql += " AND date <= ?"
            params.append(date_to)
        if search:
            sql += " AND (purpose LIKE ? OR counterparty LIKE ?)"
            params += [f"%{search}%"] * 2
        sql += " ORDER BY date DESC, id DESC LIMIT ?"
        params.append(limit)
        rows = conn.execute(sql, params).fetchall()
        transfers = _transfer_tx_ids()
        accountable_issues = _accountable_issue_tx_ids()
        from routers.taxes import is_tax_tx
        bank_rows = [{
            **dict(r),
            "is_transfer": str(r["id"]) in transfers or is_own_transfer_tx(r["counterparty"], r["purpose"]),
            "is_tax": r["direction"] == "out" and is_tax_tx(r["counterparty"], r["purpose"]),
            "is_fee": r["direction"] == "out" and is_bank_fee_tx(r["counterparty"], r["purpose"]),
            "is_accountable_issue": str(r["id"]) in accountable_issues,
        } for r in rows]
    except Exception as e:
        # Без банковских строк ДДС выглядит как «операций не было» — врать нельзя.
        raise HTTPException(status_code=503, detail=f"finance.db недоступна: {e}")
    finally:
        conn.close()

    # Merge fund transactions from production.db
    fund_rows = []
    if not account:  # fund transactions have no bank account filter
        try:
            prod = get_production()
            fsql = """
                SELECT ft.id, ft.date, ft.direction, ft.amount, ft.note,
                       f.name AS fund_name
                FROM fund_transactions ft
                JOIN funds f ON f.id = ft.fund_id
                WHERE 1=1
            """
            fparams = []
            if direction:
                fsql += " AND ft.direction = ?"
                fparams.append(direction)
            if date_from:
                fsql += " AND ft.date >= ?"
                fparams.append(date_from)
            if date_to:
                fsql += " AND ft.date <= ?"
                fparams.append(date_to)
            if search:
                fsql += " AND (ft.note LIKE ? OR f.name LIKE ?)"
                fparams += [f"%{search}%"] * 2
            fsql += " ORDER BY ft.date DESC, ft.created_at DESC LIMIT ?"
            fparams.append(limit)
            for r in prod.execute(fsql, fparams).fetchall():
                fund_rows.append({
                    "id": r["id"],
                    "date": r["date"],
                    "direction": r["direction"],
                    "amount": r["amount"],
                    "counterparty": r["note"] or "",
                    "purpose": f"Фонд: {r['fund_name']}",
                    "bank": "fund",
                    "fund_name": r["fund_name"],
                    "source": "fund",
                })
        except Exception as e:
            raise HTTPException(status_code=503, detail=f"production.db недоступна: {e}")
        finally:
            prod.close()

    all_rows = bank_rows + fund_rows
    all_rows.sort(key=lambda x: (x.get("date") or "", x.get("id") or ""), reverse=True)
    return all_rows[:limit]


@router.get("/summary")
def get_summary():
    # Переводы между своими счетами — не оборот: авто-распознанные (по назначению)
    # и помеченные вручную исключаем из сумм и графика (балансы не трогаются —
    # они от банка).
    transfers = _transfer_tx_ids()
    not_transfer = f" AND NOT {OWN_TRANSFER_SQL}"
    tparams: list = []
    if transfers:
        not_transfer += f" AND CAST(id AS TEXT) NOT IN ({','.join('?' * len(transfers))})"
        tparams = list(transfers)
    conn = get_finance()
    try:
        month_data = conn.execute(
            f"""
            SELECT
                SUM(CASE WHEN direction='in' THEN amount ELSE 0 END) as income,
                SUM(CASE WHEN direction='out' THEN amount ELSE 0 END) as expense
            FROM transactions
            WHERE strftime('%Y-%m', date) = strftime('%Y-%m', 'now'){not_transfer}
            """, tparams
        ).fetchone()

        totals = conn.execute(
            f"""
            SELECT
                SUM(CASE WHEN direction='in' THEN amount ELSE 0 END) as total_in,
                SUM(CASE WHEN direction='out' THEN amount ELSE 0 END) as total_out
            FROM transactions
            WHERE 1=1{not_transfer}
            """, tparams
        ).fetchone()

        monthly = conn.execute(
            f"""
            SELECT
                strftime('%Y-%m', date) as month,
                SUM(CASE WHEN direction='in' THEN amount ELSE 0 END) as income,
                SUM(CASE WHEN direction='out' THEN amount ELSE 0 END) as expense
            FROM transactions
            WHERE date >= date('now', '-6 months'){not_transfer}
            GROUP BY month
            ORDER BY month
            """, tparams
        ).fetchall()

        return {
            "current_month": dict(month_data) if month_data else {},
            "total_in": round(totals["total_in"] or 0, 2) if totals else 0,
            "total_out": round(totals["total_out"] or 0, 2) if totals else 0,
            "monthly_chart": [dict(r) for r in monthly],
        }
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"База недоступна: {e}")
    finally:
        conn.close()


@router.get("/recurring")
def recurring_summary():
    """Регулярные траты по категориям: комиссии банка (ИП, finance.db) и личные
    регулярки (подписки/связь/услуги карт, zenmoney.db). Юра следит за объёмом
    и оправданностью — категории раздельные, скрываются из Разноски автоматом."""
    from datetime import date as _date
    today = _date.today()
    cur_month = today.strftime("%Y-%m")
    m, y = today.month - 6, today.year
    if m <= 0:
        m, y = m + 12, y - 1
    six_months_ago = f"{y}-{m:02d}-01"
    cats: dict = {k: {"key": k, "label": lbl, "count": 0, "total": 0.0,
                      "current_month": 0.0, "last6": 0.0, "last": []}
                  for k, lbl in RECURRING_LABELS.items()}

    def add(cat, d, amount, title):
        c = cats[cat]
        c["count"] += 1
        c["total"] += amount
        if (d or "").startswith(cur_month):
            c["current_month"] += amount
        if (d or "") >= six_months_ago:
            c["last6"] += amount
        if len(c["last"]) < 5:
            c["last"].append({"date": d, "amount": amount, "title": title})

    conn = get_finance()
    try:
        for r in conn.execute(
            f"SELECT date, amount, counterparty, purpose FROM transactions "
            f"WHERE direction = 'out' AND {BANK_FEE_SQL} ORDER BY date DESC"
        ):
            add("bank_fees", r["date"], r["amount"] or 0, r["purpose"] or r["counterparty"])
    finally:
        conn.close()

    # Регулярные траты — рублёвый контур: подписка в лари это другие деньги,
    # и в одну сумму с рублёвой она не складывается (валютный замок 22.09.2026).
    from db import get_zenmoney
    from zm_scope import scope_for
    zscope = scope_for(None, owner=True)
    zconn = get_zenmoney()
    try:
        for r in zconn.execute(
            "SELECT date, outcome, payee, income_account, outcome_account FROM zm_transactions "
            "WHERE outcome > 0 AND income = 0 AND deleted = 0 ORDER BY date DESC"
        ):
            if zscope.row_currency(r, "outcome") != "RUB":
                continue
            cat = zen_recurring_category(r["payee"])
            if cat:
                add(cat, r["date"], r["outcome"] or 0, r["payee"])
    finally:
        zconn.close()

    out = []
    for c in cats.values():
        c["total"] = round(c["total"], 2)
        c["current_month"] = round(c["current_month"], 2)
        c["month_avg"] = round(c["last6"] / 6, 2)
        del c["last6"]
        out.append(c)
    return {"categories": out}


@router.get("/personal-spending")
def personal_spending():
    """Личная статистика Юры (не бизнес): (1) переводы себе — ZM-оттоки владельцу
    (payee_rules.entity_type='self') плюс переводы, пересекающие границу; (2)
    помеченное «Личное» в Разноске — разовый скрыв (inbox_dismissed.reason='Личное')
    и правило (payee_rules.entity_type='personal'). Read-only, на бизнес-цифры не
    влияет. Контуры непересекающиеся: переводы себе исключены из bucket B.

    Признак «перевод себе» с 22.09.2026 ОДИН — `payee_rules.entity_type='self'`
    (список правит Юра в «Правилах плательщиков»). Отдельного ZEN_OWN_PAYEES
    больше нет: пятая правда о переводе себе умерла, шестая не заводится."""
    from datetime import date as _date
    today = _date.today()
    cur_month = today.strftime("%Y-%m")
    m, y = today.month - 6, today.year
    if m <= 0:
        m, y = m + 12, y - 1
    six_months_ago = f"{y}-{m:02d}-01"
    # Райффайзен-переводы + помеченное личным с градацией по под-категориям.
    # Ключ под-категории: "sub:{Название}"; в UI строка «Личное · {Название}».
    cats = {"raiffeisen": {"key": "raiffeisen", "label": "Переводы себе"},
            "abroad": {"key": "abroad", "label": "Себе за границу"}}
    for sc in PERSONAL_SUBCATS:
        cats[f"sub:{sc}"] = {"key": f"sub:{sc}", "label": f"Личное · {sc}"}
    for c in cats.values():
        c.update(count=0, total=0.0, current_month=0.0, last6=0.0)

    def add(cat, d, amount):
        c = cats[cat]
        c["count"] += 1
        c["total"] += amount
        if (d or "").startswith(cur_month):
            c["current_month"] += amount
        if (d or "") >= six_months_ago:
            c["last6"] += amount

    def sub_key(subcat):
        sc = (subcat or "").strip() or "Прочее"
        return f"sub:{sc}" if f"sub:{sc}" in cats else "sub:Прочее"

    # personal-правила (pattern → под-категория) + разовые dismiss «Личное[: субкат]»
    from alloc_map import is_self, self_patterns
    prod = get_production()
    try:
        selfp = self_patterns(prod)
        personal_patterns = {
            (r["pattern"] or "").strip().lower(): (r["category"] or "").strip() or "Прочее"
            for r in prod.execute(
                "SELECT pattern, category FROM payee_rules WHERE entity_type = 'personal'"
            )
        }
        dismissed_zen, dismissed_bank = {}, {}
        for r in prod.execute(
            "SELECT tx_id, source, reason FROM inbox_dismissed "
            "WHERE reason = 'Личное' OR reason LIKE 'Личное:%'"
        ):
            reason = r["reason"] or ""
            subcat = reason.split(":", 1)[1].strip() if ":" in reason else "Прочее"
            (dismissed_zen if r["source"] == "zen-out" else dismissed_bank)[str(r["tx_id"])] = subcat
    finally:
        prod.close()

    # ZenMoney: Райффайзен-переводы + помеченное личным (кроме Райффайзен-переводов)
    from db import get_zenmoney
    from zm_scope import scope_for
    zscope = scope_for(None, owner=True)
    zconn = get_zenmoney()
    try:
        import abroad_routes
        for r in zconn.execute(
            "SELECT id, date, income, outcome, payee, comment, income_account, outcome_account FROM zm_transactions "
            "WHERE outcome > 0 AND income = 0 AND deleted = 0"
        ):
            # Траты заграничных карт живут в своём разделе и в рублёвую
            # «личную» статистику не подмешиваются.
            if zscope.row_currency(r, "outcome") != "RUB":
                continue
            # Вывод себе за границу (Avosend, Корона…) — отдельная строка ниже
            if abroad_routes.route_of(r, zscope):
                continue
            payee = (r["payee"] or "").strip()
            amount = r["outcome"] or 0
            if is_self(payee, selfp):
                add("raiffeisen", r["date"], amount)
            elif payee.lower() in personal_patterns:
                add(sub_key(personal_patterns[payee.lower()]), r["date"], amount)
            elif str(r["id"]) in dismissed_zen:
                add(sub_key(dismissed_zen[str(r["id"])]), r["date"], amount)

        # Вывод себе за границу — отдельной строкой и ТОЛЬКО ногой, пересекающей
        # границу: внутрироссийский шаг уже посчитан выше как «перевод себе»,
        # а конвертации внутри заграничных счетов сюда не идут вовсе.
        for r in abroad_routes.outflows(zconn.execute(
                "SELECT * FROM zm_transactions WHERE deleted = 0 AND outcome > 0").fetchall(), zscope):
            add("abroad", r["date"], r["amount_rub"])
    finally:
        zconn.close()

    # Банк: помеченное личным (редко)
    fconn = get_finance()
    try:
        for r in fconn.execute(
            "SELECT id, date, amount, counterparty FROM transactions WHERE direction = 'out'"
        ):
            cp = (r["counterparty"] or "").strip()
            amount = r["amount"] or 0
            if cp.lower() in personal_patterns:
                add(sub_key(personal_patterns[cp.lower()]), r["date"], amount)
            elif str(r["id"]) in dismissed_bank:
                add(sub_key(dismissed_bank[str(r["id"])]), r["date"], amount)
    finally:
        fconn.close()

    out = []
    for c in cats.values():
        if c["count"] == 0 and c["key"] != "raiffeisen":
            continue  # пустые под-категории не показываем; Райффайзен — всегда
        c["total"] = round(c["total"], 2)
        c["current_month"] = round(c["current_month"], 2)
        c["month_avg"] = round(c["last6"] / 6, 2)
        del c["last6"]
        out.append(c)
    return {"categories": out, "total": round(sum(c["total"] for c in out), 2)}


DESIGN_ROW = "Проектные работы"


@router.get("/by-brand")
def finance_by_brand(split_design: bool = Query(False, description="проектные работы отдельной строкой")):
    """Доход/расход/прибыль по брендам (через заказы).

    `split_design=1` (главная, решение Юры 25.09.2026): заказы `activity='design'` —
    отдельная строка «Проектные работы», а не часть бренда (проекты идут под pbpb, но
    это другой вид деятельности). Без параметра — как было: карточке бренда в вики
    нужен бренд целиком."""
    conn = get_production()
    try:
        NO_BRAND = "Без бренда"
        agg: dict = {}

        from segments import brand_canon

        def key(row):
            # Методика (прозрачно, ТЗ Баффета 11.12.2026): бренд — в канон (MeRA → MèRA,
            # иначе бренд раздваивался); при split_design ВСЕ заказы activity=design —
            # строка «Проектные работы» независимо от бренда. Сегменты activity×brand —
            # GET /api/reports/segments.
            if split_design and (row["activity"] or "") == "design":
                return DESIGN_ROW
            return brand_canon(row["brand"])

        def slot(brand):
            b = brand or NO_BRAND
            if b not in agg:
                agg[b] = {"brand": b, "income": 0.0, "expense": 0.0,
                          "price_plan": 0.0, "cost_plan": 0.0, "orders_count": 0}
            return agg[b]

        # порядок/цвета брендов
        brand_meta = {}
        try:
            for r in conn.execute("SELECT name, color FROM brands ORDER BY sort_order, name").fetchall():
                brand_meta[r["name"]] = r["color"]
                slot(r["name"])  # показывать даже бренды без движений
        except Exception:
            pass

        # доход: платежи → заказ → бренд
        for r in conn.execute(
            """SELECT o.brand AS brand, o.activity AS activity, COALESCE(SUM(p.amount),0) AS s
               FROM payments p JOIN orders o ON o.id = p.order_id
               GROUP BY o.brand, o.activity""").fetchall():
            slot(key(r))["income"] += r["s"] or 0

        # расход: факт заказа = expenses + НЕпокрытые ими обязательства.
        # Раньше считались только creditors.paid — ручные/разнесённые расходы
        # без обязательства в брендовый P&L не попадали вовсе.
        # Дедуп тот же, что в orders._plan_fact (инвариант «одна оплата = один факт»).
        for r in conn.execute(
            """SELECT o.brand AS brand, o.activity AS activity, COALESCE(SUM(e.amount),0) AS s
               FROM expenses e JOIN orders o ON o.id = e.order_id
               GROUP BY o.brand, o.activity""").fetchall():
            slot(key(r))["expense"] += r["s"] or 0
        for r in conn.execute(
            """SELECT o.brand AS brand, o.activity AS activity, COALESCE(SUM(c.paid),0) AS s
               FROM creditors c JOIN orders o ON o.id = c.order_id
               WHERE NOT EXISTS (
                 SELECT 1 FROM expenses e WHERE e.order_id = c.order_id AND (
                      e.creditor_id = c.id
                   OR (e.finance_tx_id  IS NOT NULL AND e.finance_tx_id  = c.finance_tx_id)
                   OR (e.zenmoney_tx_id IS NOT NULL AND e.zenmoney_tx_id = c.zenmoney_tx_id)))
               GROUP BY o.brand, o.activity""").fetchall():
            slot(key(r))["expense"] += r["s"] or 0

        # план по заказам
        for r in conn.execute(
            """SELECT brand, activity, COALESCE(SUM(price_plan),0) AS pp, COALESCE(SUM(cost_plan),0) AS cp,
                      COUNT(*) AS cnt
               FROM orders WHERE archived = 0 GROUP BY brand, activity""").fetchall():
            s = slot(key(r))
            s["price_plan"] += r["pp"] or 0
            s["cost_plan"] += r["cp"] or 0
            s["orders_count"] += r["cnt"] or 0

        result = []
        for b, v in agg.items():
            v["profit"] = round(v["income"] - v["expense"], 2)
            v["income"] = round(v["income"], 2)
            v["expense"] = round(v["expense"], 2)
            v["price_plan"] = round(v["price_plan"], 2)
            v["cost_plan"] = round(v["cost_plan"], 2)
            v["color"] = brand_meta.get(b)
            # Ключ activity есть у КАЖДОЙ строки: у брендовых он None («не выделенный
            # контур» — там смешаны все виды, а при split_design=0 и проектные тоже),
            # у строки проектных работ — "design". Иначе фронт различал бы контуры по
            # наличию ключа, а не по значению.
            v["activity"] = None
            if b == DESIGN_ROW:
                v["activity"] = "design"
                v["color"] = "#6B6355"   # не бренд — нейтральный, чтобы не спорить с оранжевым MèRA
            v["rule"] = ("activity=design, любой бренд" if b == DESIGN_ROW
                         else ("brand пуст" if b == NO_BRAND else
                               f"brand={b}" + (", кроме activity=design" if split_design else "")))
            result.append(v)
        # бренды с движением/планом вперёд, «Без бренда» в конец
        result.sort(key=lambda x: (x["brand"] == NO_BRAND, -(x["income"] + x["price_plan"])))
        return result
    finally:
        conn.close()


@router.get("/debtors")
def get_debtors():
    prod = get_production()
    fin = get_finance()
    try:
        # Правило дебиторки (Юра, 30.07.2026): «смета-черновик — просто смета,
        # которую я собрал; что с ней будет — вопрос переговоров». Долг существует,
        # когда договорённость состоялась:
        #   * заказ В ПРОИЗВОДСТВЕ или ЗАВЕРШЁН (работа идёт/сдана), либо
        #   * клиент НАЧАЛ ПЛАТИТЬ (paid > 0) — даже если статус ещё «проект».
        # «Ждёт оплаты» — не дебиторка, а потенциальная выручка (блок potential ниже).
        # Требования approved-сметы больше нет: у завершённых заказов со сметой-
        # черновиком (Кафе Ануш, Mirra летка) долг реален — цена подтверждена делом.
        orders = prod.execute(
            """
            SELECT
                o.id, o.number, o.title, o.status, o.deadline,
                c.name AS customer_name,
                o.price_plan, o.cost_plan, o.finance_tx_id,
                COALESCE(SUM(p.amount), 0) AS paid_manual
            FROM orders o
            LEFT JOIN customers c ON c.id = o.customer_id
            LEFT JOIN payments p ON p.order_id = o.id
            WHERE o.archived = 0
              AND o.settled_at IS NULL
              AND o.status NOT IN ('cancelled', 'awaiting_payment')
            GROUP BY o.id
            HAVING o.status IN ('in_production', 'completed')
                OR COALESCE(SUM(p.amount), 0) > 0
            ORDER BY o.price_plan DESC
            """
        ).fetchall()

        # Build Map: bank_tx_id → payment amount (from production.db payments)
        bank_tx_map: dict = {}
        try:
            prod2 = get_production()
            brows = prod2.execute("SELECT bank_tx_id, amount FROM payments WHERE bank_tx_id IS NOT NULL").fetchall()
            for br in brows:
                bank_tx_map[br["bank_tx_id"]] = bank_tx_map.get(br["bank_tx_id"], 0) + (br["amount"] or 0)
            prod2.close()
        except Exception:
            pass

        from routers.orders import STATUS_LABELS, _margin, _transit_facts, _discounts, _extras_totals   # один словарь/формула на систему

        # Транзитный факт — ОДИН раз на весь список. Без предрасчёта _margin зовёт
        # _transit_facts на каждый заказ, а тот заново сканирует expenses/creditors
        # и открывает zenmoney.db (третье такое место; два предыдущих закрыты так же).
        tfacts = _transit_facts(prod)
        discounts = _discounts(prod)   # и скидки — одним запросом на оба цикла ниже
        extras = _extras_totals(prod)  # допработы: цена заказа = смета + допы

        result = []
        snoozed = []
        snz = _active_snoozes(prod, "order")   # «убрано из актуального» (п.7)
        for r in orders:
            row = dict(r)
            paid_total = row["paid_manual"]
            # Долг — от ЖИВОЙ выручки активной сметы (та же цифра, что колонка
            # «К получению» в списке заказов): хранимый price_plan у черновиков — кэш.
            m = _margin(prod, row["id"], row["price_plan"], row["cost_plan"],
                        transit_facts=tfacts, discounts=discounts, extras=extras)
            row["price_plan"] = m["revenue"]
            row.pop("cost_plan", None)
            debt = round((m["revenue"] or 0) - paid_total, 2)
            row["paid_total"] = round(paid_total, 2)
            row["paid_bank"] = 0
            row["debt"] = debt
            row["status_label"] = STATUS_LABELS.get(row["status"], row["status"])
            if debt > 0:
                if row["id"] in snz:
                    row["snoozed"] = snz[row["id"]]
                    snoozed.append(row)
                else:
                    result.append(row)

        result.sort(key=lambda x: x["debt"], reverse=True)
        total_debt = sum(r["debt"] for r in result)
        total_plan = sum(r["price_plan"] or 0 for r in result)
        total_paid = sum(r["paid_total"] for r in result)

        # Потенциальная выручка — заказы «Ждёт оплаты»: ориентир, который Юра может
        # получить, если дожмёт оплату. Отдельно от дебиторки, утверждённая смета
        # не требуется: сам статус — подтверждение Юры, что счёт выставлен.
        # Цена — живая, из активной сметы (_margin), а не хранимое поле заказа:
        # у draft-смет поле синкается только при approve и врёт (ORD-005: 212 300
        # в поле против 195 600 по смете) — список заказов показывает живую,
        # potential обязан совпадать с ним. Ленивый импорт против циклического.
        # transit_facts — тот же предрасчёт, что и выше: второй цикл по заказам.
        potential = []
        for r in prod.execute(
            """SELECT o.id, o.number, o.title, o.deadline, o.price_plan, o.cost_plan,
                      c.name AS customer_name,
                      COALESCE(SUM(p.amount), 0) AS paid_total
               FROM orders o
               LEFT JOIN customers c ON c.id = o.customer_id
               LEFT JOIN payments p ON p.order_id = o.id
               WHERE o.archived = 0 AND o.status = 'awaiting_payment'
               GROUP BY o.id"""
        ).fetchall():
            row = dict(r)
            m = _margin(prod, row["id"], row["price_plan"], row["cost_plan"],
                        transit_facts=tfacts, discounts=discounts, extras=extras)
            row["price_plan"] = m["revenue"]
            row.pop("cost_plan", None)
            row["rest"] = round((m["revenue"] or 0) - (row["paid_total"] or 0), 2)
            potential.append(row)
        potential.sort(key=lambda x: x["rest"], reverse=True)

        # «Расчёты закрыты» — заказы, чей долг Юра признал непривязанным и закрыл
        # (orders.settled_at). Из дебиторки исключены выше; здесь — отдельным
        # списком, чтобы было видно, что и на сколько заглушено.
        settled = []
        for r in prod.execute(
            """SELECT o.id, o.number, o.title, o.status, o.price_plan, o.cost_plan,
                      o.settled_at, o.settled_note, c.name AS customer_name,
                      COALESCE(SUM(p.amount), 0) AS paid_total
               FROM orders o
               LEFT JOIN customers c ON c.id = o.customer_id
               LEFT JOIN payments p ON p.order_id = o.id
               WHERE o.archived = 0 AND o.settled_at IS NOT NULL
               GROUP BY o.id"""
        ).fetchall():
            row = dict(r)
            m = _margin(prod, row["id"], row["price_plan"], row["cost_plan"],
                        transit_facts=tfacts, discounts=discounts, extras=extras)
            row["price_plan"] = m["revenue"]
            row.pop("cost_plan", None)
            row["unlinked"] = round((m["revenue"] or 0) - (row["paid_total"] or 0), 2)
            row["status_label"] = STATUS_LABELS.get(row["status"], row["status"])
            settled.append(row)
        settled.sort(key=lambda x: x["unlinked"], reverse=True)

        return {
            "items": result,
            "total": round(total_debt, 2),
            "total_plan": round(total_plan, 2),
            "total_paid": round(total_paid, 2),
            "potential": potential,
            "potential_total": round(sum(x["rest"] for x in potential), 2),
            "settled": settled,
            "settled_count": len(settled),
            "settled_unlinked_total": round(sum(x["unlinked"] for x in settled), 2),
            # заглушённые (п.7): не в total, видны отдельно
            "snoozed": snoozed,
            "snoozed_total": round(sum(x["debt"] for x in snoozed), 2),
        }
    finally:
        prod.close()
        fin.close()


# ── Заглушить, а не удалить (ТЗ 03.09.2026, п.7) ─────────────────────────────

SNOOZE_KINDS = ("creditor", "receivable", "order")


def _active_snoozes(conn, kind: str) -> dict:
    """Действующие снузы вида: {entity_id: row}. Истёкший срок — снуза нет."""
    return {r["entity_id"]: dict(r) for r in conn.execute(
        "SELECT * FROM snoozes WHERE entity_type = ? AND (until IS NULL OR until >= date('now'))",
        (kind,)).fetchall()}


def _fin_snoozes() -> tuple:
    """Счета, отложенные фин-агентом (alerts.py snooze, finance.db alert_snooze) —
    по номеру счёта, только чтение.

    Возвращает (снузы, ошибка|None). «Таблицы нет» — это честное «пусто» (фин-агент
    ни разу ничего не откладывал), а вот недоступная finance.db — деградация, и
    молчать о ней нельзя (code_rules 05.08.2026): пустой словарь молча возвращает
    заглушённые счета в актуальные и в total_debt, и человек видит долг, который
    сам же убрал."""
    try:
        conn = get_finance()
        try:
            return ({r["invoice_num"]: {"until": r["until"], "reason": r["reason"], "source": "fin"}
                     for r in conn.execute(
                         "SELECT invoice_num, until, reason FROM alert_snooze WHERE until >= date('now')").fetchall()},
                    None)
        finally:
            conn.close()
    except sqlite3.OperationalError as e:
        if "no such table" in str(e):
            return {}, None
        return {}, f"finance.db недоступна: {e}"
    except Exception as e:
        return {}, f"alert_snooze не прочитан: {e}"


def _parse_until(until: Optional[str]) -> Optional[str]:
    """Дата возврата снуза → канонический YYYY-MM-DD; пусто = навсегда.

    Сравнение в SQL строковое (until >= date('now')), поэтому непроверенная строка
    не даёт ни ошибки, ни эффекта: «31.12.2026» лексикографически меньше «2026-…»
    и снуз истекает мгновенно, а прошедшая дата принимается с ответом 200 и нулевым
    результатом (code_rules 03.09.2026)."""
    s = (until or "").strip()
    if not s:
        return None
    try:
        d = datetime.strptime(s, "%Y-%m-%d").date()
    except (ValueError, TypeError):
        raise HTTPException(status_code=400,
                            detail="until: дата в формате ГГГГ-ММ-ДД (например 2026-12-31) или пусто — навсегда")
    if d < datetime.now().date():
        raise HTTPException(status_code=400,
                            detail=f"until: {s} уже прошло — заглушка не подействует ни на день")
    return d.isoformat()


class SnoozeIn(BaseModel):
    until: Optional[str] = None     # YYYY-MM-DD; None = навсегда
    reason: str


@router.get("/snoozes")
def list_snoozes():
    """Всё заглушённое (вкладка «Архив»): с названием сущности, чтобы список читался."""
    conn = get_production()
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM snoozes WHERE until IS NULL OR until >= date('now') ORDER BY created_at DESC").fetchall()]
        for r in rows:
            r["title"], r["subtitle"] = None, None
            if r["entity_type"] == "creditor":
                c = conn.execute("""SELECT c.name, c.description, c.total, c.paid, o.number, o.title AS order_title
                                      FROM creditors c LEFT JOIN orders o ON o.id = c.order_id WHERE c.id = ?""",
                                 (r["entity_id"],)).fetchone()
                if c:
                    r["title"] = c["name"]; r["subtitle"] = c["description"] or c["order_title"]
                    r["amount"] = round((c["total"] or 0) - (c["paid"] or 0), 2)
                    r["order_number"] = c["number"]
            elif r["entity_type"] == "order":
                o = conn.execute("""SELECT o.number, o.title, o.price_plan, cu.name AS customer,
                                           COALESCE((SELECT SUM(p.amount) FROM payments p WHERE p.order_id = o.id), 0) AS paid
                                      FROM orders o LEFT JOIN customers cu ON cu.id = o.customer_id WHERE o.id = ?""",
                                 (r["entity_id"],)).fetchone()
                if o:
                    r["title"] = o["title"]; r["subtitle"] = o["customer"]
                    r["amount"] = round((o["price_plan"] or 0) - (o["paid"] or 0), 2)
                    r["order_number"] = o["number"]
        own_invoices = set()   # номера счетов, уже заглушённых у нас (для дедупа с фин-агентом)
        if any(r["entity_type"] == "receivable" for r in rows):
            try:
                fin = get_finance()
                try:
                    recs = {str(x["id"]): dict(x) for x in fin.execute("SELECT * FROM receivables").fetchall()}
                finally:
                    fin.close()
            except Exception:
                recs = {}
            for r in rows:
                if r["entity_type"] == "receivable" and r["entity_id"] in recs:
                    x = recs[r["entity_id"]]
                    r["title"] = x.get("client"); r["subtitle"] = f"счёт {x.get('invoice_num') or ''}".strip()
                    r["amount"] = round((x.get("amount") or 0) - (x.get("paid") or 0), 2)
                    if x.get("invoice_num"):
                        own_invoices.add(x["invoice_num"])
        # Один счёт мог быть заглушён и здесь (по id получателя), и фин-агентом
        # (по номеру счёта) — это ОДНА сущность: без схлопывания она стоит в
        # «Архиве» двумя строками и удваивает count.
        fin_snz, fin_err = _fin_snoozes()
        fin_rows = [{"entity_type": "receivable", "entity_id": inv, "until": v["until"], "reason": v["reason"],
                     "source": "fin", "title": f"счёт {inv}", "subtitle": "отложено фин-агентом"}
                    for inv, v in fin_snz.items() if inv not in own_invoices]
        return {"items": rows + fin_rows, "count": len(rows) + len(fin_rows),
                # «заглушек фин-агента нет» и «его база не прочиталась» — разные вещи
                "fin_checked": fin_err is None, "fin_error": fin_err}
    finally:
        conn.close()


@router.put("/snoozes/{kind}/{entity_id}")
def set_snooze(kind: str, entity_id: str, body: SnoozeIn):
    """Убрать из актуального: причина обязательна, until — дата возврата или пусто
    (навсегда). Повтор перезаписывает. Журнал — на сущность, не на снуз."""
    from audit import current_actor
    if kind not in SNOOZE_KINDS:
        raise HTTPException(status_code=400, detail=f"kind: одно из {SNOOZE_KINDS}")
    if not (body.reason or "").strip():
        raise HTTPException(status_code=400, detail="reason: причина обязательна — иначе через месяц не вспомнить")
    until = _parse_until(body.until)
    conn = get_production()
    try:
        conn.execute(
            """INSERT OR REPLACE INTO snoozes (entity_type, entity_id, until, reason, created_by, created_at)
               VALUES (?, ?, ?, ?, ?, datetime('now'))""",
            (kind, entity_id, until, body.reason.strip(), current_actor.get()))
        audit(conn, kind, entity_id, "snooze",
              f"Убрано из актуального {'до ' + until if until else 'навсегда'}: {body.reason.strip()}")
        conn.commit()
        return {"ok": True, "entity_type": kind, "entity_id": entity_id, "until": until,
                "reason": body.reason.strip()}
    finally:
        conn.close()


@router.delete("/snoozes/{kind}/{entity_id}")
def delete_snooze(kind: str, entity_id: str):
    if kind not in SNOOZE_KINDS:
        raise HTTPException(status_code=400, detail=f"kind: одно из {SNOOZE_KINDS}")
    conn = get_production()
    try:
        cur = conn.execute("DELETE FROM snoozes WHERE entity_type = ? AND entity_id = ?", (kind, entity_id))
        if cur.rowcount:
            audit(conn, kind, entity_id, "unsnooze", "Возвращено в актуальное")
        conn.commit()
        return {"ok": True, "removed": cur.rowcount}
    finally:
        conn.close()


# ── Кредиторы (кому должны мы) ───────────────────────────────────────────────

class CreditorIn(BaseModel):
    name: str
    total: float
    paid: float = 0
    description: Optional[str] = None
    order_id: Optional[str] = None
    due_date: Optional[str] = None
    estimate_item_id: Optional[str] = None


class CreditorPatch(BaseModel):
    paid: Optional[float] = None
    total: Optional[float] = None
    amount_plan: Optional[float] = None   # план строки (× количество позиции) — от него отклонение
    description: Optional[str] = None
    status: Optional[str] = None
    due_date: Optional[str] = None
    estimate_item_id: Optional[str] = None
    finance_tx_id: Optional[str] = None
    zenmoney_tx_id: Optional[str] = None
    closed_reason: Optional[str] = None   # obligations.CLOSE_REASONS; без него закрытие = 'manual'


def _no_payee(r: dict) -> bool:
    """Обязательство по строке сметы без получателя денег (obligations.has_payee)."""
    from obligations import has_payee
    if not r.get("estimate_line_id"):
        return False
    # Явный флаг сильнее guard-а по вспомогательному полю: строка, помеченная
    # «внутр.», обязана попасть во «внутренние» и при незаполненном type — иначе
    # она не видна ни в плашке, ни для close-stale kinds=['internal'].
    if r.get("line_internal"):
        return True
    if r.get("line_type") is None:
        return False   # строка сметы не подтянулась (LEFT JOIN) — гадать не о чем
    return not has_payee({"type": r.get("line_type"), "master_id": r.get("line_master_id"),
                          "contractor_name": r.get("line_contractor"),
                          "material_code": r.get("line_material_code"), "internal": r.get("line_internal")})


def _internal_open_rows(conn) -> list:
    """Открытые обязательства по строкам без получателя — по всей базе."""
    rows = [dict(r) for r in conn.execute("""
        SELECT c.id, c.order_id, c.name, c.total, c.paid, c.estimate_line_id,
               o.number AS order_number, o.title AS order_title,
               el.type AS line_type, el.master_id AS line_master_id, el.contractor_name AS line_contractor,
               el.material_code AS line_material_code, el.internal AS line_internal
          FROM creditors c
          JOIN estimate_lines el ON el.id = c.estimate_line_id
          LEFT JOIN orders o ON o.id = c.order_id
         WHERE c.status IN ('open', 'partial') AND (c.kind IS NULL OR c.kind != 'fixed')""").fetchall()]
    return [r for r in rows if _no_payee(r)]


@router.get("/creditors")
def get_creditors(status: Optional[str] = None, include_unstarted: bool = False):
    """Обязательства = ПЛАН закупок по заказам, не долг (ТЗ фин-агента 03.09.2026).

    Долг перед человеком — одно число, сальдо лицевого счёта (GET /ledger/balances):
    начисления там строятся из этих же строк, и показывать обе цифры рядом значит
    считать один долг дважды (Малафеев: 87 100 + 129 500). Здесь остаётся
    «осталось потратить по заказам в работе» — plan_rest_*: строки in_production
    с непокрытым остатком, не признанные проводкой лицевого счёта.

    Незапущенные заказы (черновик, смета, проект, ждёт оплаты, отмена) по умолчанию
    не отдаются вовсе — их место в карточке заказа; include_unstarted=1 возвращает
    их в items и plan_total (нужно подсказке ExpenseModal и переключателю на экране).

    Остаток строки считается с учётом ФАКТА (obligations.coverage): расходы,
    creditors.paid и выплаты лицевого счёта.
    """
    from obligations import coverage, effective_debt, recognized, ledger_accruals, creditor_masters
    conn = get_production()
    try:
        sql = """
            SELECT c.*, ei.title AS estimate_item_title,
                   es.id AS set_id, es.title AS set_title, es.status AS set_status,
                   es.created_at AS set_created_at,
                   el.type AS line_type, el.master_id AS line_master_id, el.contractor_name AS line_contractor,
                   el.material_code AS line_material_code, el.internal AS line_internal,
                   o.number AS order_number, o.title AS order_title, o.status AS order_status,
                   CASE
                     WHEN c.order_id IS NULL                         THEN 'debt'
                     WHEN o.id IS NULL                               THEN 'debt'
                     WHEN COALESCE(o.archived, 0) = 1                THEN 'plan'
                     WHEN o.status IN ('in_production', 'completed') THEN 'debt'
                     ELSE 'plan'
                   END AS scope,
                   -- «Неактуальное»: заказ уже в терминале, а строка ещё открыта.
                   -- Плашки «закрыть» на экране строятся по этому признаку.
                   CASE
                     WHEN c.order_id IS NULL OR o.id IS NULL  THEN NULL
                     WHEN COALESCE(o.archived, 0) = 1          THEN 'archived'
                     WHEN o.status = 'cancelled'               THEN 'cancelled'
                     WHEN o.status = 'completed'               THEN 'completed'
                   END AS stale_kind
            FROM creditors c
            LEFT JOIN estimate_items ei ON ei.id = c.estimate_item_id
            LEFT JOIN estimate_sets  es ON es.id = ei.set_id
            LEFT JOIN estimate_lines el ON el.id = c.estimate_line_id
            LEFT JOIN orders         o  ON o.id  = c.order_id
            WHERE 1=1
        """
        params = []
        if status == "all":
            pass  # без фильтров: ДДС сопоставляет транзакции со ВСЕМИ обязательствами, вкл. постоянные
        elif status:
            sql += " AND c.status = ? AND (c.kind IS NULL OR c.kind != 'fixed')"
            params.append(status)
        else:
            # kind='fixed' живут во вкладке «Постоянные» — в «Мы должны» не показываем.
            # partial — тоже живое: close_for_order его закрывает, а экран не показывал.
            sql += " AND c.status IN ('open','partial') AND (c.kind IS NULL OR c.kind != 'fixed')"
        if status != "all" and not include_unstarted:
            sql += """ AND (c.order_id IS NULL OR o.id IS NULL
                            OR (COALESCE(o.archived, 0) = 0 AND o.status IN ('in_production', 'completed')))"""
        sql += " ORDER BY c.created_at DESC"
        rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
        cov = coverage(conn)          # один вызов на весь список, без N+1
        ids = [r["id"] for r in rows]
        accrued = ledger_accruals(conn, ids)
        bound = creditor_masters(conn, ids)
        snz = _active_snoozes(conn, "creditor")
        from creditor_payments import linked_txs
        txs = linked_txs(conn)
        for r in rows:
            c = cov.get(r["id"], {})
            r["linked_txs"] = txs.get(r["id"], [])
            r["fact_exact"] = round(max(r["paid"] or 0, c.get("covered_exact", 0.0)), 2)
            r["fact_by_name"] = round(c.get("covered_by_name", 0.0), 2)
            r["fact_ledger"] = round(c.get("covered_ledger", 0.0), 2)
            r["fact"] = recognized(r, c)
            r["plan"] = round(r["amount_plan"] if r.get("amount_plan") is not None else (r["total"] or 0), 2)
            r["debt"] = effective_debt(r, c)
            r["cover_level"] = c.get("level")
            r["cover_sources"] = c.get("sources", [])
            r["bucket_hint"] = c.get("bucket_hint", 0.0)
            r["ambiguous"] = c.get("ambiguous", False)
            # Отклонение считается только от ОТДЕЛЬНО заданного плана (amount_plan).
            # Там, где его нет, план и есть total, и «отклонение» выродилось бы в
            # непокрытый остаток — а это долг (r["debt"]), а не отклонение от плана.
            r["variance"] = (round(r["fact"] - r["amount_plan"], 2)
                             if r.get("amount_plan") is not None and r["fact"] > 0 else None)
            # «Признано»: ручное начисление лицевого счёта заменило прикидку строки.
            r["recognized"] = r["id"] in accrued
            r["recognized_amount"] = accrued.get(r["id"], 0.0)
            r["covered"] = r["debt"] <= 0.01
            ms = bound.get(r["id"], [])
            r["master_ids"] = ms
            r["master_id"] = ms[0] if ms else None
            # Строка без получателя денег (резерв, наценка): обязательство лишнее (п.3)
            r["no_payee"] = _no_payee(r)
            # Заглушено (п.7): в суммы и плашки не входит, живёт во вкладке «Архив»
            r["snoozed"] = snz.get(r["id"])
        # items — полный список выбранного среза: по ключу ["creditors"] его читает
        # ExpenseModal (подсказка «это оплата обязательства?») с include_unstarted=1.
        # Заглушённое (п.7) не входит НИ в один итог ответа: items остаются полными
        # (их читает ExpenseModal), а суммы считаются по строкам без снуза. Иначе
        # «убрал из актуального» убирало строку только из plan_rest, а total_owed
        # и plan_total продолжали её показывать — при обещании «в суммы не входит».
        debt_rows = [r for r in rows if r.get("scope") == "debt" and not r["snoozed"]]
        plan_rows = [r for r in rows if r.get("scope") == "plan" and not r["snoozed"]]
        rest_rows = [r for r in debt_rows if r.get("order_status") == "in_production"
                     and not r["covered"] and not r["recognized"] and not r["snoozed"]]

        # Плашка «неактуальные» описывает состояние ВСЕЙ базы, поэтому считается
        # своим запросом, а не из rows: те уже сужены параметром status, и при
        # ?status=open плашка потеряла бы partial-строки, а при ?status=closed
        # показала бы нули вместо реальных сумм.
        stale_rows = [dict(r) for r in conn.execute("""
            SELECT c.id, c.order_id, c.total, c.paid,
                   o.number AS order_number, o.title AS order_title,
                   CASE
                     WHEN COALESCE(o.archived, 0) = 1 THEN 'archived'
                     WHEN o.status = 'cancelled'       THEN 'cancelled'
                     WHEN o.status = 'completed'       THEN 'completed'
                   END AS stale_kind
            FROM creditors c
            JOIN orders o ON o.id = c.order_id
            WHERE c.status IN ('open', 'partial')
              AND (c.kind IS NULL OR c.kind != 'fixed')
              AND (COALESCE(o.archived, 0) = 1 OR o.status IN ('cancelled', 'completed'))
        """).fetchall()]
        stale_rows = [r for r in stale_rows if r["id"] not in snz]
        for r in stale_rows:
            r["debt"] = effective_debt(r, cov.get(r["id"], {}))

        def _stale(kind):
            rk = [r for r in stale_rows if r.get("stale_kind") == kind]
            orders = {}
            for r in rk:
                o = orders.setdefault(r["order_id"], {"id": r["order_id"], "number": r["order_number"],
                                                       "title": r["order_title"], "count": 0, "total": 0.0})
                o["count"] += 1; o["total"] = round(o["total"] + r["debt"], 2)
            return {"count": len(rk), "total": round(sum(r["debt"] for r in rk), 2),
                    "orders": sorted(orders.values(), key=lambda x: -x["total"])}
        stale = {k: _stale(k) for k in ("completed", "cancelled", "archived")}
        # Внутренние строки (резерв, наценка) — обязательства без получателя денег,
        # рождённые до правила п.3. Закрываются плашкой (close-stale kinds=['internal']).
        internal_rows = [r for r in _internal_open_rows(conn)
                         if (r["paid"] or 0) <= 0.01 and cov.get(r["id"], {}).get("covered", 0.0) <= 0.01
                         and r["id"] not in snz]
        io = {}
        for r in internal_rows:
            o = io.setdefault(r["order_id"], {"id": r["order_id"], "number": r["order_number"],
                                              "title": r["order_title"], "count": 0, "total": 0.0})
            o["count"] += 1; o["total"] = round(o["total"] + (r["total"] or 0), 2)
        stale["internal"] = {"count": len(internal_rows),
                             "total": round(sum(r["total"] or 0 for r in internal_rows), 2),
                             "orders": sorted(io.values(), key=lambda x: -x["total"])}
        # Двойной комплект: открытые строки одного заказа из РАЗНЫХ смет (п.8) —
        # ошибка данных, показываем красной плашкой, не суммируем молча.
        by_o: dict = {}
        for r in rows:
            if r["status"] in ("open", "partial") and r.get("order_id") and r.get("set_id"):
                by_o.setdefault(r["order_id"], {}).setdefault(r["set_id"], []).append(r)
        double_sets = []
        for oid_, sets in by_o.items():
            if len(sets) < 2:
                continue
            any_r = next(iter(next(iter(sets.values()))))
            double_sets.append({"order_id": oid_, "number": any_r["order_number"], "title": any_r["order_title"],
                                "sets": [{"id": sid_, "title": rs[0]["set_title"], "status": rs[0]["set_status"],
                                          "count": len(rs), "total": round(sum(x["debt"] for x in rs), 2)}
                                         for sid_, rs in sets.items()]})

        # Строки РАБОТ без исполнителя у заказов в производстве (11.09.2026):
        # обязательство есть, адресата нет — оплата ляжет расходом, который строку
        # не покроет (L3 ищет по подрядчику) и в лицевой счёт мастера не попадёт.
        # Услуги без получателя — это «внутренние» (has_payee), доставка — обычно
        # такси; сюда только labor/work.
        from obligations import _PLAN_LABELS
        np_rows = [r for r in rows
                   if r["status"] in ("open", "partial") and r.get("order_status") == "in_production"
                   and not r.get("stale_kind") and (r.get("line_type") or "") in ("labor", "work")
                   and not r.get("line_internal") and not r.get("master_ids") and not r.get("line_contractor")
                   and (r["name"] or "").strip().lower().startswith(_PLAN_LABELS)
                   and r["id"] not in snz]
        npo = {}
        for r in np_rows:
            o = npo.setdefault(r["order_id"], {"id": r["order_id"], "number": r["order_number"],
                                               "title": r["order_title"], "set_id": r.get("set_id"),
                                               "count": 0, "total": 0.0, "lines": []})
            o["count"] += 1; o["total"] = round(o["total"] + (r["total"] or 0), 2)
            o["lines"].append({"id": r["id"], "name": r["name"], "total": r["total"]})
        no_payee = {"count": len(np_rows), "total": round(sum(r["total"] or 0 for r in np_rows), 2),
                    "orders": sorted(npo.values(), key=lambda x: -x["total"])}

        # Подсказка «двойное начисление»: ручная проводка по заказу БЕЗ creditor_id,
        # а в заказе открыта строка на ту же сумму — лицевой счёт считает обе.
        # Не сумма, а список на сверку (правка данных — только по решению Юры).
        open_by_order: dict = {}
        for r in rows:
            if r["status"] in ("open", "partial") and r.get("order_id"):
                open_by_order.setdefault(r["order_id"], []).append(r)
        double = []
        for m in conn.execute("""
            SELECT m.id, m.master_id, m.amount, m.happened_at, m.note, m.order_id, ms.name AS master_name
              FROM master_ledger m JOIN masters ms ON ms.id = m.master_id
             WHERE m.kind = 'accrual' AND m.creditor_id IS NULL AND m.order_id IS NOT NULL""").fetchall():
            for r in open_by_order.get(m["order_id"], []):
                if abs((r["total"] or 0) - (m["amount"] or 0)) < 1 and (
                        not r["master_ids"] or m["master_id"] in r["master_ids"]):
                    double.append({"ledger_id": m["id"], "master_id": m["master_id"],
                                   "master_name": m["master_name"], "amount": m["amount"],
                                   "note": m["note"], "creditor_id": r["id"], "creditor_name": r["name"],
                                   "order_id": r["order_id"], "order_number": r["order_number"],
                                   "order_title": r["order_title"]})
        # «Похоже, заказ завершён» (ТЗ 03.09.2026, п.2): в производстве, оплачен
        # целиком, открытых остатков нет. Статус не меняем — плашка с кнопкой.
        from routers.orders import _margin
        from obligations import open_rest_by_order
        rest_by_order = open_rest_by_order(conn)
        looks_done = []
        for o in conn.execute("""
            SELECT o.id, o.number, o.title, o.price_plan, o.cost_plan,
                   COALESCE((SELECT SUM(p.amount) FROM payments p WHERE p.order_id = o.id), 0) AS paid_total
              FROM orders o WHERE o.status = 'in_production' AND COALESCE(o.archived, 0) = 0""").fetchall():
            revenue = _margin(conn, o["id"], o["price_plan"], o["cost_plan"])["revenue"] or 0
            if revenue > 0 and (o["paid_total"] or 0) >= revenue - 0.01:
                looks_done.append({"id": o["id"], "number": o["number"], "title": o["title"],
                                   "revenue": round(revenue, 2), "paid_total": round(o["paid_total"] or 0, 2),
                                   "open_rest": rest_by_order.get(o["id"], 0.0),
                                   "open_count": sum(1 for r in rows if r.get("order_id") == o["id"]
                                                     and r["status"] in ("open", "partial"))})
        return {
            # завершённые / отменённые / архивные заказы с открытыми строками — то, что
            # на экране «неактуально» и закрывается кнопкой (POST /creditors/close-stale)
            "stale": stale,
            "looks_done": looks_done,
            "double_sets": double_sets,
            "no_payee": no_payee,
            "snoozed": [r for r in rows if r["snoozed"]],
            "items": rows,
            "total_owed": round(sum(r["total"] or 0 for r in debt_rows), 2),
            "total_paid": round(sum(r["fact"] for r in debt_rows), 2),
            "debt_count": len(debt_rows),
            # «Осталось потратить по заказам в работе» — прогноз, не долг.
            "plan_rest_total": round(sum(r["debt"] for r in rest_rows), 2),
            "plan_rest_count": len(rest_rows),
            # total_debt — алиас plan_rest_total на время переезда фронта; убрать после.
            "total_debt": round(sum(r["debt"] for r in rest_rows), 2),
            "plan_total": round(sum(r["debt"] for r in plan_rows), 2),
            "plan_count": len(plan_rows),
            "double_accrual": double,
            # завершённые заказы: расчёты можно закрыть одной кнопкой (= stale.completed)
            "closable_total": stale["completed"]["total"],
            "closable_count": stale["completed"]["count"],
        }
    finally:
        conn.close()


@router.get("/money-split")
def money_split(order: Optional[str] = Query(None, description="id или номер заказа — расшифровка одного заказа"),
                detail: bool = Query(False, description="добавить обороты лицевых счетов к «Мы должны»")):
    """«Уже потратили» / «Ещё предстоит потратить» / «Мы должны» — без пересечений (24.12.2026).
    Только чтение; правила — в поле rules, расчёт — money_split.build."""
    from money_split import build
    conn = get_production()
    try:
        oid = None
        if order:
            row = conn.execute("SELECT id, status, archived FROM orders WHERE id = ? OR number = ?", (order, order)).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Заказ не найден")
            if row["status"] != "in_production" or row["archived"]:
                raise HTTPException(status_code=409, detail={
                    "error": "order_not_active",
                    "message": "Сводка считает заказы в производстве; по остальным смотри карточку и лицевые счета"})
            oid = row["id"]
        return build(conn, oid, detail)
    finally:
        conn.close()


class CloseCompletedIn(BaseModel):
    order_ids: Optional[list] = None    # None = все завершённые заказы с долгом
    only_ids: Optional[list] = None     # конкретные обязательства (чекбоксы в окне)


# Какие заказы считаются «неактуальными» и какой причиной закрывать их обязательства.
STALE_KINDS = {
    "completed": ("COALESCE(o.archived,0) = 0 AND o.status = 'completed'", "order_completed", "завершённому"),
    "cancelled": ("COALESCE(o.archived,0) = 0 AND o.status = 'cancelled'", "order_cancelled", "отменённому"),
    "archived":  ("COALESCE(o.archived,0) = 1",                            "order_archived",  "архивному"),
}


class CloseStaleIn(BaseModel):
    kinds: List[str]                     # непустое подмножество STALE_KINDS
    order_ids: Optional[list] = None     # None = все подходящие; [] = ничего (не схлопывать!)
    only_ids: Optional[list] = None      # конкретные обязательства (чекбоксы в окне)


@router.post("/creditors/close-stale")
def close_stale_obligations(body: CloseStaleIn):
    """Закрыть обязательства заказов, которые уже в терминале: завершённых,
    отменённых, архивных. Обобщение close-completed (26.08.2026): отменённый
    ORD-005 держал 149 867 ₽ плана в сальдо подрядчиков, а кнопки для него не было.

    Правила те же: статус каждого заказа перепроверяется здесь (имя ручки —
    не проверка), всё-или-ничего, каждая строка — в журнал со снимком."""
    from obligations import close_for_order, _close_rows, coverage
    want_internal = "internal" in body.kinds
    kinds = [k for k in body.kinds if k in STALE_KINDS]
    if (not kinds and not want_internal) or len(kinds) + int(want_internal) != len(body.kinds):
        raise HTTPException(status_code=400, detail=f"kinds: непустое подмножество {sorted(STALE_KINDS) + ['internal']}")
    conn = get_production()
    try:
        if body.order_ids is not None and not body.order_ids:
            return {"ok": True, "closed": 0, "written_off": 0.0, "by_kind": {}, "nothing_to_close": []}
        closed, written, by_kind = 0, 0.0, {}
        if want_internal:
            # Внутренние строки (резерв, наценка): без получателя денег, без факта.
            # Причина internal — откат статуса заказа их не переоткрывает.
            cov = coverage(conn)
            irows = [r for r in _internal_open_rows(conn)
                     if (r["paid"] or 0) <= 0.01 and cov.get(r["id"], {}).get("covered", 0.0) <= 0.01
                     and (body.order_ids is None or r["order_id"] in set(body.order_ids))
                     and (body.only_ids is None or r["id"] in set(body.only_ids))]
            before = _close_rows(conn, [r["id"] for r in irows], "internal")
            for r in irows:
                audit(conn, "creditor", r["id"], "close",
                      f"Закрыто как внутренняя строка сметы (без получателя): «{r['name']}» {(r['total'] or 0):g} ₽",
                      before_row=before.get(r["id"]))
            closed += len(irows); written = round(written + sum(r["total"] or 0 for r in irows), 2)
            by_kind["internal"] = {"closed": len(irows), "written_off": round(sum(r["total"] or 0 for r in irows), 2)}
            if not kinds:
                conn.commit()
                return {"ok": True, "closed": closed, "written_off": written, "by_kind": by_kind, "nothing_to_close": []}
        targets = []   # (order_row, reason, label)
        seen = set()
        for kind in kinds:
            cond, reason, label = STALE_KINDS[kind]
            sql = f"""SELECT DISTINCT o.id, o.number, o.title FROM orders o
                        JOIN creditors c ON c.order_id = o.id
                       WHERE {cond} AND c.status IN ('open','partial')
                         AND (c.kind IS NULL OR c.kind != 'fixed')"""
            params: list = []
            if body.order_ids is not None:
                holes = ",".join("?" * len(body.order_ids))
                sql += f" AND o.id IN ({holes})"; params = list(body.order_ids)
            for r in conn.execute(sql, params).fetchall():
                if r["id"] not in seen:
                    seen.add(r["id"]); targets.append((r, reason, label))
        empty = []
        if body.order_ids is not None:
            skipped = [i for i in body.order_ids if i not in seen]
            if skipped:
                # «Заказ подходит, но закрывать уже нечего» — это НЕ ошибка выбора:
                # повторный клик плашки (или несвежий экран) обязан быть no-op,
                # иначе успешное закрытие выглядит как сбой данных.
                holes = ",".join("?" * len(skipped))
                fits = " OR ".join(f"({STALE_KINDS[k][0]})" for k in kinds)
                empty = [r["id"] for r in conn.execute(
                    f"SELECT o.id FROM orders o WHERE o.id IN ({holes}) AND ({fits})", skipped).fetchall()]
                bad_ids = [i for i in skipped if i not in set(empty)]
                if bad_ids:
                    # Всё или ничего: частичное списание по «хорошей» половине списка
                    # оставило бы Юру гадать, что именно прошло.
                    holes = ",".join("?" * len(bad_ids))
                    bad = [dict(r) for r in conn.execute(
                        f"SELECT id, number, title, status, archived FROM orders WHERE id IN ({holes})", bad_ids).fetchall()]
                    raise HTTPException(status_code=400, detail={
                        "error": "Заказ не подходит под выбранный вид закрытия",
                        "skipped": bad, "unknown": [i for i in bad_ids if i not in {b["id"] for b in bad}],
                    })
        for o, reason, label in targets:
            res = close_for_order(conn, o["id"], force=True, only_ids=body.only_ids, reason=reason)
            for it in res.get("items", []):
                audit(conn, "creditor", it["id"], "close",
                      f"Закрыто по {label} заказу {o['number']}: «{it['name']}» "
                      f"план {it['plan']:g} ₽, факт {it['fact']:g} ₽, списано {it['debt']:g} ₽",
                      before_row=res.get("before_rows", {}).get(it["id"]))
            closed += res.get("closed", 0); written += res.get("written_off", 0.0)
            bk = by_kind.setdefault(reason, {"closed": 0, "written_off": 0.0})
            bk["closed"] += res.get("closed", 0); bk["written_off"] = round(bk["written_off"] + res.get("written_off", 0.0), 2)
        conn.commit()
        return {"ok": True, "closed": closed, "written_off": round(written, 2), "by_kind": by_kind,
                # заказы из списка, где закрывать было нечего (уже закрыто) — не ошибка
                "nothing_to_close": empty}
    finally:
        conn.close()


class CloseIdsIn(BaseModel):
    ids: List[str]
    reason: str = "manual"      # manual — списать прикидку; recognized — работа принята, долг стоит


class ClosePreviewIn(BaseModel):
    ids: List[str]
    reason: str = "manual"      # любая из obligations.CLOSE_REASONS


@router.post("/creditors/close-preview")
def close_preview(body: ClosePreviewIn):
    """Как изменится сальдо подрядчиков, если закрыть эти строки с этой причиной.
    Ничего не пишет (obligations.ledger_impact). Окно подтверждения обязано
    показать это до кнопки — ТЗ 03.09.2026."""
    from obligations import CLOSE_REASONS, ledger_impact
    if body.reason not in CLOSE_REASONS:
        raise HTTPException(status_code=400, detail=f"reason: одно из {CLOSE_REASONS}")
    conn = get_production()
    try:
        return ledger_impact(conn, body.ids, body.reason)
    finally:
        conn.close()


@router.post("/creditors/close")
def close_creditors(body: CloseIdsIn):
    """«Закрыть выбранные» — вручную. Всё или ничего.
    manual — прикидка не ждёт денег (лицевой счёт начислит только покрытое);
    recognized — работа принята, долг стоит (начисление полной суммой)."""
    from obligations import close_manual
    if body.reason not in ("manual", "recognized"):
        raise HTTPException(status_code=400, detail="reason: 'manual' или 'recognized' — остальные ставят статусные переходы")
    conn = get_production()
    try:
        try:
            res = close_manual(conn, body.ids, reason=body.reason)
        except ValueError as e:
            bad = e.args[0]
            code = "unbound_creditor" if any("не привязано" in (b.get("why") or "") for b in bad) else "not_closable"
            raise HTTPException(status_code=409, detail={"code": code, "items": bad,
                                                         "message": "Часть строк закрыть нельзя — ничего не закрыто"})
        how = "признано долгом" if body.reason == "recognized" else "закрыто вручную"
        for it in res["items"]:
            audit(conn, "creditor", it["id"], "close",
                  f"{how[0].upper()}{how[1:]}: «{it['name']}» план {it['plan']:g} ₽, факт {it['fact']:g} ₽"
                  + (f", списано {it['debt']:g} ₽" if body.reason == "manual" else ""),
                  before_row=res["before_rows"].get(it["id"]))
        conn.commit()
        return {"ok": True, "closed": res["closed"], "written_off": res["written_off"], "reason": body.reason}
    finally:
        conn.close()


@router.post("/creditors/close-completed")
def close_completed_obligations(body: Optional[CloseCompletedIn] = None):
    """Закрыть расчёты по завершённым заказам (плашка на экране обязательств).
    С 26.08.2026 — тонкая обёртка над close-stale kinds=['completed']."""
    body = body or CloseCompletedIn()
    return close_stale_obligations(CloseStaleIn(kinds=["completed"], order_ids=body.order_ids, only_ids=body.only_ids))


@router.post("/creditors", status_code=201)
def create_creditor(body: CreditorIn):
    from obligations import is_placeholder
    if is_placeholder(body.name):
        # «Позиция», «Прочее: Сварка» — ярлык плана, не контрагент (ТЗ 03.09.2026, п.9)
        raise HTTPException(status_code=400,
                            detail=f"«{body.name}» — не имя контрагента. Укажи, кому должны: мастеру, поставщику, компании")
    conn = get_production()
    try:
        cid = str(uuid.uuid4())
        conn.execute(
            """INSERT INTO creditors (id, name, total, paid, description, order_id, due_date, estimate_item_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (cid, body.name, body.total, body.paid,
             body.description, body.order_id, body.due_date, body.estimate_item_id),
        )
        audit(conn, "creditor", cid, "create",
              f"Обязательство «{body.name}»: {body.total:g} ₽")
        conn.commit()
        row = dict(conn.execute(
            """SELECT c.*, ei.title AS estimate_item_title
               FROM creditors c LEFT JOIN estimate_items ei ON ei.id = c.estimate_item_id
               WHERE c.id = ?""", (cid,)
        ).fetchone())
        row["debt"] = round(row["total"] - row["paid"], 2)
        return row
    finally:
        conn.close()


class LinkTxIn(BaseModel):
    source: Literal["bank", "zen"]
    tx_id: str
    amount: Optional[float] = None   # какая часть операции; None — вся ещё свободная сумма
    same_payment: Optional[bool] = None   # «Оплачено» уже отмечено руками: та же это оплата или новая


class UnlinkTxIn(BaseModel):
    source: Literal["bank", "zen"]
    tx_id: str


def _creditor_answer(conn, creditor_id: str, status: str) -> dict:
    from creditor_payments import linked_txs
    row = dict(conn.execute("SELECT * FROM creditors WHERE id = ?", (creditor_id,)).fetchone())
    return {**row, "debt": round(row["total"] - row["paid"], 2), "result": status,
            "linked_txs": linked_txs(conn).get(creditor_id, [])}


@router.post("/creditors/{creditor_id}/link-tx")
def link_creditor_tx(creditor_id: str, body: LinkTxIn):
    """Оплатить обязательство операцией: сумму к `paid` прибавляет сервер, повтор ничего не меняет."""
    import creditor_payments
    conn = get_production()
    try:
        conn.execute("BEGIN IMMEDIATE")
        status = creditor_payments.link(conn, creditor_id, body.source, body.tx_id, body.amount, body.same_payment)
        conn.commit()
        return _creditor_answer(conn, creditor_id, status)
    finally:
        conn.close()


@router.post("/creditors/{creditor_id}/unlink-tx")
def unlink_creditor_tx(creditor_id: str, body: UnlinkTxIn):
    """Отвязать операцию: `paid` уменьшается на неё, закрытое оплатой снова открыто."""
    import creditor_payments
    conn = get_production()
    try:
        conn.execute("BEGIN IMMEDIATE")
        status = creditor_payments.unlink(conn, creditor_id, body.source, body.tx_id)
        conn.commit()
        return _creditor_answer(conn, creditor_id, status)
    finally:
        conn.close()


@router.patch("/creditors/{creditor_id}")
def update_creditor(creditor_id: str, body: CreditorPatch):
    """Правка полей. Ссылка на операцию здесь — для прежних клиентов: она идёт через
    link-tx / unlink-tx, а присланный рядом `paid` не учитывается — сумму считает сервер."""
    import creditor_payments
    data = body.model_dump(exclude_unset=True)
    conn = get_production()
    try:
        if data.keys() & set(creditor_payments.COL.values()):
            conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM creditors WHERE id = ?", (creditor_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Not found")
        relinked = False
        for source, col in creditor_payments.COL.items():
            if col not in data:
                continue
            new, old = data.pop(col) or None, row[col]
            if str(new or "") == str(old or ""):
                continue
            if new:
                creditor_payments.link(conn, creditor_id, source, new)
            else:
                creditor_payments.unlink(conn, creditor_id, source, old)
            relinked = True
        if relinked:
            data.pop("paid", None)
        # exclude_unset (а не exclude_none): явный null должен ДОХОДИТЬ до UPDATE —
        # «Отвязать» шлёт {finance_tx_id: null}, и exclude_none молча съедал отвязку.
        # Не присланные поля по-прежнему не трогаются (паттерн update_receivable).
        fields, params = [], []
        for field, val in data.items():
            fields.append(f"{field} = ?")
            params.append(val)
        if not fields:
            conn.commit()
            row = dict(conn.execute("SELECT * FROM creditors WHERE id = ?", (creditor_id,)).fetchone())
            return {**row, "debt": round(row["total"] - row["paid"], 2)}
        from obligations import CLOSE_REASONS
        if body.closed_reason is not None and body.closed_reason not in CLOSE_REASONS:
            raise HTTPException(status_code=400, detail=f"closed_reason: одно из {CLOSE_REASONS}")
        params.append(creditor_id)
        conn.execute(f"UPDATE creditors SET {', '.join(fields)} WHERE id = ?", params)
        # Закрытие руками — с причиной: по ней откат переоткрывает только своё.
        if body.status == "closed" and row["status"] != "closed":
            conn.execute("""UPDATE creditors SET closed_at = datetime('now'),
                                     closed_reason = COALESCE(?, closed_reason, 'manual') WHERE id = ?""",
                         (body.closed_reason, creditor_id))
        elif body.status in ("open", "partial"):
            conn.execute("UPDATE creditors SET closed_at = NULL, closed_reason = NULL WHERE id = ?", (creditor_id,))
        elif body.status is None and {"paid", "total"} & data.keys():
            now = conn.execute("SELECT paid, total FROM creditors WHERE id = ?", (creditor_id,)).fetchone()
            creditor_payments.reopen_if_unpaid(conn, row, now["paid"] or 0, now["total"] or 0)
        # Полностью погашенное не остаётся открытым: иначе строка висит в «Мы должны»
        # с нулевым остатком и в долге подрядчика. Порог 0.01 — деньги в REAL (Б3).
        conn.execute("""
            UPDATE creditors SET status = 'closed', closed_at = datetime('now'),
                                 closed_reason = COALESCE(closed_reason, 'paid_in_full')
             WHERE id = ? AND status = 'open' AND COALESCE(total,0) > 0
               AND COALESCE(paid,0) >= COALESCE(total,0) - 0.01""", (creditor_id,))
        audit(conn, "creditor", creditor_id, "update",
              f"Обязательство «{row['name']}»: {', '.join(sorted(body.model_dump(exclude_unset=True)))}",
              before_row=row)
        conn.commit()
        row = dict(conn.execute("SELECT * FROM creditors WHERE id = ?", (creditor_id,)).fetchone())
        row["debt"] = round(row["total"] - row["paid"], 2)
        return row
    finally:
        conn.close()


@router.delete("/creditors/{creditor_id}")
def delete_creditor(creditor_id: str):
    conn = get_production()
    try:
        row = conn.execute("SELECT * FROM creditors WHERE id = ?", (creditor_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Not found")
        # Обязательство, по которому прошли деньги, не удаляется никогда (CLAUDE.md):
        # на нём держится факт себестоимости. Признак — тот же, что в unapprove.
        from obligations import coverage
        cov = coverage(conn, [row["order_id"]]).get(creditor_id, {}) if row["order_id"] else {}
        paid, covered = round(row["paid"] or 0, 2), round(cov.get("covered", 0.0), 2)
        if paid > 0.01 or covered > 0.01:
            raise HTTPException(status_code=409, detail={
                "code": "creditor_has_money", "paid": paid, "covered": covered,
                "message": f"По обязательству «{row['name']}» прошли деньги (оплачено {paid:g} ₽, "
                           f"покрыто расходами {covered:g} ₽) — закрой, а не удаляй"})
        conn.execute("DELETE FROM creditors WHERE id = ?", (creditor_id,))
        conn.execute("DELETE FROM creditor_payments WHERE creditor_id = ?", (creditor_id,))
        if row["kind"] == "fixed" and row["fixed_id"]:
            # Удалили начисление месяца — это решение, календарь его не возвращает
            conn.execute("""INSERT OR REPLACE INTO fixed_accrual_marks (fixed_id, period, kind)
                            VALUES (?, ?, 'skipped')""", (row["fixed_id"], row["period"]))
        audit(conn, "creditor", creditor_id, "delete",
              f"Удалено обязательство «{row['name']}» ({row['total']:g} ₽, оплачено {row['paid']:g})",
              before_row=row)
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


# ── Постоянные обязательства (шаблоны + месячные экземпляры в creditors) ─────

class FixedObligationIn(BaseModel):
    name: str
    amount: float
    pay_day: Optional[int] = None
    note: Optional[str] = None
    master_id: Optional[str] = None   # кому платится: начисляется в лицевой счёт мастера


class FixedObligationPatch(BaseModel):
    name: Optional[str] = None
    amount: Optional[float] = None
    pay_day: Optional[int] = None
    note: Optional[str] = None
    active: Optional[int] = None
    master_id: Optional[str] = None   # null = отвязать (накладные, в ленту мастера не идёт)


def _check_master(conn, master_id: Optional[str]):
    if master_id and not conn.execute("SELECT 1 FROM masters WHERE id = ?", (master_id,)).fetchone():
        raise HTTPException(status_code=400, detail="master_id: подрядчик не найден")


def _current_month() -> str:
    from datetime import date
    return date.today().strftime("%Y-%m")


def _months(start: str, end: str) -> List[str]:
    y, m = int(start[:4]), int(start[5:7])
    out = []
    while f"{y:04d}-{m:02d}" <= end:
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def _mark_by_hand(conn, t: dict) -> None:
    """Запомнить месяцы шаблона, начисленные мастеру руками в лицевом счёте.

    Месяц — из текста («Аренда мастерской — 2026-11»), нет — из даты проводки. Проводка вне
    заказов и обязательств: названо имя шаблона либо совпала сумма и главное слово имени («аренда
    за ноябрь»). Сумма меньше шаблона — месяц всё равно внесён (так договорились); не месяц только «доплата».
    Запись, а не вывод на лету: сменят сумму или мастера шаблона — старый месяц не задвоится."""
    import re as _re
    # Проводку удалили — месяц снова свободен
    conn.execute("""DELETE FROM fixed_accrual_marks WHERE fixed_id = ? AND kind = 'manual'
                       AND NOT EXISTS (SELECT 1 FROM master_ledger l WHERE l.id = ledger_id)""", (t["id"],))
    if not t["master_id"]:
        return
    name = (t["name"] or "").casefold().strip()
    stems = [w[:5] for w in _re.findall(r"\w{5,}", name)]
    found: dict = {}
    for r in conn.execute("""SELECT id, amount, happened_at, note FROM master_ledger
                              WHERE master_id = ? AND kind = 'accrual' AND creditor_id IS NULL AND order_id IS NULL""",
                          (t["master_id"],)):
        note = (r["note"] or "").casefold()
        same_sum = abs((r["amount"] or 0) - (t["amount"] or 0)) < 0.01
        if "доплат" in note:
            continue
        if not ((name and name in note) or (same_sum and any(s in note for s in stems))):
            continue
        named = _re.search(r"\b\d{4}-(?:0[1-9]|1[0-2])\b", note)
        was = found.get(period := named.group(0) if named else (r["happened_at"] or "")[:7], (0, None))
        found[period] = (round(was[0] + (r["amount"] or 0), 2), r["id"])
    for period, (amount, lid) in found.items():
        conn.execute("""INSERT OR IGNORE INTO fixed_accrual_marks (fixed_id, period, kind, amount, ledger_id)
                        VALUES (?, ?, 'manual', ?, ?)""", (t["id"], period, amount, lid))


def _accrue_fixed(conn, upto: Optional[str] = None) -> int:
    """Начислить постоянные расходы ПО КАЛЕНДАРЮ: каждый месяц от начала шаблона до upto
    (не дальше текущего), кроме уже начисленных — строкой или руками — и удалённых. Без commit.

    Начало — месяц создания шаблона, после выключения — месяц включения (accrue_from). Учёт
    уже начат позже (первая строка или ручная проводка) — месяцы до него задним числом не
    начисляем: долга, которого никто не вёл, программа не придумывает."""
    end = min(upto or _current_month(), _current_month())
    made = 0
    for t in [dict(r) for r in conn.execute("SELECT * FROM fixed_obligations WHERE active = 1").fetchall()]:
        have = {r[0] for r in conn.execute("SELECT period FROM creditors WHERE fixed_id = ?", (t["id"],))}
        _mark_by_hand(conn, t)
        have |= {r[0] for r in conn.execute("SELECT period FROM fixed_accrual_marks WHERE fixed_id = ?", (t["id"],))}
        start = max((t["created_at"] or _current_month())[:7], t["accrue_from"] or "", min(have, default=""))
        day = min(max(int(t["pay_day"] or 1), 1), 28)
        for period in _months(start, end):
            if period in have:
                continue
            cid = str(uuid.uuid4())
            conn.execute(
                """INSERT INTO creditors (id, name, total, paid, description, due_date,
                                          status, kind, period, fixed_id)
                   VALUES (?, ?, ?, 0, ?, ?, 'open', 'fixed', ?, ?)""",
                (cid, t["name"], t["amount"], t["note"], f"{period}-{day:02d}", period, t["id"]))
            audit(conn, "creditor", cid, "create", f"Начислено «{t['name']}» за {period}: {t['amount']:g} ₽")
            made += 1
    return made


@router.post("/fixed-obligations/accrue")
def accrue_fixed_obligations():
    """Начислить всё, что подошло по календарю. Повтор безопасен."""
    conn = get_production()
    try:
        conn.execute("BEGIN IMMEDIATE")
        made = _accrue_fixed(conn)
        conn.commit()
        return {"ok": True, "created": made}
    finally:
        conn.close()


@router.get("/fixed-obligations")
def list_fixed_obligations(month: Optional[str] = None):
    """Шаблоны постоянных расходов + состояние оплаты за месяц.

    Какой месяц открыт, на долг не влияет: здесь лишь догоняется календарь (_accrue_fixed) —
    месяц до начала шаблона и будущий ничего не создают, пропущенные начисляются, внесённые
    руками не повторяются. Гасятся строки обычной механикой (link-tx, PATCH /creditors/{id})."""
    month = month or _current_month()
    import re as _re
    if not _re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month):
        raise HTTPException(status_code=400, detail="month должен быть в формате YYYY-MM")
    conn = get_production()
    try:
        templates = [dict(r) for r in conn.execute(
            """SELECT fo.*, m.name AS master_name
                 FROM fixed_obligations fo LEFT JOIN masters m ON m.id = fo.master_id
                ORDER BY COALESCE(fo.pay_day, 99), fo.name"""
        ).fetchall()]

        conn.execute("BEGIN IMMEDIATE")
        _accrue_fixed(conn, month)
        conn.commit()

        from creditor_payments import linked_txs
        txs = linked_txs(conn)
        items = []
        for t in templates:
            inst = conn.execute(
                "SELECT id, total, paid, status, due_date, finance_tx_id, zenmoney_tx_id "
                "FROM creditors WHERE fixed_id = ? AND period = ?",
                (t["id"], month),
            ).fetchone()
            row = {**t, "creditor_id": None, "month_total": None, "paid": 0.0,
                   "debt": None, "status": None, "due_date": None,
                   "finance_tx_id": None, "zenmoney_tx_id": None, "linked_txs": [],
                   # своей строки у месяца нет: внесён проводкой лицевого счёта либо начисление удалили
                   "accrued_by_hand": None, "skipped": False}
            mark = None if inst else conn.execute(
                "SELECT kind, amount FROM fixed_accrual_marks WHERE fixed_id = ? AND period = ?", (t["id"], month)).fetchone()
            if mark:
                row.update(accrued_by_hand=mark["amount"], skipped=mark["kind"] == "skipped")
            if inst:
                row.update({
                    "creditor_id": inst["id"],
                    "month_total": inst["total"],
                    "paid": inst["paid"],
                    "debt": round(inst["total"] - inst["paid"], 2),
                    "status": inst["status"],
                    "due_date": inst["due_date"],
                    "finance_tx_id": inst["finance_tx_id"],
                    "zenmoney_tx_id": inst["zenmoney_tx_id"],
                    "linked_txs": txs.get(inst["id"], []),
                })
            items.append(row)

        act = [i for i in items if i["creditor_id"]]
        plan_month = sum(i["month_total"] or 0 for i in act)
        paid_month = sum(i["paid"] or 0 for i in act)
        return {
            "month": month,
            "items": items,
            "totals": {
                "plan_month": round(plan_month, 2),
                "paid_month": round(paid_month, 2),
                "debt_month": round(plan_month - paid_month, 2),
            },
        }
    finally:
        conn.close()


@router.post("/fixed-obligations", status_code=201)
def create_fixed_obligation(body: FixedObligationIn):
    conn = get_production()
    try:
        fid = str(uuid.uuid4())
        _check_master(conn, body.master_id)
        conn.execute(
            "INSERT INTO fixed_obligations (id, name, amount, pay_day, note, master_id) VALUES (?, ?, ?, ?, ?, ?)",
            (fid, body.name, body.amount, body.pay_day, body.note, body.master_id),
        )
        conn.commit()
        return dict(conn.execute("SELECT * FROM fixed_obligations WHERE id = ?", (fid,)).fetchone())
    finally:
        conn.close()


@router.patch("/fixed-obligations/{fixed_id}")
def update_fixed_obligation(fixed_id: str, body: FixedObligationPatch):
    conn = get_production()
    try:
        conn.execute("BEGIN IMMEDIATE")
        old = conn.execute("SELECT * FROM fixed_obligations WHERE id = ?", (fixed_id,)).fetchone()
        if not old:
            raise HTTPException(status_code=404, detail="Not found")
        # Прошедшие месяцы начисляются по прежним условиям — до правки суммы или выключения.
        _accrue_fixed(conn)
        fields, params = [], []
        for field, val in body.model_dump(exclude_unset=True).items():   # null очищает поле
            fields.append(f"{field} = ?")
            params.append(val)
        if fields:
            _check_master(conn, body.master_id)
            if body.active and not old["active"]:
                fields.append("accrue_from = ?")      # за время простоя долга не было
                params.append(_current_month())
            params.append(fixed_id)
            conn.execute(f"UPDATE fixed_obligations SET {', '.join(fields)} WHERE id = ?", params)
        conn.commit()
        return dict(conn.execute("SELECT * FROM fixed_obligations WHERE id = ?", (fixed_id,)).fetchone())
    finally:
        conn.close()


@router.delete("/fixed-obligations/{fixed_id}")
def delete_fixed_obligation(fixed_id: str):
    """Удаляет шаблон; прошлые месячные экземпляры (история оплат) остаются."""
    conn = get_production()
    try:
        if not conn.execute("SELECT id FROM fixed_obligations WHERE id = ?", (fixed_id,)).fetchone():
            raise HTTPException(status_code=404, detail="Not found")
        conn.execute("DELETE FROM fixed_obligations WHERE id = ?", (fixed_id,))
        # Неоплаченный экземпляр ТЕКУЩЕГО месяца убираем, чтобы не висел мусор
        conn.execute(
            "DELETE FROM creditors WHERE fixed_id = ? AND period = ? AND paid = 0",
            (fixed_id, _current_month()),
        )
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


# ── Suggest helpers ──────────────────────────────────────────────────────────

def _name_score(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    a_words = set(a.lower().split())
    b_words = set(b.lower().split())
    union = a_words | b_words
    if not union:
        return 0.0
    return len(a_words & b_words) / len(union)


def _amount_score(a: float, b: float) -> float:
    denom = max(a, b)
    if denom == 0:
        return 0.0
    return max(0.0, 1.0 - abs(a - b) / denom)


@router.get("/transactions/suggest")
def suggest_transactions(name: str = "", amount: float = 0, direction: str = "out", limit: int = Query(10, le=50)):
    """Suggest finance transactions for linking."""
    conn = get_finance()
    try:
        rows = conn.execute(
            "SELECT * FROM transactions WHERE direction = ? ORDER BY date DESC LIMIT 500",
            (direction,),
        ).fetchall()
        scored = []
        for r in rows:
            tx = dict(r)
            label = (tx.get("counterparty") or "") + " " + (tx.get("purpose") or "")
            ns = _name_score(name, label)
            as_ = _amount_score(amount, tx.get("amount") or 0)
            score = 0.6 * ns + 0.4 * as_
            tx["score"] = round(score, 3)
            scored.append(tx)
        scored.sort(key=lambda x: x["score"], reverse=True)
        return scored[:limit]
    finally:
        conn.close()


@router.get("/creditors/suggest")
def suggest_creditors(counterparty: str = "", amount: float = 0, limit: int = Query(10, le=50)):
    """Suggest creditors for linking to a finance transaction."""
    conn = get_production()
    try:
        rows = conn.execute(
            "SELECT * FROM creditors WHERE status = 'open' ORDER BY created_at DESC LIMIT 200"
        ).fetchall()
        scored = []
        for r in rows:
            c = dict(r)
            ns = _name_score(counterparty, c.get("name") or "")
            as_ = _amount_score(amount, c.get("total") or 0)
            score = 0.6 * ns + 0.4 * as_
            c["score"] = round(score, 3)
            c["debt"] = round(c["total"] - c["paid"], 2)
            scored.append(c)
        scored.sort(key=lambda x: x["score"], reverse=True)
        return scored[:limit]
    finally:
        conn.close()


# ── Receivables (кто должен нам — из вики финагента) ─────────────────────────

class ReceivableCreate(BaseModel):
    client: str
    inn: Optional[str] = None
    invoice_num: Optional[str] = None
    invoice_date: Optional[str] = None
    amount: float
    paid: float = 0
    note: Optional[str] = None


class ReceivablePatch(BaseModel):
    paid: Optional[float] = None
    note: Optional[str] = None
    finance_tx_id: Optional[str] = None


@router.get("/receivables")
def get_receivables():
    try:
        conn = get_finance()
        try:
            rows = conn.execute(
                "SELECT * FROM receivables ORDER BY invoice_date DESC"
            ).fetchall()
            # Заглушённые счета: свои (snoozes, по id) и фин-агента (alert_snooze, по
            # номеру счёта). Из open_items и total_debt уходят, остаются в snoozed[].
            snz, snz_err = {}, None
            try:
                prod = get_production()
                try:
                    snz = _active_snoozes(prod, "receivable")
                finally:
                    prod.close()
            except Exception as e:
                snz_err = f"свои заглушки не прочитаны (production.db): {e}"
            fin_snz, fin_err = _fin_snoozes()
            snooze_error = snz_err or fin_err
            items = []
            for r in rows:
                row = dict(r)
                row["debt"] = round(row["amount"] - (row["paid"] or 0), 2)
                row["snoozed"] = snz.get(str(row["id"])) or fin_snz.get(row.get("invoice_num") or "")
                items.append(row)
            open_items = [r for r in items if r["debt"] > 0 and not r["snoozed"]]
            snoozed = [r for r in items if r["debt"] > 0 and r["snoozed"]]
            dup_error = _mark_receivable_duplicates(open_items)
            return {
                "items": items,
                "open_items": open_items,
                "snoozed": snoozed,
                "total_debt": round(sum(r["debt"] for r in open_items), 2),
                "total_amount": round(sum(r["amount"] for r in items), 2),
                # «дублей нет» и «проверка не отработала» — разные вещи
                # (code_rules 05.08.2026): фронт обязан показать деградацию.
                "duplicates_checked": dup_error is None,
                "duplicates_error": dup_error,
                # То же про заглушки: не прочитали — счёт вернулся в актуальные
                # и в total_debt, и молча это выглядит как «долг воскрес».
                "snoozes_checked": snooze_error is None,
                "snoozes_error": snooze_error,
            }
        finally:
            conn.close()
    except Exception as e:
        # Полный отказ: флаги проверок ставим ЯВНО в False. Отсутствие ключа
        # (undefined во фронте) не равно false — плашки деградации молчали бы, и
        # пустой экран читался бы как «счетов нет» (code_rules 05.08.2026).
        return {"items": [], "open_items": [], "snoozed": [], "total_debt": 0, "total_amount": 0,
                "duplicates_checked": False, "snoozes_checked": False, "error": str(e)}


def _mark_receivable_duplicates(open_items: list) -> Optional[str]:
    """Пометить счета, которые похожи на долг уже заведённого заказа.

    Возвращает None при удачной проверке и текст ошибки при сбое доступа к
    production.db: молчаливый выход рисовал экран как «дублей нет», хотя проверка
    не отрабатывала вовсе (code_rules 05.08.2026).

    Счета из вики (finance.db) и дебиторка по заказам — два разных учёта одних
    и тех же денег: «Винзавод/ЛОРО/Мирра» и «Ануш ORD-015» это те же клиенты,
    что в заказах, и в сумме «нам должны» они считались дважды. Данные не правим —
    показываем совпадение, разносить решает Юра.

    Совпадение: номер заказа в номере счёта, либо клиент похож на заказчика
    (masters._norm_name — тот же нестрогий матч, что в картотеке) при близкой сумме."""
    from routers.masters import _norm_name
    try:
        prod = get_production()
    except Exception as e:
        return f"production.db недоступна: {e}"
    try:
        orders = [dict(r) for r in prod.execute("""
            SELECT o.id, o.number, o.title, o.price_plan,
                   c.name AS customer_name,
                   COALESCE((SELECT SUM(p.amount) FROM payments p WHERE p.order_id = o.id), 0) AS paid
              FROM orders o LEFT JOIN customers c ON c.id = o.customer_id
             WHERE o.archived = 0 AND o.status NOT IN ('cancelled')""").fetchall()]
    except Exception as e:
        return f"не удалось прочитать заказы: {e}"
    finally:
        prod.close()
    for r in open_items:
        inv = (r.get("invoice_num") or "").upper()
        client = _norm_name(r.get("client"))
        for o in orders:
            debt = round((o["price_plan"] or 0) - (o["paid"] or 0), 2)
            by_number = bool(o["number"]) and o["number"].upper() in inv
            by_client = bool(client) and client == _norm_name(o["customer_name"]) and abs(debt - r["debt"]) < 1
            if by_number or by_client:
                r["duplicate_of"] = {"order_id": o["id"], "number": o["number"],
                                     "title": o["title"], "debt": debt,
                                     "match": "number" if by_number else "client"}
                break


@router.post("/receivables")
def create_receivable(body: ReceivableCreate):
    try:
        conn = get_finance()
        try:
            cur = conn.execute(
                """INSERT INTO receivables (client, inn, invoice_num, invoice_date, amount, paid, note, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now'))""",
                (body.client, body.inn, body.invoice_num, body.invoice_date,
                 body.amount, body.paid, body.note),
            )
            conn.commit()
            row = dict(conn.execute("SELECT * FROM receivables WHERE id = ?", (cur.lastrowid,)).fetchone())
            row["debt"] = round(row["amount"] - (row["paid"] or 0), 2)
            return row
        finally:
            conn.close()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.patch("/receivables/{rec_id}")
def update_receivable(rec_id: int, body: ReceivablePatch):
    try:
        conn = get_finance()
        try:
            row = conn.execute("SELECT * FROM receivables WHERE id = ?", (rec_id,)).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Not found")
            fields, params = [], []
            # model_fields_set для всех трёх полей: присланный null очищает
            # (снять оплату, стереть заметку, отвязать транзакцию)
            for f in ("paid", "note", "finance_tx_id"):
                if f in body.model_fields_set:
                    fields.append(f"{f} = ?"); params.append(getattr(body, f))
            if fields:
                params.append(rec_id)
                conn.execute(f"UPDATE receivables SET {', '.join(fields)} WHERE id = ?", params)
                conn.commit()
            row = dict(conn.execute("SELECT * FROM receivables WHERE id = ?", (rec_id,)).fetchone())
            row["debt"] = round(row["amount"] - (row["paid"] or 0), 2)
            return row
        finally:
            conn.close()
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

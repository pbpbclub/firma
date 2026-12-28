"""Переводы между своими счетами, пришедшие ДВУМЯ одиночными строками (12.12.2026).

ZenMoney склеивает перевод в одну строку (income>0 AND outcome>0) не всегда: если
банки прислали ноги порознь, в ленте лежит «ушло 10 000 с Mass» и «пришло 10 000 на
Платёжный счёт» — трата и приход, которые бизнес-разноска принимает за деньги дела.

Два механизма, оба без записи в zenmoney.db:
- **Автопара на чтении** (`detect`): ноги сверяются по реестру счетов и признакам
  банка. 🔒 Одной суммы мало. Пара — только если ВСЁ сошлось:
    · обе ноги одиночные, живые, на ДОМАШНИХ счетах реестра (`zm_account_meta`,
      без страны) с известной ОДНОЙ валютой; счета РАЗНЫЕ;
    · противоположные направления, сумма до копейки;
    · у обеих ног нет постороннего получателя (payee пуст или «себе» по
      `payee_rules.entity_type='self'`), хотя бы у одной — явный признак «себе»
      в payee или comment;
    · дата та же; сутки разницы — только если признак «себе» стоит у ОБЕИХ ног;
    · пара взаимно единственная: у каждой ноги ровно один кандидат. Иначе —
      `ambiguous`, не склеиваем и не прячем.
  Строки с записью Фирмы (расход, платёж, проводка, «чужие деньги»…) в автопару не
  идут — запись главнее догадки.
- **Ручное подтверждение одиночной строки** (`zm_self_transfer`, PK = tx_id): Юра
  сказал «это мой перевод», а пары нет — пару не выдумываем, `pair_tx_id` только
  если её назвали. Аудит — `audit_log` сущностью `zm_self_transfer`.

Подтверждённое и автопара: из очереди бизнес-разноски (`expenses/inbox` zen) уходят,
в выписке `own_transfer=true` + `self_transfer{status}`, в alloc_map — `self_transfer`.
"""
from __future__ import annotations

from datetime import date as _date
from typing import Iterable, Optional

from db import get_production, get_zenmoney

EPS = 0.005


def _g(row, key):
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return None


def load_confirmed(conn=None) -> dict[str, dict]:
    """{tx_id: строка подтверждения}. Нет таблицы (миграция не доехала) — пусто."""
    own = conn is None
    conn = conn or get_production()
    try:
        if not conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='zm_self_transfer'").fetchone():
            return {}
        rows = [dict(r) for r in conn.execute("SELECT * FROM zm_self_transfer").fetchall()]
        out = {str(r["tx_id"]): r for r in rows}
        # Названная пара — та же запись с другой стороны: вторая нога подтверждена
        # симметрично, иначе она остаётся в разноске отдельной деньгой.
        for r in rows:
            p = r.get("pair_tx_id")
            if p and str(p) not in out:
                out[str(p)] = {**r, "tx_id": str(p), "pair_tx_id": str(r["tx_id"])}
        return out
    finally:
        if own:
            conn.close()


def home_leg(row, scope) -> Optional[dict]:
    """Одиночная нога на домашнем счёте реестра: {side, account, currency, amount}.
    Перевод (две ноги), неизвестный/неоднозначный/заграничный счёт — None."""
    inc, out = float(_g(row, "income") or 0), float(_g(row, "outcome") or 0)
    if (inc > 0) == (out > 0):
        return None
    side = "income" if inc > 0 else "outcome"
    title = _g(row, f"{side}_account")
    acc = scope.account_of(title)
    if acc is None or acc.region is not None or not acc.configured:
        return None
    return {"side": side, "account": title, "currency": acc.currency, "amount": inc or out}


def _self_marked(row, self_pats) -> bool:
    from alloc_map import is_self
    return is_self(_g(row, "payee"), self_pats) or is_self(_g(row, "comment"), self_pats)


def _clean_payee(row, self_pats) -> bool:
    from alloc_map import is_self
    p = (_g(row, "payee") or "").strip()
    return not p or is_self(p, self_pats)


def detect(rows: Iterable, scope, self_pats, exclude: Optional[set] = None) -> dict:
    """Автопары и неоднозначности среди переданных строк.

    → {"pairs": {tx_id: {pair_id, basis}}, "ambiguous": {tx_id: [кандидаты]}}"""
    exclude = exclude or set()
    legs = []
    for r in rows:
        if _g(r, "deleted"):
            continue
        rid = str(_g(r, "id"))
        if rid in exclude:
            continue
        leg = home_leg(r, scope)
        if not leg or not _clean_payee(r, self_pats):
            continue
        try:
            d = _date.fromisoformat(str(_g(r, "date"))[:10])
        except ValueError:
            continue
        legs.append({**leg, "id": rid, "date": d, "marked": _self_marked(r, self_pats)})

    outs = [l for l in legs if l["side"] == "outcome"]
    ins = [l for l in legs if l["side"] == "income"]

    def fits(a, b) -> bool:
        if a["account"] == b["account"] or a["currency"] != b["currency"]:
            return False
        if abs(a["amount"] - b["amount"]) > EPS:
            return False
        if not (a["marked"] or b["marked"]):
            return False
        gap = abs((a["date"] - b["date"]).days)
        return gap == 0 or (gap == 1 and a["marked"] and b["marked"])

    # Корзины по сумме в копейках (±1 копейка соседних корзин покрывает EPS): иначе
    # status_map без периода (alloc_map.build) квадратично перебирал всю историю.
    by_cents: dict[int, list] = {}
    for i in ins:
        by_cents.setdefault(round(i["amount"] * 100), []).append(i)

    cand: dict[str, list] = {}
    for o in outs:
        c0 = round(o["amount"] * 100)
        for i in (x for k in (c0 - 1, c0, c0 + 1) for x in by_cents.get(k, ())):
            if fits(o, i):
                cand.setdefault(o["id"], []).append(i)
                cand.setdefault(i["id"], []).append(o)

    pairs, ambiguous = {}, {}
    for o in outs:
        c = cand.get(o["id"]) or []
        if len(c) == 1 and len(cand.get(c[0]["id"]) or []) == 1:
            i = c[0]
            basis = ["свои счета реестра", f"{o['account']} → {i['account']}", f"{o['amount']:.2f} {o['currency']}",
                     "та же дата" if o["date"] == i["date"] else "сутки, признак «себе» у обеих",
                     "признак «себе» в выписке", "пара единственная"]
            pairs[o["id"]] = {"pair_id": i["id"], "side": "outcome", "basis": basis}
            pairs[i["id"]] = {"pair_id": o["id"], "side": "income", "basis": basis}
    for l in legs:
        c = cand.get(l["id"]) or []
        if l["id"] not in pairs and c:
            ambiguous[l["id"]] = sorted({x["id"] for x in c})
    return {"pairs": pairs, "ambiguous": ambiguous}


def referenced_ids(conn) -> set:
    """tx_id ZenMoney, у которых уже есть запись Фирмы — автопара их не трогает.

    Пропускается ТОЛЬКО отсутствующая таблица (нет таблицы — нет и записей). Любой другой сбой
    (блокировка, нет колонки, битый файл) поднимается: молча пустое множество превратило бы
    строку с записью Фирмы в «свободную» — она ушла бы в автопару и из разноски, а
    confirm пропустил бы проверку tx_has_firma_record."""
    import sqlite3
    ids = set()
    for sql in ("SELECT zenmoney_tx_id FROM expenses WHERE zenmoney_tx_id IS NOT NULL",
                "SELECT zenmoney_tx_id FROM creditors WHERE zenmoney_tx_id IS NOT NULL",
                "SELECT tx_id FROM creditor_payments WHERE source = 'zen'",
                "SELECT zenmoney_tx_id FROM accountable_ops WHERE zenmoney_tx_id IS NOT NULL",
                "SELECT zenmoney_tx_id FROM payments WHERE zenmoney_tx_id IS NOT NULL",
                "SELECT zenmoney_tx_id FROM master_ledger WHERE zenmoney_tx_id IS NOT NULL",
                "SELECT tx_id FROM zm_third_party",
                "SELECT tx_id FROM zm_unmerged"):
        try:
            ids |= {str(r[0]) for r in conn.execute(sql).fetchall()}
        except sqlite3.OperationalError as e:
            if "no such table" not in str(e):
                raise
    return ids


def status_map(scope, date_from: Optional[str] = None, date_to: Optional[str] = None) -> dict:
    """{tx_id: {status: confirmed|auto|ambiguous, …}} за период (± сутки на края)."""
    from alloc_map import self_patterns
    from datetime import timedelta
    pconn = get_production()
    try:
        confirmed = load_confirmed(pconn)
        pats = self_patterns(pconn)
        refs = referenced_ids(pconn)
    finally:
        pconn.close()
    sql, params = "SELECT * FROM zm_transactions WHERE deleted = 0 AND (income = 0 OR outcome = 0)", []
    if date_from:
        sql += " AND date >= ?"; params.append((_date.fromisoformat(date_from) - timedelta(days=1)).isoformat())
    if date_to:
        sql += " AND date <= ?"; params.append((_date.fromisoformat(date_to) + timedelta(days=1)).isoformat())
    z = get_zenmoney()
    try:
        rows = z.execute(sql, params).fetchall()
    finally:
        z.close()
    found = detect(rows, scope, pats, exclude=refs | set(confirmed))
    out: dict[str, dict] = {}
    for tid, a in found["ambiguous"].items():
        out[tid] = {"status": "ambiguous", "candidates": a}
    for tid, p in found["pairs"].items():
        out[tid] = {"status": "auto", **p}
    for tid, c in confirmed.items():
        out[tid] = {"status": "confirmed", "pair_id": c.get("pair_tx_id"), "note": c.get("note"),
                    "confirmed_by": c.get("created_by"), "confirmed_at": c.get("created_at")}
    return out


def excluded_ids(smap: dict) -> set:
    """Что не показывать в бизнес-разноске: подтверждённое и автопары."""
    return {k for k, v in smap.items() if v["status"] in ("confirmed", "auto")}

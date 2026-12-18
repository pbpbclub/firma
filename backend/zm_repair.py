"""Ошибочные склейки ZenMoney — исправление на чтении (11.12.2026).

ZenMoney сам «находит» переводы между своими счетами: расход на одном счёте и
приход на другом в один день, суммы совпали — и он сливает их в одну строку-перевод,
а исходные операции помечает удалёнными (`deleted=1`, синк фин-агента переносит
это как есть). Две ошибки этого механизма:

  A. НЕ ТА ПАРА (`wrong_pair`). 11.12.2026 со Сбера ушло 2 × 10 000: Пруняу и себе
     на Райф. ZenMoney влил в перевод расход ПРУНЯУ, а «Юрий Владимирович Н.
     −10 000» оставил живым. В итоге выплаты мастеру нет нигде, а «себе» — дважды.
     Исправление: удалённая трата человеку воскресает, живой расход «себе» уходит
     в перевод (нога перевода переносится на его счёт), а сам он скрывается.
  B. ЛОЖНЫЙ ПЕРЕВОД (`false_transfer`). Две посторонние операции одной валюты
     (трата человеку/магазину + чужой приход) склеены в «перевод». Исправление:
     перевод скрывается, исходные операции воскресают.

Склейка распознаётся по следу: удалённая одноногая строка той же даты, счёта и
суммы, что нога перевода, со `changed` перевода (иначе — ближайшая в пределах
суток). Если такой строки нет, перевод унаследовал id этой стороны, и о ней говорят
payee/comment самого перевода.

🔒 Только переводы между ДОМАШНИМИ счетами одной валюты (реестр `zm_scope`,
fail-closed: неизвестный и неоднозначный счёт не трогаем). Направление «страна →
дом» расклеивает `zm_merge`, «дом → страна» с человеком — обмен рублей на лари
через человека (≈32 ₽/₾), склейка по смыслу верна.
🔒 Ремонт переназывает, денег не двигает: обороты каждого счёта до и после равны.
🔒 Строку, на которую уже ссылается запись Фирмы, ремонт не скрывает: такой случай
идёт в отчёт со статусом `skipped`, а не молча ломает разноску. Если перевод после
ремонта остаётся видимым одной ногой, мешает только запись о СНЯТОЙ ноге: запись об
оставшейся — обычная разноска уже исправленной строки, ремонт она не отменяет.
🔒 Предохранители (ссылки, выключатели) прочитаны не все — ремонт не применяется и
не кешируется: неполный список запретов неотличим от разрешения.

Как применяется: `install(conn)` из `db.get_zenmoney()` создаёт на соединении
TEMP VIEW `zm_transactions`. SQLite ищет неквалифицированное имя сначала в temp,
поэтому все запросы Фирмы видят исправленные строки без единой правки. В саму
zenmoney.db ничего не пишется. Последний столбец представления — `repair` (код
ремонта или NULL).
"""

from __future__ import annotations

import logging
import threading
import time

logger = logging.getLogger(__name__)

WRONG_PAIR = "wrong_pair"
FALSE_TRANSFER = "false_transfer"
LABELS = {
    WRONG_PAIR: "ZenMoney склеил перевод не с той операцией",
    FALSE_TRANSFER: "ZenMoney склеил две чужие операции в перевод",
}

# Ссылка на «себя», кроме правил payee_rules (те — по точному имени получателя):
# так банки подписывают перевод между своими счетами в назначении.
SELF_MARKS = ("некрасов юрий", "перевод собственных средств", "yuriy n", "iurii n", "yuriy nekrasov")
# Получатель-банк / сервис вывода — это перевод своих денег, а не чужая операция.
OWN_MARKS = ("банк", "bank", "avosend", "золотая корона", "korona", "корона", "unistream", "pheiment")

MAX_CHANGED_GAP = 86400          # след склейки — в пределах суток от перевода
CACHE_TTL = 600                  # реестр счетов/ссылки Фирмы перечитываются раз в 10 мин

# О какой ноге строки говорит запись Фирмы (kind из alloc_map). Пусто — запись
# возможна только на одноногой строке, то есть сделана уже после ремонта.
# Незнакомый вид — обе ноги: ремонт уступает.
BOTH_LEGS = frozenset(("income", "outcome"))
_REF_SIDES = {
    "expense": frozenset(("outcome",)), "ledger": frozenset(("outcome",)),
    "zm_link": frozenset(("outcome",)), "creditor": frozenset(("outcome",)),
    "dismissed": frozenset(("outcome",)),       # zen скрывают только из инбокса списаний
    "payment": frozenset(("income",)),
    "self_transfer": frozenset(),
}

_FIX_COLS = ("deleted", "income", "outcome", "income_account", "outcome_account",
             "income_account_id", "outcome_account_id")

_local = threading.local()
_lock = threading.Lock()
_cache: dict = {"key": None, "at": 0.0, "result": None}


# ── классификация стороны ───────────────────────────────────────────────────
def _txt(row, key) -> str:
    try:
        v = row[key]
    except (KeyError, IndexError, TypeError):
        v = None
    return (v or "").strip().lower()


def side_of(row, self_pats) -> str:
    """`self` | `own` | `third` | `unknown` — чья это операция.

    `self` — по payee ИЛИ comment (Райффайзен пишет отправителя в назначение).
    `third` — только по непустому payee: «чужая» сторона должна быть названа."""
    from alloc_map import is_self
    payee, comment = _txt(row, "payee"), _txt(row, "comment")
    for v in (payee, comment):
        if v and (is_self(v, self_pats) or any(m in v for m in SELF_MARKS)):
            return "self"
    if not payee:
        return "unknown"
    if any(m in payee or m in comment for m in OWN_MARKS):
        return "own"
    return "third"


# ── детектор ────────────────────────────────────────────────────────────────
def _home(scope, title):
    """Домашний счёт с известной валютой, иначе None (fail-closed)."""
    a = scope.account_of(title)
    if not a or not a.configured or a.region is not None:
        return None
    return a


def detect(rows, scope, self_pats, referenced: dict | None = None,
           keep: set | None = None) -> list[dict]:
    """Ремонты по строкам zm_transactions (все, включая удалённые).

    Возвращает список `{kind, status, reason, transfer_id, date, ..., fixes}`, где
    `fixes` — {id: {колонка: значение, "repair": код}} для применённых ремонтов.
    `referenced` — {id: ноги, о которых говорят записи Фирмы}."""
    referenced = referenced or {}
    keep = keep or set()
    rows = [dict(r) for r in rows]

    deleted_out: dict[tuple, list] = {}
    deleted_in: dict[tuple, list] = {}
    live_out: dict[tuple, list] = {}
    live_in: dict[tuple, list] = {}
    transfers = []
    for r in rows:
        inc, out = float(r.get("income") or 0), float(r.get("outcome") or 0)
        if r.get("deleted"):
            if out > 0 and inc == 0:
                deleted_out.setdefault((r["date"], r["outcome_account"], out), []).append(r)
            elif inc > 0 and out == 0:
                deleted_in.setdefault((r["date"], r["income_account"], inc), []).append(r)
            continue
        if out > 0 and inc == 0:
            live_out.setdefault((r["date"], out), []).append(r)
        elif inc > 0 and out == 0:
            live_in.setdefault((r["date"], inc), []).append(r)
        elif inc > 0 and out > 0 and r.get("income_account") != r.get("outcome_account"):
            transfers.append(r)

    used: set = set()

    def trace(pool, key, changed):
        """Ближайшая по `changed` удалённая строка-след (каждая — одному переводу)."""
        best = None
        for c in pool.get(key, ()):
            if c["id"] in used:
                continue
            gap = abs(int(c.get("changed") or 0) - int(changed or 0))
            if gap <= MAX_CHANGED_GAP and (best is None or gap < best[0]):
                best = (gap, c)
        return best[1] if best else None

    out_list = []
    # Свежие первыми: при споре за след/сиблинга выигрывает тот, кого Юра видит сейчас.
    for t in sorted(transfers, key=lambda r: (r["date"], int(r.get("changed") or 0)), reverse=True):
        oa, ia = _home(scope, t["outcome_account"]), _home(scope, t["income_account"])
        if not oa or not ia or oa.currency != ia.currency:
            continue
        d_out = trace(deleted_out, (t["date"], t["outcome_account"], float(t["outcome"])), t.get("changed"))
        d_in = trace(deleted_in, (t["date"], t["income_account"], float(t["income"])), t.get("changed"))
        if not d_out and not d_in:
            continue                       # следа склейки нет — перевод как перевод
        # Сторона без следа унаследовала id перевода: о ней говорит сама строка T.
        s_out = side_of(d_out if d_out else t, self_pats)
        s_in = side_of(d_in if d_in else t, self_pats)
        if "third" not in (s_out, s_in):
            continue

        base = {
            "transfer_id": t["id"], "date": t["date"],
            "outcome": float(t["outcome"]), "income": float(t["income"]),
            "currency": oa.currency,
            "outcome_account": t["outcome_account"], "income_account": t["income_account"],
            "sides": {"outcome": s_out, "income": s_in},
        }

        # A. не та пара: «чужую» сторону заменяет живая одноногая строка «себе»
        bad = "outcome" if s_out == "third" else "income"
        dead = d_out if bad == "outcome" else d_in
        sib = None
        if dead is not None and (s_in if bad == "outcome" else s_out) != "third":
            pool = live_out if bad == "outcome" else live_in
            amount = float(t["outcome"] if bad == "outcome" else t["income"])
            acc_key = "outcome_account" if bad == "outcome" else "income_account"
            other = t["income_account"] if bad == "outcome" else t["outcome_account"]
            cur = oa.currency if bad == "outcome" else ia.currency
            cands = []
            for s in pool.get((t["date"], amount), ()):
                if s["id"] in used or s[acc_key] == other:
                    continue
                sa = _home(scope, s[acc_key])
                if not sa or sa.currency != cur or side_of(s, self_pats) != "self":
                    continue
                cands.append(s)
            # тот же счёт, что у ноги перевода, — первым
            cands.sort(key=lambda s: s[acc_key] != t[acc_key])
            sib = cands[0] if cands else None

        # `guard` — строки, чей смысл ремонт меняет: если на них уже стоит запись
        # Фирмы, ремонт не применяется (иначе разноска повиснет на исчезнувшем).
        # `lost` — снятая нога, если строка из guard остаётся видимой; None — она
        # скрывается целиком, и мешает любая запись.
        lost = None
        if sib is not None:
            acc_key = "outcome_account" if bad == "outcome" else "income_account"
            guard = [sib["id"]]
            rep = {**base, "kind": WRONG_PAIR,
                   "restored": [_brief(dead)], "hidden": [_brief(sib)],
                   "moved": {"side": bad, "from": t[acc_key], "to": sib[acc_key]}}
            fixes = {
                dead["id"]: {"deleted": 0, "repair": WRONG_PAIR},
                sib["id"]: {"deleted": 1, "repair": WRONG_PAIR},
                t["id"]: {acc_key: sib[acc_key], "repair": WRONG_PAIR},
            }
            if f"{acc_key}_id" in t:
                fixes[t["id"]][f"{acc_key}_id"] = sib.get(f"{acc_key}_id")
            claim = [dead["id"], sib["id"]]
        else:
            # B. ложный перевод: перевод скрыт, исходные операции воскресают
            restored = [x for x in (d_out, d_in) if x is not None]
            rep = {**base, "kind": FALSE_TRANSFER, "restored": [_brief(x) for x in restored], "hidden": []}
            fixes = {x["id"]: {"deleted": 0, "repair": FALSE_TRANSFER} for x in restored}
            if d_out and d_in:
                fixes[t["id"]] = {"deleted": 1, "repair": FALSE_TRANSFER}
                rep["hidden"] = [_brief(t)]
            elif d_out:            # перевод унаследовал приход — остаётся приходом
                lost = "outcome"
                fixes[t["id"]] = {"outcome": 0.0, "outcome_account": t["income_account"],
                                  "repair": FALSE_TRANSFER}
                if "outcome_account_id" in t:
                    fixes[t["id"]]["outcome_account_id"] = t.get("income_account_id")
            else:                  # перевод унаследовал расход — остаётся расходом
                lost = "income"
                fixes[t["id"]] = {"income": 0.0, "income_account": t["outcome_account"],
                                  "repair": FALSE_TRANSFER}
                if "income_account_id" in t:
                    fixes[t["id"]]["income_account_id"] = t.get("outcome_account_id")
            guard = [t["id"]]
            claim = [x["id"] for x in restored]

        blocked = [g for g in guard if g in referenced and (lost is None or lost in referenced[g])]
        if t["id"] in keep:
            rep.update(status="skipped", reason="keep")
        elif blocked:
            rep.update(status="skipped", reason="referenced", referenced=blocked)
        else:
            rep.update(status="applied", fixes=fixes)
            used.update(claim)
        out_list.append(rep)
    return out_list


def _brief(r) -> dict:
    return {"id": r["id"], "payee": r.get("payee"), "comment": r.get("comment"),
            "outcome": float(r.get("outcome") or 0), "income": float(r.get("income") or 0),
            "outcome_account": r.get("outcome_account"), "income_account": r.get("income_account")}


# ── входные данные Фирмы ────────────────────────────────────────────────────
def _table_rows(conn, table: str) -> list:
    """Строки таблицы; нет таблицы (миграция не доехала) — пусто. Прочие ошибки
    (блокировка, I/O) летят наружу: они не значат «запретов нет»."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
        return []
    return conn.execute(f"SELECT * FROM {table}").fetchall()


def _note_sides(note: dict) -> frozenset:
    """Нога строки, о которой говорит запись из карты разноски."""
    if note["kind"] == "accountable":
        return frozenset(("outcome",)) if note.get("op_kind") == "issue" else frozenset(("income",))
    return _REF_SIDES.get(note["kind"], BOTH_LEGS)


def _firma_inputs() -> tuple[list, dict, set]:
    """(self_patterns, {tx_id: ноги} из записей Фирмы, opt-out). Источник не
    прочитан — исключение: ремонт по неполным запретам не применяется."""
    from db import get_production
    import alloc_map
    import third_party
    refs: dict[str, set] = {}
    conn = get_production()
    try:
        pats = alloc_map.self_patterns(conn)
        keep = {str(r["tx_id"]) for r in _table_rows(conn, "zm_merge_keep")}
        for r in _table_rows(conn, "zm_unmerged"):
            refs.setdefault(str(r["tx_id"]), set()).update(BOTH_LEGS)
        for r in _table_rows(conn, "zm_third_party"):
            refs.setdefault(str(r["tx_id"]), set()).add(third_party.SIDE[r["direction"]])
    finally:
        conn.close()
    built = alloc_map.build(with_transactions=False)
    # finance.db даёт только ключи `bank:` — на ремонт ZenMoney её сбой не влияет.
    broken = [d for d in built["degraded"] if d.split(":", 1)[0] != "finance"]
    if broken:
        raise RuntimeError(f"карта разноски неполна: {'; '.join(broken)}")
    for k, notes in built["map"].items():
        if k.startswith("zen:"):
            sides = refs.setdefault(k[4:], set())
            for n in notes:
                sides.update(_note_sides(n))
    return pats, refs, keep


def compute(conn) -> list[dict]:
    """Полный проход: строки zenmoney.db + данные Фирмы → ремонты."""
    from zm_scope import scope_for
    _local.busy = True
    try:
        rows = conn.execute("SELECT * FROM main.zm_transactions").fetchall()
        pats, refs, keep = _firma_inputs()
        scope = scope_for(None, owner=True)
        return detect(rows, scope, pats, refs, keep)
    finally:
        _local.busy = False


def _key(conn) -> tuple:
    path = next((r[2] for r in conn.execute("PRAGMA database_list") if r[1] == "main"), "")
    cnt, mx, s = conn.execute(
        "SELECT COUNT(*), MAX(changed), TOTAL(deleted) FROM main.zm_transactions").fetchone()
    return (path, cnt, mx, s)


def current(conn, force: bool = False) -> list[dict]:
    """Ремонты для этой базы, с кешем на синк (и TTL на данные Фирмы)."""
    key = _key(conn)
    now = time.monotonic()
    with _lock:
        if (not force and _cache["key"] == key and _cache["result"] is not None
                and now - _cache["at"] < CACHE_TTL):
            return _cache["result"]
    result = compute(conn)
    with _lock:
        _cache.update(key=key, at=now, result=result)
    return result


def invalidate():
    with _lock:
        _cache.update(key=None, result=None)


def busy() -> bool:
    return getattr(_local, "busy", False)


def applied_fixes(reps) -> dict[str, dict]:
    """{tx_id: {колонка: значение, "repair": код}} по применённым ремонтам — то, что
    накладывается на строки. Тот же набор отдаёт API (`merge-repairs?fixes=1`) для
    скриптов фин-агента: правило одно, они только накладывают готовые правки."""
    fixes: dict = {}
    for rep in reps:
        if rep.get("status") == "applied":
            for tx_id, f in rep["fixes"].items():
                fixes.setdefault(tx_id, {}).update(f)
    return fixes


def install(conn):
    """Перекрыть `zm_transactions` исправленным представлением. Не вышло — сырое
    соединение и предупреждение в лог: экраны не должны падать из-за ремонта."""
    if busy():
        return conn
    try:
        cols = [r[1] for r in conn.execute("PRAGMA main.table_info(zm_transactions)")]
        if not cols:
            return conn
        fixes = applied_fixes(current(conn))
        fcols = [c for c in _FIX_COLS if c in cols]
        conn.execute("DROP VIEW IF EXISTS temp.zm_transactions")
        conn.execute("DROP TABLE IF EXISTS temp.zm_fix")
        conn.execute(f"CREATE TEMP TABLE zm_fix (id TEXT PRIMARY KEY, repair TEXT, "
                     f"{', '.join(fcols)})")
        if fixes:
            conn.executemany(
                f"INSERT INTO temp.zm_fix (id, repair, {', '.join(fcols)}) "
                f"VALUES ({', '.join('?' * (len(fcols) + 2))})",
                [(tx_id, f.get("repair"), *[f.get(c) for c in fcols]) for tx_id, f in fixes.items()])
        sel = ", ".join(f"COALESCE(f.{c}, t.{c}) AS {c}" if c in fcols else f"t.{c} AS {c}" for c in cols)
        conn.execute(f"CREATE TEMP VIEW zm_transactions AS SELECT {sel}, f.repair AS repair "
                     f"FROM main.zm_transactions t LEFT JOIN temp.zm_fix f ON f.id = t.id")
    except Exception as e:  # noqa: BLE001
        logger.warning("zm_repair: исправление склеек не применено (%s)", e)
        try:
            conn.execute("DROP VIEW IF EXISTS temp.zm_transactions")
        except Exception:
            pass
    return conn


def code(row) -> str | None:
    try:
        return row["repair"]
    except (KeyError, IndexError, TypeError):
        return None

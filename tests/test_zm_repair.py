"""Ошибочные склейки ZenMoney — исправление на чтении (11.12.2026).

Строки повторяют живые случаи: 11.12 Пруняу 10 000 (не та пара, тот же счёт),
08.09 Эдуард Л. М. 20 000 (не та пара, «себе» ушло с Black), 02.10 Михаил Б. 2 200
(ложный перевод, перевод унаследовал приход), 30.06 рубли человеку → лари
(обмен через человека — не трогаем).
"""
import collections
import sqlite3

import pytest

ACC = [
    ("sber", "MasterCard Mass", "RUB", None),
    ("raif", "Mir Cashback Card", "RUB", None),
    ("black", "Black", "RUB", None),
    ("all", "ALL Airlines", "RUB", None),
    ("gel", "GEL Solo", "GEL", "ge"),
]

TX = [
    # id, date, income, outcome, income_account, outcome_account, payee, comment, deleted, changed
    # 11.12: Пруняу влит в перевод, «себе» осталось живым
    ("self1", "2026-12-11", 0, 10000, "MasterCard Mass", "MasterCard Mass", "Юрий Владимирович Н.", None, 0, 500),
    ("prun", "2026-12-11", 0, 10000, "MasterCard Mass", "MasterCard Mass", "Эдуард Вячеславович П.", None, 1, 500),
    ("raifin", "2026-12-11", 10000, 0, "Mir Cashback Card", "Mir Cashback Card", None, "Юрий Владимирович Н", 1, 500),
    ("t1", "2026-12-11", 10000, 10000, "Mir Cashback Card", "MasterCard Mass", None, "Юрий Владимирович Н", 0, 500),
    # 08.09: настоящий перевод на Райф ушёл с Black
    ("edm", "2026-09-08", 0, 20000, "MasterCard Mass", "MasterCard Mass", "Эдуард Леонидович М", None, 1, 400),
    ("raifin2", "2026-09-08", 20000, 0, "Mir Cashback Card", "Mir Cashback Card", None, "Юрий Владимирович Н", 1, 400),
    ("t2", "2026-09-08", 20000, 20000, "Mir Cashback Card", "MasterCard Mass", None, None, 0, 400),
    ("blackself", "2026-09-08", 0, 20000, "Black", "Black", "Юрий Н.", None, 0, 300),
    # 02.10: трата Михаилу Б. + приход ВКонтакте на другую карту
    ("mb", "2026-10-02", 0, 2200, "Black", "Black", "Михаил Б.", None, 1, 600),
    ("t3", "2026-10-02", 2200, 2200, "ALL Airlines", "Black", None, "ВКонтакте", 0, 600),
    # 30.06: рубли человеку → лари на карту (обмен через человека)
    ("pk", "2026-06-30", 0, 8000, "MasterCard Mass", "MasterCard Mass", "Павел Николаевич К.", None, 1, 700),
    ("t4", "2026-06-30", 250, 8000, "GEL Solo", "MasterCard Mass", None, "Клиенту Сбера", 0, 700),
    # честный перевод себе — след есть, но обе стороны «свои»
    ("o5", "2026-12-11", 0, 3000, "MasterCard Mass", "MasterCard Mass", "Юрий Владимирович Н.", None, 1, 800),
    ("i5", "2026-12-11", 3000, 0, "Black", "Black", "Юрий Н.", None, 1, 800),
    ("t5", "2026-12-11", 3000, 3000, "Black", "MasterCard Mass", None, None, 0, 800),
    # обычная покупка
    ("buy", "2026-12-11", 0, 776, "MasterCard Mass", "MasterCard Mass", "YANDEX*DOSTAVKA", None, 0, 900),
]


@pytest.fixture
def zm(migrated, tmp_path, monkeypatch):
    import db
    zen = tmp_path / "zenmoney.db"
    z = sqlite3.connect(zen)
    z.execute("CREATE TABLE zm_accounts (id TEXT PRIMARY KEY, title TEXT, type TEXT, balance REAL, archive INTEGER DEFAULT 0)")
    z.execute("CREATE TABLE zm_transactions (id TEXT PRIMARY KEY, date TEXT, income REAL, outcome REAL,"
              " income_account TEXT, outcome_account TEXT, payee TEXT, comment TEXT, tags TEXT,"
              " deleted INTEGER DEFAULT 0, changed INTEGER, income_account_id TEXT, outcome_account_id TEXT)")
    z.execute("CREATE TABLE zm_links (zm_tx_id TEXT, order_id TEXT, contractor_name TEXT, note TEXT)")
    z.executemany("INSERT INTO zm_accounts (id,title,type,balance) VALUES (?,?,'ccard',0)",
                  [(a, t) for a, t, _, _ in ACC])
    ids = {t: a for a, t, _, _ in ACC}
    z.executemany("INSERT INTO zm_transactions (id,date,income,outcome,income_account,outcome_account,payee,"
                  "comment,deleted,changed,income_account_id,outcome_account_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                  [(*t, ids[t[4]], ids[t[5]]) for t in TX])
    z.commit(); z.close()
    monkeypatch.setattr(db, "ZENMONEY_DB", zen)
    for aid, title, cur, region in ACC:
        migrated.execute("INSERT OR REPLACE INTO zm_account_meta (account_id,title,currency,visibility,region)"
                         " VALUES (?,?,?,?,?)", (aid, title, cur, "private" if region else "public", region))
    migrated.commit()
    import importlib
    import zm_repair
    import zm_scope
    importlib.reload(zm_scope)
    importlib.reload(zm_repair)
    return zm_repair


def _live(db_mod=None):
    import db
    c = db.get_zenmoney()
    try:
        return {r["id"]: dict(r) for r in c.execute("SELECT * FROM zm_transactions WHERE deleted = 0")}
    finally:
        c.close()


def _reps(mod):
    import db
    c = db.get_zenmoney(repair=False)
    try:
        return {r["transfer_id"]: r for r in mod.current(c, force=True)}
    finally:
        c.close()


def test_wrong_pair_same_account_restores_payment(zm):
    """11.12: Пруняу снова живой расход, «себе» ушло в перевод, перевод один."""
    live = _live()
    assert "prun" in live and live["prun"]["repair"] == "wrong_pair"
    assert "self1" not in live
    assert live["t1"]["outcome_account"] == "MasterCard Mass"
    assert live["t1"]["income_account"] == "Mir Cashback Card"
    assert "raifin" not in live          # приход Райфа остаётся внутри перевода


def test_wrong_pair_moves_transfer_to_sibling_account(zm):
    """08.09: «себе» ушло с Black — нога перевода переезжает на Black."""
    live = _live()
    assert "edm" in live and "blackself" not in live
    assert live["t2"]["outcome_account"] == "Black"
    assert live["t2"]["outcome_account_id"] == "black"
    rep = _reps(zm)["t2"]
    assert rep["kind"] == "wrong_pair" and rep["moved"] == {"side": "outcome", "from": "MasterCard Mass", "to": "Black"}


def test_false_transfer_keeps_inherited_side(zm):
    """02.10: трата Михаилу Б. возвращается, перевод остаётся приходом ВКонтакте."""
    live = _live()
    assert "mb" in live and live["mb"]["outcome"] == 2200
    t3 = live["t3"]
    assert t3["outcome"] == 0 and t3["income"] == 2200 and t3["outcome_account"] == "ALL Airlines"
    assert _reps(zm)["t3"]["kind"] == "false_transfer"


def test_home_to_country_and_own_transfer_untouched(zm):
    live = _live()
    assert live["t4"]["repair"] is None and live["t4"]["income"] == 250 and "pk" not in live
    assert live["t5"]["repair"] is None and "o5" not in live
    assert set(_reps(zm)) == {"t1", "t2", "t3"}


def test_turnover_per_account_unchanged(zm):
    """Ремонт переназывает операции, денег не двигает."""
    import db

    def turnover(conn):
        t = collections.Counter()
        for r in conn.execute("SELECT * FROM zm_transactions WHERE deleted = 0"):
            t[r["outcome_account"]] -= r["outcome"] or 0
            t[r["income_account"]] += r["income"] or 0
        return {k: round(v, 2) for k, v in t.items() if round(v, 2)}

    raw, fixed = db.get_zenmoney(repair=False), db.get_zenmoney()
    try:
        assert turnover(raw) == turnover(fixed)
    finally:
        raw.close(); fixed.close()


def test_referenced_sibling_is_not_hidden(zm, migrated):
    """На «себе» уже стоит запись Фирмы — не прячем её, ремонт уходит в отчёт."""
    migrated.execute("INSERT INTO zm_third_party (tx_id, person, direction) VALUES ('self1', 'X', 'given')")
    migrated.commit()
    zm.invalidate()
    rep = _reps(zm)["t1"]
    assert rep["status"] == "skipped" and rep["reason"] == "referenced"
    live = _live()
    assert "self1" in live and "prun" not in live


def test_keep_switch(zm, migrated):
    migrated.execute("INSERT INTO zm_merge_keep (tx_id, note) VALUES ('t3', 'test')")
    migrated.commit()
    zm.invalidate()
    assert _reps(zm)["t3"]["status"] == "skipped"
    assert "mb" not in _live()
    # освободившийся ремонт не мешает соседям
    assert "prun" in _live()


def test_inbox_sees_restored_payment(zm):
    """Разноска читает zenmoney через get_zenmoney — Пруняу там есть, «себе» нет."""
    import db
    c = db.get_zenmoney()
    try:
        ids = {r["id"] for r in c.execute(
            "SELECT id FROM zm_transactions WHERE outcome > 0 AND income = 0 AND deleted = 0")}
    finally:
        c.close()
    assert {"prun", "edm", "mb", "buy"} <= ids
    assert not ({"self1", "blackself"} & ids)


def test_broken_repair_falls_back_to_raw(zm, monkeypatch):
    def boom(conn, force=False):
        raise RuntimeError("x")
    monkeypatch.setattr(zm, "current", boom)
    import db
    c = db.get_zenmoney()
    try:
        ids = {r["id"] for r in c.execute("SELECT id FROM zm_transactions WHERE deleted = 0")}
    finally:
        c.close()
    assert "self1" in ids and "prun" not in ids


def test_api_fixes_for_fin_agent(zm):
    """`merge-repairs?fixes=1` — готовые построчные правки для скриптов фин-агента."""
    from routers.zenmoney import merge_repairs
    zm.invalidate()
    out = merge_repairs(fixes=True, user=None)
    by_id = {f["id"]: f for f in out["fixes"]}
    assert by_id["prun"] == {"id": "prun", "deleted": 0, "repair": "wrong_pair"}
    assert by_id["self1"]["deleted"] == 1
    assert by_id["t2"]["outcome_account"] == "Black"
    assert "fixes" not in merge_repairs(fixes=False, user=None)


def test_allocating_repaired_row_keeps_repair(zm, migrated):
    """Исправили → разнесли оставшуюся ногу → пересчитали: ремонт стоит."""
    migrated.execute("INSERT INTO zm_third_party (tx_id, person, direction) VALUES ('t3', 'X', 'received')")
    migrated.commit()
    zm.invalidate()
    assert _reps(zm)["t3"]["status"] == "applied"
    live = _live()
    assert "mb" in live and live["t3"]["outcome"] == 0


def test_payment_on_repaired_row_keeps_repair(zm, migrated):
    migrated.execute("PRAGMA foreign_keys = OFF")
    migrated.execute("INSERT INTO payments (id, order_id, amount, paid_at, zenmoney_tx_id)"
                     " VALUES ('p1', 'o1', 2200, '2026-10-02', 't3')")
    migrated.commit()
    zm.invalidate()
    assert _reps(zm)["t3"]["status"] == "applied"


def test_reference_to_lost_leg_blocks_repair(zm, migrated):
    """Запись о ноге, которую ремонт снимает с перевода, по-прежнему его держит."""
    migrated.execute("INSERT INTO zm_third_party (tx_id, person, direction) VALUES ('t3', 'X', 'given')")
    migrated.commit()
    zm.invalidate()
    rep = _reps(zm)["t3"]
    assert rep["status"] == "skipped" and rep["referenced"] == ["t3"]


@pytest.mark.parametrize("source, applied", [("zenmoney", False), ("self_transfers", False), ("finance", True)])
def test_degraded_alloc_map(zm, monkeypatch, source, applied):
    """Ссылки `zen:` неполны — ремонта нет; банк к ним отношения не имеет."""
    import alloc_map
    monkeypatch.setattr(alloc_map, "build", lambda **kw: {"map": {}, "degraded": [f"{source}: database is locked"]})
    zm.invalidate()
    assert ("prun" in _live()) is applied
    assert (zm._cache["result"] is not None) is applied


def test_locked_guard_table_is_not_empty(zm, monkeypatch):
    """«database is locked» на выключателе — не «запретов нет»; сбой не кешируется."""
    from fastapi import HTTPException
    from routers.zenmoney import merge_repairs
    real = zm._table_rows

    def locked(conn, table):
        if table == "zm_merge_keep":
            raise sqlite3.OperationalError("database is locked")
        return real(conn, table)
    monkeypatch.setattr(zm, "_table_rows", locked)
    zm.invalidate()
    assert "prun" not in _live()
    with pytest.raises(HTTPException) as e:
        merge_repairs(fixes=False, user=None)
    assert e.value.status_code == 503
    monkeypatch.setattr(zm, "_table_rows", real)
    assert "prun" in _live()


def test_missing_guard_table_is_empty(zm, migrated):
    migrated.execute("DROP TABLE zm_unmerged")
    migrated.commit()
    zm.invalidate()
    assert "prun" in _live()


def test_keep_accepts_only_transfer_id(zm, migrated):
    from fastapi import HTTPException
    from routers.zenmoney import MergeKeepBody, merge_repair_keep
    zm.invalidate()
    for bad in ("prun", "self1", "nope"):
        with pytest.raises(HTTPException) as e:
            merge_repair_keep(bad, MergeKeepBody(), user=None)
        assert e.value.status_code == 404
    assert migrated.execute("SELECT COUNT(*) FROM zm_merge_keep").fetchone()[0] == 0
    assert merge_repair_keep("t1", MergeKeepBody(), user=None)["keep"] is True
    assert "prun" not in _live()
    assert merge_repair_keep("t1", MergeKeepBody(), user=None)["keep"] is True   # повтор безопасен

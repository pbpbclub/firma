"""Переводы себе одиночными строками: автопара по реестру и признакам банка,
ручное подтверждение строки без пары (поручение Баффета 12.12.2026).

Строки повторяют живые случаи декабря: 06.12 приход 4 000 на Платёжный счёт без
плательщика и списание 4 000 «себе» с ТОГО ЖЕ счёта (не пара); 10.12 приход 10 000
на Платёжный и 11.12 «себе» 10 000 с Mass — контрольный отрицательный случай.
"""
import importlib
import sqlite3

import pytest
from fastapi import HTTPException

ACC = [("mass", "MasterCard Mass", "ccard", 0.0), ("plat", "Платёжный счёт", "checking", 0.0),
       ("mir", "Mir Cashback Card", "ccard", 0.0), ("gel", "GEL Solo", "ccard", 0.0)]

ME = "Юрий Владимирович Н."
TX = [
    # id, date, income, outcome, income_account, outcome_account, payee, comment
    # настоящая пара: разные счета, сумма, дата, признак «себе», единственная
    ("p_out", "2026-12-05", 0, 7000, "MasterCard Mass", "MasterCard Mass", ME, None),
    ("p_in", "2026-12-05", 7000, 0, "Платёжный счёт", "Платёжный счёт", None, None),
    # два кандидата — неоднозначно, не склеиваем
    ("a_out", "2026-12-07", 0, 5000, "MasterCard Mass", "MasterCard Mass", "Юрий Н.", None),
    ("a_in1", "2026-12-07", 5000, 0, "Платёжный счёт", "Платёжный счёт", None, None),
    ("a_in2", "2026-12-07", 5000, 0, "Mir Cashback Card", "Mir Cashback Card", None, None),
    # совпала одна сумма — признака «себе» нет
    ("s_out", "2026-12-08", 0, 3000, "MasterCard Mass", "MasterCard Mass", None, None),
    ("s_in", "2026-12-08", 3000, 0, "Платёжный счёт", "Платёжный счёт", None, None),
    # 06.12: тот же счёт — не пара (bc3b1d03 / bf59801f)
    ("bc3b", "2026-12-06", 0, 4000, "Платёжный счёт", "Платёжный счёт", "Юрий Владимирович Н", None),
    ("bf59", "2026-12-06", 4000, 0, "Платёжный счёт", "Платёжный счёт", None, None),
    # 10.12/11.12: сутки разницы, признак только у одной ноги — не пара (d317f20d)
    ("d317", "2026-12-10", 10000, 0, "Платёжный счёт", "Платёжный счёт", None, None),
    ("m11", "2026-12-11", 0, 10000, "MasterCard Mass", "MasterCard Mass", ME, None),
    # посторонний получатель
    ("t_out", "2026-12-09", 0, 2000, "MasterCard Mass", "MasterCard Mass", "Эдуард Вячеславович П.", None),
    ("t_in", "2026-12-09", 2000, 0, "Платёжный счёт", "Платёжный счёт", None, ME),
    # заграничный счёт в автопару не идёт
    ("g_in", "2026-12-04", 1500, 0, "GEL Solo", "GEL Solo", None, None),
    ("g_out", "2026-12-04", 0, 1500, "MasterCard Mass", "MasterCard Mass", ME, None),
]
U = {"email": "yuranek@pbpb.club", "role": "admin"}


@pytest.fixture
def env(migrated, tmp_path, monkeypatch):
    import db
    zen = tmp_path / "zenmoney.db"
    z = sqlite3.connect(zen)
    z.execute("CREATE TABLE zm_accounts (id TEXT PRIMARY KEY, title TEXT, type TEXT, balance REAL, archive INTEGER DEFAULT 0)")
    z.execute("CREATE TABLE zm_transactions (id TEXT PRIMARY KEY, date TEXT, income REAL, outcome REAL,"
              " income_account TEXT, outcome_account TEXT, payee TEXT, comment TEXT, tags TEXT,"
              " deleted INTEGER DEFAULT 0, changed INTEGER)")
    z.execute("CREATE TABLE zm_meta (key TEXT PRIMARY KEY, value TEXT)")
    z.executemany("INSERT INTO zm_accounts (id,title,type,balance) VALUES (?,?,?,?)", ACC)
    z.executemany("INSERT INTO zm_transactions (id,date,income,outcome,income_account,outcome_account,payee,comment)"
                  " VALUES (?,?,?,?,?,?,?,?)", TX)
    z.commit(); z.close()
    monkeypatch.setattr(db, "ZENMONEY_DB", zen)
    for aid, title, cur, vis, region in [("mass", "MasterCard Mass", "RUB", "public", None),
                                         ("plat", "Платёжный счёт", "RUB", "public", None),
                                         ("mir", "Mir Cashback Card", "RUB", "public", None),
                                         ("gel", "GEL Solo", "GEL", "private", "ge")]:
        migrated.execute("INSERT OR REPLACE INTO zm_account_meta (account_id,title,currency,visibility,region)"
                         " VALUES (?,?,?,?,?)", (aid, title, cur, vis, region))
    migrated.commit()
    import zm_scope, zm_merge, abroad_routes, alloc_map, self_transfers
    for m in (zm_scope, zm_merge, abroad_routes, alloc_map, self_transfers):
        importlib.reload(m)
    from routers import zenmoney, expenses
    importlib.reload(zenmoney); importlib.reload(expenses)
    return {"st": self_transfers, "scope": zm_scope.scope_for(None, owner=True), "zen": zenmoney, "exp": expenses}


def _smap(env):
    return env["st"].status_map(env["scope"], "2026-12-01", "2026-12-12")


def test_auto_pair_needs_everything(env):
    m = _smap(env)
    assert m["p_out"]["status"] == "auto" and m["p_out"]["pair_id"] == "p_in"
    assert m["p_in"]["pair_id"] == "p_out"
    assert m["a_out"]["status"] == "ambiguous" and set(m["a_out"]["candidates"]) == {"a_in1", "a_in2"}
    assert m["a_in1"]["status"] == "ambiguous"
    for tid in ("s_out", "s_in", "t_out", "t_in", "g_in", "g_out"):
        assert tid not in m, f"{tid}: одной суммы/постороннего/заграницы для пары мало"


def test_live_negative_cases_stay_unconfirmed(env):
    m = _smap(env)
    assert "bf59" not in m and "bc3b" not in m, "списание с того же счёта — не пара"
    assert "d317" not in m and "m11" not in m, "сутки разницы при признаке у одной ноги — не пара"


def test_firma_record_blocks_auto_pair(env, migrated):
    migrated.execute("INSERT INTO zm_third_party (tx_id, person, direction) VALUES ('p_in', 'Кто-то', 'received')")
    migrated.commit()
    m = _smap(env)
    assert "p_out" not in m and "p_in" not in m


def test_confirm_single_row_without_pair(env, migrated):
    zen = env["zen"]
    body = zen.SelfTransferConfirm(tx_id="bf59", note="Юра 12.12 подтвердил перевод между своими",
                                   expected=zen.SelfTransferExpected(date="2026-12-06", amount=4000))
    r = zen.self_transfer_confirm(body, user=U)
    assert r["status"] == "confirmed" and r["pair_id"] is None
    assert _smap(env)["bf59"]["status"] == "confirmed"
    a = migrated.execute("SELECT action, summary FROM audit_log WHERE entity_type='zm_self_transfer' AND entity_id='bf59'").fetchone()
    assert a["action"] == "create" and "пары нет" in a["summary"]
    with pytest.raises(HTTPException) as e:
        zen.self_transfer_confirm(body, user=U)
    assert e.value.status_code == 409
    # выписка: подтверждённое — перевод себе, не бизнес-операция
    st = zen.get_statement("2026-12-01", "2026-12-12", None, None, None, None, 0, 500, user=U)
    row = next(i for i in st["items"] if i["id"] == "bf59")
    assert row["own_transfer"] is True and row["self_transfer"]["status"] == "confirmed"
    assert any(l["kind"] == "self_transfer" for l in row["firma"])
    d317 = next(i for i in st["items"] if i["id"] == "d317")
    assert d317["own_transfer"] is False and d317["self_transfer"] is None
    zen.self_transfer_unconfirm("bf59", user=U)
    assert "bf59" not in _smap(env)
    assert migrated.execute("SELECT COUNT(*) FROM audit_log WHERE entity_type='zm_self_transfer'").fetchone()[0] == 2


def test_confirm_refusals(env):
    zen = env["zen"]
    mk = lambda tid, d, a, **kw: zen.SelfTransferConfirm(tx_id=tid, note="проверка",
                                                         expected=zen.SelfTransferExpected(date=d, amount=a), **kw)
    cases = [(mk("bf59", "2026-12-06", 4500), 409),           # tx_changed
             (mk("t_out", "2026-12-09", 2000), 409),          # посторонний получатель
             (mk("g_in", "2026-12-04", 1500), 400),           # заграничный счёт
             (mk("nope", "2026-12-04", 1), 404),
             (mk("d317", "2026-12-10", 10000, pair_tx_id="bf59"), 409)]  # пара той же стороны/суммы — нет
    for body, code in cases:
        with pytest.raises(HTTPException) as e:
            zen.self_transfer_confirm(body, user=U)
        assert e.value.status_code == code, body.tx_id


def test_business_inbox_skips_confirmed_and_auto(env):
    zen, exp = env["zen"], env["exp"]
    ids = lambda: {i["id"] for i in exp.inbox(source="zen", date_from="2026-12-01", date_to="2026-12-12",
                                              search=None, amount_min=None, amount_max=None, show_dismissed=False,
                                              transaction_id=None, limit=200, user=U)["items"]}
    before = ids()
    assert "s_out" in before and "p_out" not in before
    zen.self_transfer_confirm(zen.SelfTransferConfirm(tx_id="s_out", note="Юра подтвердил",
                              expected=zen.SelfTransferExpected(date="2026-12-08", amount=3000)), user=U)
    assert "s_out" not in ids()


def test_named_pair_confirmed_symmetrically(env):
    """review_lite 13.12: pair_tx_id метит обе ноги — вторая не остаётся в разноске."""
    zen, exp = env["zen"], env["exp"]
    ids = lambda: {i["id"] for i in exp.inbox(source="zen", date_from="2026-12-01", date_to="2026-12-12",
                                              search=None, amount_min=None, amount_max=None, show_dismissed=False,
                                              transaction_id=None, limit=200, user=U)["items"]}
    zen.self_transfer_confirm(zen.SelfTransferConfirm(tx_id="s_out", note="Юра подтвердил", pair_tx_id="s_in",
                              expected=zen.SelfTransferExpected(date="2026-12-08", amount=3000)), user=U)
    m = _smap(env)
    assert m["s_in"]["status"] == "confirmed" and m["s_in"]["pair_id"] == "s_out"
    assert m["s_out"]["pair_id"] == "s_in"
    assert not {"s_out", "s_in"} & ids()
    st = zen.get_statement("2026-12-01", "2026-12-12", None, None, None, None, 0, 500, user=U)
    assert next(i for i in st["items"] if i["id"] == "s_in")["own_transfer"] is True
    # вторая нога уже занята — ни отдельным подтверждением, ни чужой парой
    with pytest.raises(HTTPException) as e:
        zen.self_transfer_confirm(zen.SelfTransferConfirm(tx_id="s_in", note="повтор",
                                  expected=zen.SelfTransferExpected(date="2026-12-08", amount=3000)), user=U)
    assert e.value.status_code == 409
    # снятие по второй ноге снимает всю запись
    zen.self_transfer_unconfirm("s_in", user=U)
    m = _smap(env)
    assert "s_in" not in m and "s_out" not in m
    assert "s_out" in ids()  # разноска расходов — только списания


def test_unconfirm_respects_visibility(env, migrated):
    """review_lite 13.12: узкий доступ не снимает подтверждение по скрытой строке и
    получает тот же 404, что и на отсутствующей записи."""
    zen = env["zen"]
    narrow = {"email": "buh@example.com", "role": "admin"}
    migrated.execute("INSERT INTO zm_self_transfer (tx_id, note, created_by) VALUES ('g_in', 'владелец', 'owner')")
    migrated.commit()
    for tid in ("g_in", "nope"):
        with pytest.raises(HTTPException) as e:
            zen.self_transfer_unconfirm(tid, user=narrow)
        assert e.value.status_code == 404
    assert migrated.execute("SELECT COUNT(*) FROM zm_self_transfer WHERE tx_id='g_in'").fetchone()[0] == 1
    zen.self_transfer_unconfirm("g_in", user=U)
    assert migrated.execute("SELECT COUNT(*) FROM zm_self_transfer WHERE tx_id='g_in'").fetchone()[0] == 0


def _confirmed(migrated, *pairs):
    migrated.execute("DELETE FROM zm_self_transfer")
    migrated.executemany("INSERT INTO zm_self_transfer (tx_id, pair_tx_id, note, created_by)"
                         " VALUES (?, ?, 'наследие', 'owner')", pairs)
    migrated.commit()


@pytest.mark.parametrize("tid", ["p_out", "p_in"])
def test_unconfirm_mutual_pair_removes_both(env, migrated, tid):
    """review_lite 02.01: X с парой P и P с парой X — отказ срабатывал по обеим сторонам."""
    _confirmed(migrated, ("p_out", "p_in"), ("p_in", "p_out"))
    env["zen"].self_transfer_unconfirm(tid, user=U)
    assert env["st"].load_confirmed(migrated) == {}


def test_unconfirm_refusal_instruction_is_doable(env, migrated):
    """Инструкция из 409 («снимите лишние, затем эту») проходится до конца."""
    zen = env["zen"]
    for pairs in ([("a_in1", "a_out"), ("a_in2", "a_out")],
                  [("a_out", None), ("a_in1", "a_out")],
                  [("a_out", "a_in1"), ("a_in1", "a_out"), ("a_in2", "a_out")]):
        _confirmed(migrated, *pairs)
        with pytest.raises(HTTPException) as e:
            zen.self_transfer_unconfirm("a_out", user=U)
        assert e.value.status_code == 409
        assert migrated.execute("SELECT COUNT(*) FROM zm_self_transfer").fetchone()[0] == len(pairs)
        for extra in [t for t in e.value.detail["tx_ids"] if t != "a_out"]:
            zen.self_transfer_unconfirm(extra, user=U)
        if "a_out" in env["st"].load_confirmed(migrated):
            zen.self_transfer_unconfirm("a_out", user=U)
        assert env["st"].load_confirmed(migrated) == {}


def test_unconfirm_ambiguity_hidden_from_narrow_access(env, migrated):
    """Задвоение по скрытой строке узкому доступу — 404 без tx_ids, а не 409."""
    _confirmed(migrated, ("g_in", None), ("g_out", "g_in"))
    with pytest.raises(HTTPException) as e:
        env["zen"].self_transfer_unconfirm("g_in", user={"email": "buh@example.com", "role": "admin"})
    assert (e.value.status_code, e.value.detail) == (404, "подтверждения нет")
    assert migrated.execute("SELECT COUNT(*) FROM zm_self_transfer").fetchone()[0] == 2


def test_statement_search_folds_cyrillic_case(env):
    """SQLite LIKE не сворачивает регистр кириллицы: «юрий» и «платёжный» давали пустую выписку."""
    zen = env["zen"]

    def ids(**kw):
        args = {"account": None, "direction": None, "currency": None, "search": None, **kw}
        return {i["id"] for i in zen.get_statement("2026-12-01", "2026-12-12", offset=0, limit=500, user=U, **args)["items"]}

    assert ids(search="эдуард") == {"t_out"}
    assert ids(search="нет такого") == set()
    assert ids(account="платёжный СЧЁТ") == ids(account="Платёжный счёт") != set()
    feed = zen.get_transactions(month="2026-12", account="платёжный счёт", search="эдуард", currency=None, limit=50, user=U)
    assert feed == []
    feed = zen.get_transactions(month="2026-12", account=None, search="эдуард", currency=None, limit=50, user=U)
    assert [r["id"] for r in feed] == ["t_out"]

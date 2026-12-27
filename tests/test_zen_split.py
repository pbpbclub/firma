"""Одна выплата ZenMoney → существующий расход + новый расход + оплата за мастера (поручение Баффета 24.12.2026)."""
import asyncio
import importlib.util as iu
import json
import os
import sqlite3
import sys

import pytest
from fastapi import HTTPException

MCP = os.environ.get("FIRMA_MCP_PATH", "/opt/ai-os/services/firma_mcp.py")
U = {"email": "yuranek@pbpb.club", "role": "admin"}
TX, TX2 = "tx-10500", "tx-8000"
E1, E2 = "exp-1400", "exp-8000"


@pytest.fixture
def env(migrated, tmp_path, monkeypatch):
    import db
    import zm_scope
    zen = tmp_path / "zenmoney.db"
    z = sqlite3.connect(zen)
    z.execute("CREATE TABLE zm_links (zm_tx_id TEXT, order_id TEXT, contractor_name TEXT, note TEXT)")
    z.execute("CREATE TABLE zm_transactions (id TEXT PRIMARY KEY, date TEXT, income REAL, outcome REAL, income_account TEXT,"
              " outcome_account TEXT, payee TEXT, comment TEXT, tags TEXT, deleted INTEGER DEFAULT 0, changed INTEGER)")
    z.execute("CREATE TABLE zm_accounts (id TEXT PRIMARY KEY, title TEXT, type TEXT, balance REAL, archive INTEGER)")
    z.execute("INSERT INTO zm_accounts VALUES ('acc','Тест Black','card',0,0)")
    z.executemany("INSERT INTO zm_transactions (id,date,income,outcome,income_account,outcome_account,payee,tags) "
                  "VALUES (?,?,0,?,'Тест Black','Тест Black','Сергей У.','[]')",
                  [(TX, "2026-12-23", 10500), (TX2, "2026-12-17", 8000)])
    z.commit(); z.close()
    monkeypatch.setattr(db, "ZENMONEY_DB", zen)
    c = migrated
    c.execute("INSERT OR REPLACE INTO zm_account_meta (account_id,title,currency,visibility) VALUES ('acc','Тест Black','RUB','public')")
    for m in (("m-s", "Спектр"), ("m-m", "Малафеев")):
        c.execute("INSERT INTO masters (id, name) VALUES (?,?)", m)
    for o in (("o-88", "ORD-988"), ("o-98", "ORD-998"), ("o-47", "ORD-947"), ("o-77", "ORD-977")):
        c.execute("INSERT INTO orders (id, number, title, status) VALUES (?,?,'Заказ','in_production')", o)
    c.execute("INSERT INTO creditors (id,name,total,paid,status,order_id,closed_reason) VALUES ('c-47','Спектр',8000,0,'closed','o-47','recognized')")
    c.execute("INSERT INTO creditors (id,name,total,paid,status,order_id) VALUES ('c-98','Спектр',6000,0,'open','o-98')")
    for eid, oid, amt, cr in ((E1, "o-88", 1400, None), (E2, "o-47", 8000, "c-47")):
        c.execute("INSERT INTO expenses (id,order_id,title,amount,category,expense_date,source,master_id,settled_by,creditor_id)"
                  " VALUES (?,?,'Покраска',?,'work','2026-12-16','manual','m-s','none',?)", (eid, oid, amt, cr))
    c.commit()
    return c


def three(**over):
    new = dict(order_id="ORD-998", amount=6000, master_id="m-s", title="Покраска", category="work", creditor_id="c-98")
    return [dict(expense_id=E1, amount=1400), {**new, **over},
            dict(purpose="contractor_third_party", amount=3100, master_id="m-m", title="За Малафеева")]


def call(lines, tx=TX, amount=10500, **kw):
    from routers.zen_split import SplitZenIn, split_zen
    return split_zen(SplitZenIn(transaction_id=tx, expected_amount=amount, lines=lines, **kw), U)


def write(lines, **kw):
    p = call(lines, dry_run=True, **kw)
    return call(lines, preview_key=p["preview_key"], **kw)


def snap(c):
    return [[tuple(r) for r in c.execute(f"SELECT * FROM {t} ORDER BY id")] for t in ("expenses", "creditors", "master_ledger", "audit_log")]


def refused(c, error, lines, code=409, **kw):
    before = snap(c)
    with pytest.raises(HTTPException) as e:
        call(lines, dry_run=True, **kw)
    assert (e.value.detail["error"], e.value.status_code) == (error, code) and snap(c) == before


def out(c, mid):
    from routers.zen_split import _ledger
    return _ledger(c, mid)["money_out"]


def test_three_way_split_counts_every_rouble_once(env):
    before = snap(env)
    p = call(three(), dry_run=True)
    assert p["status"] == "preview" and snap(env) == before
    assert {x["order_number"]: (x["before"], x["after"]) for x in p["cost_fact"]} == {"ORD-988": (1400, 1400), "ORD-998": (0, 6000)}
    assert {x["name"]: x["paid_added"] for x in p["ledger"]} == {"Спектр": 7400, "Малафеев": 3100}
    with pytest.raises(HTTPException) as e:
        call(three())
    assert e.value.detail["error"] == "preview_changed" and snap(env) == before
    r = call(three(), preview_key=p["preview_key"])
    assert r["status"] == "allocated" and out(env, "m-s") == 7400 and out(env, "m-m") == 3100
    rows = {x["id"]: x for x in env.execute("SELECT * FROM expenses WHERE zenmoney_tx_id=?", (TX,))}
    assert len(rows) == 3 and sum(x["amount"] for x in rows.values()) == 10500
    assert rows[E1]["settled_by"] == "cash" and rows[E1]["group_id"] is None
    after = snap(env)
    assert call(three())["status"] == call(three(), dry_run=True)["status"] == "already_allocated" and snap(env) == after
    refused(env, "already_allocated_differently", [dict(expense_id=E1, amount=1400), three()[1] | {"amount": 9100}])


def test_group_rollback_then_resume(env):
    from routers.expenses import delete_group
    p = call(three(), dry_run=True)
    r = call(three(), preview_key=p["preview_key"])
    assert delete_group(r["group_id"])["deleted"] == 2
    q = call(three(), dry_run=True)
    assert [x["action"] for x in q["lines"]] == ["done", "create", "create"] and q["preview_key"] != p["preview_key"]
    assert call(three(), preview_key=q["preview_key"])["status"] == "allocated"
    assert out(env, "m-s") == 7400 and out(env, "m-m") == 3100


def test_part_of_accepted_work_and_other_order(env):
    from routers.orders import _plan_fact
    lines = [dict(expense_id=E2, order_id="ORD-947", amount=5000),
             dict(order_id="ORD-977", amount=3000, master_id="m-s", title="Покраска", category="work")]
    r = write(lines, tx=TX2, amount=8000)
    assert r["lines"][0]["unpaid_rest"] == 3000 and out(env, "m-s") == 8000
    assert _plan_fact(env, "o-47", 0, 0)["cost_fact"] == 8000 and _plan_fact(env, "o-77", 0, 0)["cost_fact"] == 3000
    rest = env.execute("SELECT * FROM expenses WHERE id=?", (r["lines"][0]["unpaid_rest_expense_id"],)).fetchone()
    assert (rest["amount"], rest["settled_by"], rest["zenmoney_tx_id"], rest["creditor_id"]) == (3000, "none", None, "c-47")
    assert call(lines, tx=TX2, amount=8000)["status"] == "already_allocated"


def test_refusals(env):
    refused(env, "sum_mismatch", three(amount=5000), 400)
    refused(env, "amount_changed", three(), amount=10000)
    refused(env, "tx_not_found", three(), 404, tx="nope")
    refused(env, "wrong_order", [dict(expense_id=E1, order_id="ORD-998", amount=1400), *three()[1:]])
    refused(env, "creditor_not_payable", [dict(expense_id=E1, amount=400), three()[1] | {"amount": 10100}])
    refused(env, "amount_exceeds_expense", [dict(expense_id=E1, amount=10500)])
    # не назвали уже заведённый неоплаченный расход — новая строка рядом с ним была бы дублем
    dup = dict(order_id="ORD-988", amount=10500, master_id="m-s", title="Покраска", category="work")
    refused(env, "possible_duplicate", [dup])
    assert call([{**dup, "allow_duplicate": True}], dry_run=True)["status"] == "preview"


def test_two_lines_share_one_obligation_limit(env):
    """Остаток обязательства (6 000) — один на все строки выплаты, а не на каждую."""
    def pair(a, b):
        new = three()[1]
        return [dict(expense_id=E1, amount=1400), new | {"amount": a, "title": "Грунт"}, new | {"amount": b},
                three()[2] | {"amount": 9100 - a - b}]
    refused(env, "creditor_not_payable", pair(4000, 4000))
    assert write(pair(4000, 2000))["status"] == "allocated"


@pytest.mark.parametrize("fix", [{"creditor_id": None}, {"category": "other"}, {"supplier": "Другой"}])
def test_repeat_with_changed_fields_is_not_already_allocated(env, fix):
    write(three())
    refused(env, "already_allocated_differently", three(**fix))
    assert call(three())["status"] == "already_allocated"


def test_exact_repeat_survives_later_link_and_edit(env):
    """Привязка к плану и смена категории другими ручками — не «разнесено иначе» (ревью 28.12.2026)."""
    from routers.obligation_links import LinkObligationsIn, link_obligations
    from routers.orders import ExpenseIn, update_expense
    lines = three(creditor_id=None)
    eid = write(lines)["lines"][1]["expense_id"]
    b = dict(order_id="o-98", links=[dict(creditor_id="c-98", expense_ids=[eid])])
    key = link_obligations(LinkObligationsIn(**b, dry_run=True), U)["preview_key"]
    link_obligations(LinkObligationsIn(**b, preview_key=key), U)
    e = dict(env.execute("SELECT * FROM expenses WHERE id=?", (eid,)).fetchone())
    assert e["creditor_id"] == "c-98"
    update_expense("o-98", eid, ExpenseIn(**{**{k: v for k, v in e.items() if k in ExpenseIn.model_fields}, "category": "other"}))
    assert call(lines)["status"] == "already_allocated"
    refused(env, "already_allocated_differently", three(creditor_id=None, category="delivery"))


@pytest.mark.parametrize("sql,error", [
    ("UPDATE expenses SET zenmoney_tx_id='z' WHERE id='exp-1400'", "expense_busy"),
    ("UPDATE expenses SET settled_by='advance' WHERE id='exp-1400'", "expense_busy"),
    ("UPDATE expenses SET settled_by='cash', amount=2000 WHERE id='exp-1400'", "partial_paid_expense"),
    ("UPDATE creditors SET zenmoney_tx_id='tx-10500' WHERE id='c-47'", "tx_not_in_queue"),
    ("INSERT INTO master_ledger (id,master_id,kind,amount,happened_at) VALUES ('l','m-m','third_party',3100,'2026-12-23')", "possible_duplicate"),
    ("UPDATE creditors SET paid=1000, status='partial', total=7000 WHERE id='c-98'", "cost_mismatch"),
    ("INSERT INTO estimate_sets (id,order_id,title,status,payment_type) VALUES ('s','o-98','Т','approved','transit')", None),
])
def test_already_counted_elsewhere(env, sql, error):
    env.execute(sql); env.commit()
    if error:
        refused(env, error, three())
    else:                       # транзит: две строки одной выплаты на заказ — вторая выпала бы из факта
        two = three(amount=3000) + [three()[1] | {"amount": 3000, "title": "Вторая", "creditor_id": None}]
        refused(env, "cost_mismatch", two)


def test_expense_already_cash_is_not_paid_twice(env):
    env.execute("UPDATE expenses SET settled_by='cash' WHERE id=?", (E1,)); env.commit()
    assert out(env, "m-s") == 1400
    write(three())
    assert out(env, "m-s") == 7400


def test_mcp_tools(env, tmp_path, monkeypatch):
    pytest.importorskip("mcp.server.mcpserver")
    import httpx
    from fastapi import FastAPI
    from auth import get_current_user
    from mcp.server.mcpserver.exceptions import ToolError
    from routers import masters, orders, zen_split
    app = FastAPI()
    for r, p in ((orders, "orders"), (masters, "masters"), (zen_split, "expenses")):
        app.include_router(r.router, prefix="/api/" + p)
    app.dependency_overrides[get_current_user] = lambda: U
    monkeypatch.setenv("FIRMA_TOKEN", "t")
    monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
    sp = iu.spec_from_file_location("firma_mcp_s", MCP)
    m = iu.module_from_spec(sp); sys.modules["firma_mcp_s"] = m; sp.loader.exec_module(m)
    real = m.client
    monkeypatch.setattr(m, "client", lambda: httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://t", headers=real().headers))

    def tool(name, **a):
        r = asyncio.run(m.server.call_tool(name, a))
        r = getattr(r, "structured_content", None) or json.loads(r.content[0].text)
        r = r.get("result", r)
        return (json.loads(r) if isinstance(r, str) else r)["data"]
    lines = [dict(expense_id=E1, order_id="ORD-988", amount=1400),
             dict(order_id="998", amount=6000, master_id="Спектр", title="Покраска", category="work", creditor_id="c-98"),
             dict(off_order="third_party", amount=3100, master_id="Малафеев", title="За Малафеева")]
    a = dict(transaction_id=TX, amount=10500, lines=lines)
    with pytest.raises(ToolError, match="не равна"):
        tool("preview_split_zenmoney_payout", **{**a, "lines": lines[:2]})
    with pytest.raises(ToolError, match="exp-1400"):
        tool("preview_split_zenmoney_payout", **{**a, "lines": [dict(
            order_id="988", amount=10500, master_id="Спектр", title="Покраска", category="work")]})
    key = tool("preview_split_zenmoney_payout", **a)["preview_key"]
    assert tool("split_zenmoney_payout", **a, preview_key=key)["record"]["details"]["status"] == "allocated"
    assert tool("split_zenmoney_payout", **a, preview_key=key)["repeated"] is True
    assert tool("preview_split_zenmoney_payout", **a)["status"] == "already_allocated"
    assert env.execute("SELECT COUNT(*) FROM expenses").fetchone()[0] == 4

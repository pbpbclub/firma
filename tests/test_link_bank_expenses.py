"""Привязка списания банка к нескольким существующим расходам (поручение Баффета 24.12.2026).

Живой случай: Temple ORD-047, Т-Банк 8717 на 16 636 ₽ = 7 588 + 9 048 — стекло заведено руками
двумя строками с обязательствами. FIRMA_MCP_PATH — прогнать черновик MCP до выкатки."""
import asyncio
import importlib.util as iu
import json
import os
import sqlite3
import sys

import pytest
from fastapi import HTTPException

MCP = os.environ.get("FIRMA_MCP_PATH", "/opt/ai-os/services/firma_mcp.py")
U = {"email": "t@t", "role": "admin"}
A, B = "aaaaaaaa-0000-4000-8000-000000000001", "aaaaaaaa-0000-4000-8000-000000000002"


@pytest.fixture
def env(migrated, tmp_path, monkeypatch):
    import db
    f = sqlite3.connect(db.FINANCE_DB)
    f.execute("CREATE TABLE transactions (id INTEGER PRIMARY KEY, bank TEXT, account TEXT, date TEXT, amount REAL,"
              " direction TEXT, counterparty TEXT, purpose TEXT, doc_num TEXT)")
    f.executemany("INSERT INTO transactions (id,bank,date,amount,direction,counterparty,purpose) VALUES (?,?,?,?,?,?,?)", [
        (8717, "tbank", "2026-10-27", 16636, "out", "ООО СТЕКЛО ЛЮКС", "Оплата по счету 119"),
        (8718, "tbank", "2026-10-28", 16636, "out", "ООО СТЕКЛО ЛЮКС", "Оплата по счету 120"),
        (8719, "tbank", "2026-10-28", 16636, "in", "ООО КЛИЕНТ", "Оплата")])
    f.commit(); f.close()
    zen = tmp_path / "zenmoney.db"
    z = sqlite3.connect(zen)
    z.execute("CREATE TABLE zm_links (zm_tx_id TEXT, order_id TEXT, contractor_name TEXT, note TEXT)")
    z.execute("CREATE TABLE zm_transactions (id TEXT PRIMARY KEY, date TEXT, income REAL, outcome REAL, income_account TEXT,"
              " outcome_account TEXT, payee TEXT, comment TEXT, tags TEXT, deleted INTEGER DEFAULT 0, changed INTEGER)")
    z.execute("CREATE TABLE zm_accounts (id TEXT PRIMARY KEY, title TEXT, type TEXT, balance REAL, archive INTEGER)")
    z.commit(); z.close()
    monkeypatch.setattr(db, "ZENMONEY_DB", zen)
    c = migrated
    c.execute("INSERT INTO orders (id, number, title, status) VALUES ('o-1','ORD-947','Temple','in_production')")
    c.execute("INSERT INTO orders (id, number, title, status) VALUES ('o-2','ORD-948','Другой','in_production')")
    for i, (eid, amt) in enumerate([(A, 7588), (B, 9048)]):
        c.execute("INSERT INTO creditors (id, name, total, paid, status, order_id) VALUES (?,?,?,0,'open','o-1')",
                  (f"c-{i}", "Стекло Люкс", amt))
        c.execute("INSERT INTO expenses (id, order_id, title, amount, category, expense_date, source, creditor_id)"
                  " VALUES (?,'o-1','Стекло',?,'material','2026-10-27','manual',?)", (eid, amt, f"c-{i}"))
    c.commit()
    return c


def link(ids=(A, B), tx="8717", amount=16636, order="ORD-947"):
    from routers.expenses import LinkBankExpenses, link_bank_expenses
    return link_bank_expenses(LinkBankExpenses(order_id=order, tx_id=tx, expense_ids=list(ids), expected_amount=amount), U)


def snap(c):
    return ([tuple(r) for r in c.execute("SELECT id, amount, creditor_id, group_id, finance_tx_id FROM expenses ORDER BY id")],
            [tuple(r) for r in c.execute("SELECT id, total, paid, status, finance_tx_id FROM creditors ORDER BY id")],
            c.execute("SELECT COUNT(*) FROM audit_log WHERE action='link'").fetchone()[0])


def refused(c, code, match, **kw):
    before = snap(c)
    with pytest.raises(HTTPException, match=match) as e:
        link(**kw)
    assert e.value.status_code == code and snap(c) == before


def test_link_keeps_cost_and_is_idempotent(env):
    from routers.expenses import expenses_map, inbox
    from routers.orders import _plan_fact
    before, fact = snap(env), _plan_fact(env, "o-1", 0, 0)["cost_fact"]
    r = link()
    assert r["status"] == "linked" and r["cost_fact"] == fact == 16636
    after = snap(env)
    assert [x[:4] for x in after[0]] == [x[:4] for x in before[0]] and after[1] == before[1] and after[2] == 2
    assert {x["expense_id"] for x in expenses_map()["bank:8717"]} == {A, B}
    assert not inbox(source="bank", date_from=None, date_to=None, search=None, amount_min=None, amount_max=None,
                     show_dismissed=False, transaction_id="8717", limit=1, user=U)["items"]
    assert link(ids=(B, A))["status"] == "already_linked" and snap(env) == after
    refused(env, 409, "другому набору", ids=(A,))
    refused(env, 409, "уже связан", tx="8718")


def test_refusals_change_nothing(env):
    refused(env, 409, "не равна", ids=(A,))
    refused(env, 409, "ожидалось", amount=16000)
    refused(env, 400, "поступление", tx="8719")
    refused(env, 404, "не найдена", tx="1")
    refused(env, 404, "Нет таких", order="ORD-948")
    refused(env, 400, "без повторов", ids=(A, A))


@pytest.mark.parametrize("sql,match", [
    ("UPDATE expenses SET zenmoney_tx_id='z' WHERE id=?", "уже связан"),
    ("UPDATE expenses SET group_id='g' WHERE id=?", "групповую"),
    ("UPDATE expenses SET payment_source='cash_fund' WHERE id=?", "кассы"),
    ("UPDATE expenses SET settled_by='none' WHERE id=?", "не деньгами"),
])
def test_busy_row(env, sql, match):
    env.execute(sql, (B,)); env.commit()
    refused(env, 409, match)


@pytest.mark.parametrize("sql", [
    "UPDATE creditors SET finance_tx_id='8717' WHERE id='c-0'",
    "INSERT INTO inbox_dismissed (tx_id, source, reason) VALUES ('8717','bank-out','x')",
])
def test_busy_or_hidden_transaction(env, sql):
    env.execute(sql); env.commit()
    refused(env, 409, "очереди разноски")


def test_transit_cost_guard(env):
    env.execute("INSERT INTO estimate_sets (id, order_id, title, status, payment_type) VALUES ('s','o-1','Т','approved','transit')")
    env.commit()
    refused(env, 409, "cost_would_change")


def test_mcp_tool(env, tmp_path, monkeypatch):
    pytest.importorskip("mcp.server.mcpserver")
    import httpx
    from fastapi import FastAPI
    from auth import get_current_user
    from mcp.server.mcpserver.exceptions import ToolError
    from routers import expenses, orders
    app = FastAPI()
    app.include_router(orders.router, prefix="/api/orders")
    app.include_router(expenses.router, prefix="/api/expenses")
    app.dependency_overrides[get_current_user] = lambda: U
    monkeypatch.setenv("FIRMA_TOKEN", "t")
    monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
    sp = iu.spec_from_file_location("firma_mcp_l", MCP)
    m = iu.module_from_spec(sp)
    sys.modules["firma_mcp_l"] = m
    sp.loader.exec_module(m)
    real = m.client
    monkeypatch.setattr(m, "client", lambda: httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://t", headers=real().headers))

    def call(name, **a):
        r = asyncio.run(m.server.call_tool(name, a))
        r = getattr(r, "structured_content", None) or json.loads(r.content[0].text)
        r = r.get("result", r)
        return (json.loads(r) if isinstance(r, str) else r)["data"]
    args = dict(transaction_id="8717", order_id="ORD-947", expense_ids=[A, B], amount=16636)
    with pytest.raises(ToolError, match="не равна"):
        call("link_bank_transaction_to_expenses", **{**args, "expense_ids": [A]})
    assert call("link_bank_transaction_to_expenses", **args)["record"]["details"]["status"] == "linked"
    assert call("link_bank_transaction_to_expenses", **args)["record"]["details"]["status"] == "already_linked"
    rows = call("get_allocation_map", direction="outgoing", transaction_id="8717")["rows"]
    assert {(r["expense_id"], r["amount"], r["matched_by"]) for r in rows} == {
        (A, 7588, "bank-reconcile"), (B, 9048, "bank-reconcile")}
    env.execute("UPDATE expenses SET finance_tx_id=NULL"); env.commit()
    assert call("link_bank_transaction_to_expenses", **args)["record"]["details"]["status"] == "linked"

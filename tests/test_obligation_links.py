"""Привязка существующих расходов к плановым строкам (поручение Баффета 24.12.2026). Живой случай — ORD-104.
FIRMA_MCP_PATH — прогнать черновик MCP до выкатки."""
import asyncio
import importlib.util as iu
import json
import os
import sys

import pytest
from fastapi import HTTPException

MCP = os.environ.get("FIRMA_MCP_PATH", "/opt/ai-os/services/firma_mcp.py")
U = {"email": "t@t", "role": "admin"}
PAYS = [("e-1", 54200, "work", "m-a"), ("e-2", 15800, "work", "m-a"), ("e-3", 30000, "work", "m-a"), ("e-4", 2898, "material", None)]
LINKS = [dict(creditor_id="c-pack", expense_ids=["e-1", "e-2", "e-3"], expected_rest=45000),
         dict(creditor_id="c-frame", expense_ids=["e-4"], expected_rest=19102)]


@pytest.fixture
def env(migrated):
    c = migrated
    c.executemany("INSERT INTO masters (id, name) VALUES (?,?)", [("m-a", "Александр Нержавейка"), ("m-b", "Другой")])
    c.executemany("INSERT INTO orders (id, number, title, status) VALUES (?,?,'Стол','in_production')", [("o-1", "ORD-904"), ("o-2", "ORD-905")])
    c.executemany("INSERT INTO creditors (id, name, total, paid, status, order_id) VALUES (?,?,?,0,'open',?)",
                  [("c-pack", "Пакет Александра", 145000, "o-1"), ("c-frame", "Металлокаркас", 22000, "o-1"), ("c-far", "Чужая", 9000, "o-2")])
    for eid, amt, cat, mid in PAYS:
        c.execute("INSERT INTO expenses (id, order_id, title, amount, category, expense_date, source, master_id, zenmoney_tx_id)"
                  " VALUES (?,'o-1','Оплата',?,?,'2026-12-20','manual',?,?)", (eid, amt, cat, mid, "zen-" + eid))
    c.commit()
    return c


def call(links=LINKS, order="ORD-904", **kw):
    from routers.obligation_links import LinkObligationsIn, link_obligations
    return link_obligations(LinkObligationsIn(order_id=order, links=links, **kw), U)


def snap(c, drop=()):
    out = []
    for t in ("expenses", "creditors", "master_ledger", "estimate_sets", "estimate_lines", "audit_log"):
        out.append([{k: v for k, v in dict(r).items() if k not in drop} for r in c.execute(f"SELECT * FROM {t} ORDER BY id")])
    return out


def refused(c, error, links=LINKS, code=409, **kw):
    before = snap(c)
    with pytest.raises(HTTPException) as e:
        call(links, **{"dry_run": True, **kw})
    assert (e.value.detail["error"], e.value.status_code) == (error, code) and snap(c) == before


def test_ord104(env):
    before = snap(env)
    p = call(dry_run=True)
    assert snap(env) == before and p["status"] == "preview"
    assert [(o["covered_before"], o["rest_before"], o["covered_after"], o["rest_after"]) for o in p["obligations"]] == [
        (0, 145000, 100000, 45000), (0, 22000, 2898, 19102)]
    assert (p["plan_rest_before"], p["plan_rest_after"], p["cost_fact"]) == (167000, 64102, 102898)
    r = call(preview_key=p["preview_key"])
    assert r["status"] == "linked"
    after = snap(env, drop=("creditor_id", "updated_at"))
    clean = [[{k: v for k, v in r.items() if k not in ("creditor_id", "updated_at")} for r in t] for t in before]
    assert after[:5] == clean[:5]                      # ничего, кроме creditor_id
    assert [r[0] for r in env.execute("SELECT status FROM creditors WHERE order_id='o-1'")] == ["open", "open"]
    assert env.execute("SELECT COUNT(*) FROM audit_log WHERE action='link'").fetchone()[0] == 4
    from routers.orders import _plan_fact
    assert _plan_fact(env, "o-1", 0, 0)["cost_fact"] == 102898
    done = snap(env)
    assert call()["status"] == "already_linked" and snap(env) == done


def test_key_required_and_stale(env):
    refused(env, "preview_changed", dry_run=False)
    key = call(dry_run=True)["preview_key"]
    env.execute("UPDATE expenses SET amount=2900 WHERE id='e-4'"); env.commit()
    refused(env, "preview_changed", [LINKS[0], {**LINKS[1], "expected_rest": None}], dry_run=False, preview_key=key)


@pytest.mark.parametrize("sql,error", [
    ("UPDATE expenses SET creditor_id='c-frame' WHERE id='e-1'", "expense_linked_elsewhere"),
    ("UPDATE expenses SET settled_by='none' WHERE id='e-1'", "expense_not_paid"),
    ("UPDATE expenses SET purpose='stock' WHERE id='e-1'", "expense_not_order_cost"),
    ("UPDATE creditors SET status='closed', closed_reason='recognized' WHERE id='c-pack'", "obligation_not_open"),
    ("UPDATE creditors SET total=99999 WHERE id='c-pack'", "over_plan"),
    ("UPDATE creditors SET paid=5000 WHERE id='c-pack'", "cost_would_change"),
    ("UPDATE creditors SET total=146000 WHERE id='c-pack'", "rest_mismatch"),
])
def test_refusals(env, sql, error):
    env.execute(sql); env.commit()
    refused(env, error)


def test_shape(env):
    refused(env, "empty_links", [], code=400)
    refused(env, "duplicate_ids", [LINKS[0], dict(creditor_id="c-frame", expense_ids=["e-1"])], code=400)
    refused(env, "not_in_order", [dict(creditor_id="c-far", expense_ids=["e-4"])], code=404)


def test_ledger_guard(env):
    """Ручная выплата лицевого счёта по той же строке: привязка расхода погасила бы её в ленте мастера."""
    env.execute("INSERT INTO master_ledger (id, master_id, kind, amount, happened_at, creditor_id, order_id)"
                " VALUES ('l-1','m-a','payment',7000,'2026-12-20','c-pack','o-1')")
    env.commit()
    refused(env, "ledger_would_change")


def test_neighbour_rest_is_shown(env):
    env.execute("INSERT INTO creditors (id, name, total, paid, status, order_id) VALUES ('c-n','Александр Нержавейка',50000,0,'open','o-1')")
    env.commit()
    p = call(dry_run=True)
    assert [(o["creditor_id"], o["rest_before"], o["rest_after"]) for o in p["other_obligations_changed"]] == [("c-n", 0, 50000)]


def test_mcp(env, tmp_path, monkeypatch):
    pytest.importorskip("mcp.server.mcpserver")
    import httpx
    from fastapi import FastAPI
    from auth import get_current_user
    from mcp.server.mcpserver.exceptions import ToolError
    from routers import obligation_links, orders
    app = FastAPI()
    app.include_router(orders.router, prefix="/api/orders")
    app.include_router(obligation_links.router, prefix="/api/expenses")
    app.dependency_overrides[get_current_user] = lambda: U
    monkeypatch.setenv("FIRMA_TOKEN", "t")
    monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
    sp = iu.spec_from_file_location("firma_mcp_o", MCP)
    m = iu.module_from_spec(sp)
    sys.modules["firma_mcp_o"] = m
    sp.loader.exec_module(m)
    real = m.client
    monkeypatch.setattr(m, "client", lambda: httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://t", headers=real().headers))

    def tool(name, **a):
        r = asyncio.run(m.server.call_tool(name, a))
        r = getattr(r, "structured_content", None) or json.loads(r.content[0].text)
        r = r.get("result", r)
        return (json.loads(r) if isinstance(r, str) else r)["data"]
    with pytest.raises(ToolError, match="остаток получился бы"):
        tool("preview_link_expenses_to_obligations", order_id="ORD-904", links=[{**LINKS[0], "expected_rest": 1}])
    p = tool("preview_link_expenses_to_obligations", order_id="ORD-904", links=LINKS)
    w = dict(order_id="ORD-904", links=LINKS, preview_key=p["preview_key"])
    assert tool("link_expenses_to_obligations", **w)["record"]["details"]["status"] == "linked"
    assert tool("link_expenses_to_obligations", **w)["repeated"]
    rows = {r["creditor_id"]: r for r in tool("get_order", order_id="ORD-904", include=["obligations"])["obligations"]["items"]}
    assert (rows["c-pack"]["paid"], rows["c-pack"]["remaining"], rows["c-frame"]["remaining"]) == (100000, 45000, 19102)

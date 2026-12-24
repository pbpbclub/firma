"""Сквозной прогон инструментов MCP «УПД и акты» на временной базе: инструмент → HTTP → роутер → SQLite.

FIRMA_MCP_PATH — прогнать черновик сервера до выкатки (как в tools/mcp_audit)."""
import asyncio
import importlib.util as iu
import json
import os
import sys

import httpx
import pytest

pytest.importorskip("mcp.server.mcpserver")
from test_closing_docs import BUYER, api  # noqa: E402,F401  — фикстура проверяет, что деньги не тронуты

MCP = os.environ.get("FIRMA_MCP_PATH", "/opt/ai-os/services/firma_mcp.py")


@pytest.fixture
def call(api, tmp_path, monkeypatch):  # noqa: F811
    from routers import orders
    api.app.include_router(orders.router, prefix="/api/orders")
    from routers import closing_docs
    api.app.include_router(closing_docs.router, prefix="/api/closing-docs")
    monkeypatch.setenv("FIRMA_TOKEN", "t")
    monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
    sp = iu.spec_from_file_location("firma_mcp_t", MCP)
    m = iu.module_from_spec(sp)
    sys.modules["firma_mcp_t"] = m
    sp.loader.exec_module(m)
    if not hasattr(m, "find_closing_docs"):
        pytest.skip("в этой версии сервера инструментов ещё нет")
    real = m.client

    def client():
        c = real()
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="http://t", headers=c.headers)
    monkeypatch.setattr(m, "client", client)

    def run(name, **a):
        r = asyncio.run(m.server.call_tool(name, a))
        r = getattr(r, "structured_content", None) or json.loads(r.content[0].text if hasattr(r, "content") else r[0][0].text)
        return r.get("result", r)["data"]
    run.m = m
    return run


def test_full_cycle(call, tmp_path):
    from mcp.server.mcpserver.exceptions import ToolError
    old = {"kind": "act", "number": "5", "doc_date": "2026-09-01", "external_id": "S-5", "buyer": {"name": "ООО «Ромашка»", "inn": BUYER},
           "lines": [{"title": "Работы", "qty": 1, "price": 30000}], "links": [{"order": "902", "amount": 10000}]}
    p = call("preview_import_closing_docs", source="sbis", docs=[old])
    assert p["counts"]["new"] == 1 and p["items"][0]["links"][0]["order_number"] == "ORD-902"
    r = call("import_closing_docs", source="sbis", docs=[old], preview_key=p["preview_key"])
    did = r["record"]["details"]["created"][0]["id"] if "details" in r["record"] else r["record"]["created"][0]["id"]
    assert call("preview_import_closing_docs", source="sbis", docs=[old])["counts"]["duplicate"] == 1
    d = call("get_closing_doc", doc_id=did)
    assert d["created_by"] == "t@t · warren" and d["unlinked"] == 20000
    d = call("link_closing_doc", doc_id=did, order_id="ORD-901", expected_version=d["row_version"])["document"]
    link = next(x for x in d["links"] if x["order_number"] == "ORD-901")
    d = call("unlink_closing_doc", doc_id=did, link_id=link["id"], expected_version=d["row_version"], reason="не тот заказ")["document"]
    d = call("restore_closing_doc", doc_id=did, link_id=link["id"], expected_version=d["row_version"])["document"]
    assert len(d["links"]) == 2
    with pytest.raises(ToolError, match="уже изменили"):
        call("update_closing_doc", doc_id=did, expected_version=1, edo_status="signed")
    d = call("update_closing_doc", doc_id=did, expected_version=d["row_version"], edo_status="signed")["document"]
    assert d["edo_status"] == "signed"
    d = call("void_closing_doc", doc_id=did, expected_version=d["row_version"], reason="проба")["document"]
    assert d["status"] == "void"
    d = call("restore_closing_doc", doc_id=did, expected_version=d["row_version"])["document"]

    n = call("create_closing_doc_draft", kind="upd", orders=[{"order": "ORD-901", "amount": 80000}], request_key="k1", basis="Договор 1",
             lines=[{"title": "Стол", "qty": 2, "price": 40000}])["document"]
    assert call("create_closing_doc_draft", kind="upd", orders=[{"order": "ORD-901", "amount": 80000}], request_key="k1", basis="Договор 1",
                lines=[{"title": "Стол", "qty": 2, "price": 40000}])["repeated"]
    a = dict(doc_id=n["id"], expected_version=n["row_version"], number="21", doc_date="2026-12-01")
    p = call("preview_issue_closing_doc", **a)
    assert p["can_issue"] and p["coverage"][0]["closed_after"] == 100000
    with pytest.raises(ToolError, match="предпросмотр"):
        call("issue_closing_doc", **a, preview_key="0" * 64)
    n = call("issue_closing_doc", **a, preview_key=p["preview_key"])["document"]
    assert n["status"] == "issued" and n["files"][0]["role"] == "issued"
    with pytest.raises(ToolError, match="создай его"):
        call("export_closing_doc_file", doc_id=n["id"], file_id=n["files"][0]["id"])
    (tmp_path / "ws" / "upd-private").mkdir(parents=True)
    x = call("export_closing_doc_file", doc_id=n["id"], file_id=n["files"][0]["id"])
    assert x["sha256_verified"] and os.path.getsize(x["path"]) == x["bytes"]
    assert call("export_closing_doc_file", doc_id=n["id"], file_id=n["files"][0]["id"])["already_exported"]
    v = call("create_closing_doc_revision", doc_id=n["id"], expected_version=n["row_version"])["document"]
    assert v["revision"] == 1 and v["id"] != n["id"]

    assert call("find_closing_docs", query="стол", order_id="901")["total_count"] == 2
    assert call("closing_docs_review", view="numbers")["upd"]["last"][0]["number"] == "21"
    assert call("closing_docs_review", view="coverage", order_id="ORD-901")["items"][0]["state"] == "covered"
    q = call("closing_docs_review", view="issues")
    x = next(i for i in q["items"] if i["type"] == "no_file")
    call("acknowledge_closing_doc_issue", issue_key=x["issue_key"], signature=x["signature"], reason="бумага у бухгалтера")
    assert "no_file" not in call("closing_docs_review", view="issues").get("counts", {})


def test_every_parameter_described(call):
    tools = [t for t in asyncio.run(call.m.server.list_tools()) if "closing_doc" in t.name]
    assert len(tools) == 17
    for t in tools:
        schema = getattr(t, "input_schema", None) or t.inputSchema
        bad = [k for k, v in schema["properties"].items() if not v.get("description")]
        assert not bad, (t.name, bad)

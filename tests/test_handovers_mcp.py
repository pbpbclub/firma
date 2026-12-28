"""Инструменты MCP «подтверждённая сдача»: инструмент → HTTP → роутер → временная база."""
import pytest

pytest.importorskip("mcp.server.mcpserver")
from test_closing_docs import api  # noqa: E402,F401
from test_closing_docs_mcp import call  # noqa: E402,F401
from test_handovers import TODAY  # noqa: E402


def test_цикл(call, api):  # noqa: F811
    from mcp.server.mcpserver.exceptions import ToolError
    from routers import handovers
    if not hasattr(call.m, "confirm_order_handover"):
        pytest.skip("в этой версии сервера инструментов ещё нет")
    api.app.include_router(handovers.router, prefix="/api/handovers")
    args = dict(order_id="ORD-902", handed_over_on=TODAY.isoformat(), confirm_source="yura", confirm_ref="Юра: «сдали сегодня»")

    def events(**k):
        return call("order_handovers", order_id="902", **k)["items"]
    assert events() == []
    call("confirm_order_handover", **args)
    call("confirm_order_handover", **args)
    e, = events()
    assert e["order_id"] == "o2" and e["confirmed_by"] == "t@t · warren" and e["confirm_source"] == "yura"
    with pytest.raises(ToolError, match="уже сдан целиком"):
        call("confirm_order_handover", **args, stage_key="s1", stage_title="Кухня")
    with pytest.raises(ToolError, match="Нужно подтверждение"):
        call("confirm_order_handover", **{**args, "confirm_ref": "———"})
    call("revoke_order_handover", event_id=e["id"], reason="Юра: не тот заказ")
    assert events() == [] and len(events(include_revoked=True)) == 1
    call("confirm_order_handover", **args)               # после отзыва — новое событие, не старый ответ журнала
    assert events()[0]["id"] != e["id"]

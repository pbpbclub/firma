"""Событие подтверждённой сдачи (28.12.2026): источник для YOS. Последний тест — с настоящим приёмником YOS."""
import importlib.util as iu
import sqlite3
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from test_closing_docs import MONEY, api  # noqa: F401 — фикстура сверяет хеш заказов и денег до/после

TODAY = datetime.now(ZoneInfo("Asia/Tbilisi")).date()
WATCH = Path("/opt/ai-os/tools/handover_watch.py")


@pytest.fixture
def ho(api):  # noqa: F811
    from routers import handovers, orders
    api.app.include_router(handovers.router, prefix="/h")
    api.app.include_router(orders.router, prefix="/orders")
    api.rows = lambda: [dict(r) for r in api.db.execute("SELECT * FROM handover_events ORDER BY rowid")]
    return api


def body(**k):
    return {"order_id": "ORD-902", "handed_over_on": TODAY.isoformat(), "confirm_source": "signed_act",
            "confirm_ref": "Акт приёмки № 5", **k}


def post(t, expect=200, **k):
    r = t.post("/h", json=body(**k))
    assert r.status_code == expect, r.text
    return r.json() if expect == 200 else r.json()["detail"]


def test_событие_по_контракту_и_повтор(ho):
    r = post(ho)
    e = r["event"]
    assert r["created"] and e["order_id"] == "o2" and e["stage_key"] == "order" and e["stage_title"] is None
    assert e["confirmed_by"] == "t@t · warren" and e["revoked_at"] is None
    datetime.strptime(e["created_at"], "%Y-%m-%d %H:%M:%S")
    again = post(ho, confirm_ref="другая ссылка")
    assert not again["created"] and again["event"]["id"] == e["id"] and again["differs"] == ["confirm_ref"]
    assert len(ho.rows()) == 1
    items = ho.get("/orders/ORD-902/timeline").json()["items"]
    assert [i["entity_type"] for i in items] == ["handover"]


@pytest.mark.parametrize("bad,code", [
    ({"confirm_ref": "  "}, "confirmation_required"), ({"confirm_ref": "—"}, "confirmation_required"),
    ({"handed_over_on": (TODAY + timedelta(days=1)).isoformat()}, "date_in_future"),
    ({"handed_over_on": "2026-12-27"}, "before_start"),
    ({"stage_key": "Кухня"}, "bad_stage_key"), ({"stage_key": "s1"}, "stage_title_required")])
def test_без_подтверждения_или_даты_события_нет(ho, bad, code):
    assert post(ho, 400, **bad)["code"] == code
    assert ho.rows() == []


@pytest.mark.parametrize("field", ["confirm_ref", "confirm_source", "handed_over_on"])
def test_обязательные_поля(ho, field):
    b = body()
    del b[field]
    assert ho.post("/h", json=b).status_code == 422
    assert ho.post("/h", json=body(confirm_source="payment")).status_code == 422
    assert ho.rows() == []


def test_этапы(ho):
    a = post(ho, stage_key="s1", stage_title="Кухня")
    assert post(ho, stage_key="s2", stage_title="Шкаф")["event"]["id"] != a["event"]["id"]
    assert post(ho, 409, stage_key="kitchen", stage_title=" кухня ")["code"] == "similar_stage"
    assert post(ho)["created"]                       # после этапов — заказ целиком
    assert post(ho, 409, stage_key="s3", stage_title="Стол")["code"] == "order_already_handed_over"
    assert post(ho, 409, order_id="ORD-903")["code"] == "order_cancelled"
    assert ho.post("/h", json=body(order_id="ORD-999")).status_code == 404


def test_отзыв_и_неизменность(ho):
    e = post(ho)["event"]
    assert ho.post(f"/h/{e['id']}/revoke", json={"reason": " "}).status_code == 400
    r = ho.post(f"/h/{e['id']}/revoke", json={"reason": "не тот заказ"}).json()
    assert r["revoked"] and r["event"]["revoke_reason"] == "не тот заказ"
    assert not ho.post(f"/h/{e['id']}/revoke", json={"reason": "ещё раз"}).json()["revoked"]
    assert ho.get("/h").json()["count"] == 0 and ho.get("/h?include_revoked=1").json()["count"] == 1
    e2 = post(ho)["event"]
    assert e2["id"] != e["id"]
    for sql in ("DELETE FROM handover_events", "UPDATE handover_events SET handed_over_on='2026-12-30'",
                "UPDATE handover_events SET revoked_at=NULL",
                "INSERT INTO handover_events (id,order_id,stage_key,handed_over_on,confirm_source,confirm_ref,confirmed_by) "
                "VALUES ('z','o2','order','2026-12-28','yura','слова','t')",
                "INSERT INTO handover_events (id,order_id,stage_key,handed_over_on,confirm_source,confirm_ref,confirmed_by) "
                "VALUES ('z','o2','s9','2026-12-28','yura','','t')"):
        with pytest.raises(sqlite3.IntegrityError):
            ho.db.execute(sql)
        ho.db.rollback()


def test_роль_агента_не_подтверждает(ho):
    from auth import get_current_user
    ho.app.dependency_overrides[get_current_user] = lambda: {"email": "mac@t", "role": "agent"}
    assert ho.post("/h", json=body()).status_code == 403


def test_оплата_статус_и_расчёты_события_не_создают(migrated, monkeypatch):
    """Настоящими ручками: оплатить целиком → завершить → закрыть расчёты. Миграции поверх истории — тоже пусто."""
    import db
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from auth import get_current_user
    from routers import orders
    monkeypatch.setattr(orders, "_transit_facts", lambda conn: {})
    migrated.execute("INSERT INTO orders (id, number, title, status, price_plan) VALUES ('o1','ORD-901','Т','in_production',1000)")
    migrated.commit()
    app = FastAPI()
    app.dependency_overrides[get_current_user] = lambda: {"email": "t@t", "role": "admin"}
    app.include_router(orders.router, prefix="/o")
    t = TestClient(app)
    assert t.post("/o/o1/payments", json={"amount": 1000, "paid_at": TODAY.isoformat()}).status_code < 300
    r = t.patch("/o/o1/status", json={"status": "completed"})
    assert r.status_code < 300, r.text
    r = t.post("/o/o1/settle", json={"note": "рассчитались"})
    assert r.status_code < 300, r.text
    db.ensure_handover_schema()
    assert migrated.execute("SELECT status FROM orders").fetchone()[0] == "completed"
    assert migrated.execute("SELECT COUNT(*) FROM handover_events").fetchone()[0] == 0


@pytest.mark.skipif(not WATCH.exists(), reason="приёмник YOS недоступен")
def test_приёмник_yos_видит_событие_один_раз(ho, tmp_path, monkeypatch):
    import db
    monkeypatch.syspath_prepend(str(WATCH.parent))
    sp = iu.spec_from_file_location("handover_watch_t", WATCH)
    w = iu.module_from_spec(sp)
    sp.loader.exec_module(w)
    sent = []
    monkeypatch.setattr(w, "SOURCE", Path(db.PRODUCTION_DB))
    monkeypatch.setattr(w, "LEDGER", tmp_path / "ledger.db")
    monkeypatch.setattr(w, "send", lambda e: sent.append((e["order_id"], e["stage_key"])) or "msg")
    assert w.run() == 0 and sent == []               # заказ completed и оплачен, события нет
    wrong = post(ho, stage_key="s1", stage_title="Кухня")["event"]
    ho.post(f"/h/{wrong['id']}/revoke", json={"reason": "ошиблись"})
    post(ho, stage_key="s2", stage_title="Шкаф")
    assert w.run() == 0 and w.run() == 0
    post(ho, stage_key="s2", stage_title="Шкаф")
    assert w.run() == 0
    assert sent == [("o2", "s2")]

"""Этап 2 прав бухгалтера (23.12.2026): прежнее значение — в журнале, «по просьбе» — рядом с автором.

Запросы идут через настоящую авторизацию (сервисный и обычный токен) на клоне схемы:
заголовок разбирает зависимость, прямой вызов обработчика этого не проверил бы.
"""
import json
import sqlite3
from urllib.parse import quote

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

ELENA = "Елена Юрьевна"
MAIL = "agent@example.test"


@pytest.fixture
def api(migrated, tmp_path, monkeypatch):
    import auth
    import db
    from routers import admin, customers, general_expenses, masters, orders, suppliers
    monkeypatch.setattr(auth, "AUTH_DB", tmp_path / "auth.db")
    auth.create_user(MAIL, "Агент", "x", role="admin")
    wiki = tmp_path / "analytics.db"
    w = sqlite3.connect(wiki)
    w.execute("CREATE TABLE contractors (id INTEGER PRIMARY KEY, name TEXT UNIQUE, type TEXT, specialization TEXT, "
              "status TEXT, pay_scheme TEXT, pay_rate REAL, pay_note TEXT, prepay_pct REAL, notes TEXT, "
              "mes_master_id TEXT, created_at TEXT, updated_at TEXT)")
    w.execute("INSERT INTO contractors (name, pay_note, mes_master_id) VALUES ('Мастер', 'старое условие', 'm-1')")
    w.commit(); w.close()

    def analytics():
        c = sqlite3.connect(wiki)
        c.row_factory = sqlite3.Row
        return c
    monkeypatch.setattr(masters, "get_analytics", analytics)
    monkeypatch.setattr(masters, "get_analytics_ro", analytics)

    c = db.get_production()
    c.execute("INSERT INTO orders (id, number, title) VALUES ('o-1', 'ORD-901', 'Тест')")
    c.execute("INSERT INTO expenses (id, order_id, title, amount, category, purpose) "
              "VALUES ('e-1', NULL, 'Аренда', 1000, 'other', 'overhead')")
    c.execute("INSERT INTO customers (id, name, phone) VALUES ('c-1', 'Клиент', '111')")
    c.execute("INSERT INTO masters (id, name, phone) VALUES ('m-1', 'Мастер', '222')")
    c.execute("INSERT INTO suppliers (id, name, phone) VALUES ('s-1', 'Поставщик', '333')")
    c.commit(); c.close()

    app = FastAPI()
    guard = [Depends(auth.get_current_user)]
    for prefix, mod in (("general-expenses", general_expenses), ("customers", customers), ("masters", masters),
                        ("suppliers", suppliers), ("orders", orders), ("admin", admin)):
        app.include_router(mod.router, prefix="/" + prefix, dependencies=guard)
    client = TestClient(app)
    client.svc = {"Authorization": "Bearer " + auth.create_service_token(
        agent="t", sub=MAIL, created_by=MAIL)["token"]}
    client.human = {"Authorization": "Bearer " + auth.create_token(MAIL)}
    return client


def log(entity_id):
    import db
    c = db.get_production()
    try:
        return [dict(r) for r in c.execute("SELECT * FROM audit_log WHERE entity_id = ? ORDER BY rowid", (entity_id,))]
    finally:
        c.close()


CASES = [
    ("patch", "/general-expenses/e-1", "e-1", {"amount": 1500}, "expense", "amount", 1000),
    ("put", "/customers/c-1", "c-1", {"phone": "999"}, "customer", "phone", "111"),
    ("patch", "/masters/m-1", "m-1", {"phone": "999"}, "master", "phone", "222"),
    ("patch", "/suppliers/s-1", "s-1", {"phone": "999"}, "supplier", "phone", "333"),
    ("patch", "/masters/m-1", "m-1", {"pay_note": "новое"}, "master", "pay_note", "старое условие"),
]


@pytest.mark.parametrize("method,url,eid,body,entity,field,old", CASES)
@pytest.mark.parametrize("on_behalf", [ELENA, None])
def test_прежнее_значение_в_журнале(api, method, url, eid, body, entity, field, old, on_behalf):
    headers = dict(api.svc, **({"X-Firma-On-Behalf": quote(on_behalf)} if on_behalf else {}))
    r = getattr(api, method)(url, json=body, headers=headers)
    assert r.status_code == 200, r.text
    rows = log(eid)
    assert len(rows) == 1
    row = rows[0]
    assert (row["entity_type"], row["action"], row["actor"], row["on_behalf"]) == (entity, "update", MAIL, on_behalf)
    assert json.loads(row["changes"])[field] == old
    assert field in row["summary"]
    # повтор без изменений журнал не засоряет
    assert getattr(api, method)(url, json=body, headers=headers).status_code == 200
    assert len(log(eid)) == 1


def test_по_просьбе_видно_в_журнале_и_истории_заказа(api):
    h = dict(api.svc, **{"X-Firma-On-Behalf": quote(ELENA)})
    x = api.post("/orders/o-1/extras", json={"title": "Доп", "price": 10}, headers=h).json()["id"]
    assert api.patch(f"/orders/o-1/extras/{x}", json={"price": 20, "expected": {"price": 10}}, headers=h).status_code == 200
    seen = api.get("/orders/o-1/timeline", headers=api.human).json()["items"]
    assert [(x["actor"], x["on_behalf"]) for x in seen] == [(MAIL, ELENA)]
    assert api.get("/admin/audit", headers=api.human).json()[0]["on_behalf"] == ELENA


def test_обычному_входу_поле_не_верим_и_оно_не_протекает(api):
    h = {"X-Firma-On-Behalf": quote(ELENA)}
    api.put("/customers/c-1", json={"phone": "1"}, headers=dict(api.svc, **h))
    api.put("/customers/c-1", json={"phone": "2"}, headers=dict(api.human, **h))
    api.put("/customers/c-1", json={"phone": "3"}, headers=api.svc)
    assert [r["on_behalf"] for r in log("c-1")] == [ELENA, None, None]


def test_отказ_не_оставляет_записи(api):
    assert api.patch("/general-expenses/e-1", json={"amount": 5, "expected_amount": 7}, headers=api.svc).status_code == 409
    assert api.patch("/masters/m-1", json={"role": "нет такой"}, headers=api.svc).status_code == 400
    assert log("e-1") == log("m-1") == []


def test_первая_установка_условий_без_пары_в_вики_в_журнале(api):
    import db
    c = db.get_production()
    c.execute("INSERT INTO masters (id, name) VALUES ('m-2', 'Новый')")
    c.commit(); c.close()
    h = dict(api.svc, **{"X-Firma-On-Behalf": quote(ELENA)})
    r = api.patch("/masters/m-2", json={"pay_scheme": "percent", "pay_rate": 10}, headers=h)
    assert r.status_code == 200 and r.json()["wiki_saved"] is True
    rows = log("m-2")
    assert [(x["actor"], x["on_behalf"], x["changes"]) for x in rows] == [(MAIL, ELENA, None)]
    assert "pay_rate" in rows[0]["summary"] and "pay_scheme" in rows[0]["summary"]


def test_сбой_журнала_не_выдаёт_потерянную_правку_за_сохранённую(api, monkeypatch, caplog):
    from routers import masters

    def broken(*a, **k):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(masters, "audit", broken)
    r = api.patch("/masters/m-1", json={"pay_note": "новое"}, headers=api.svc)
    assert r.status_code == 200 and r.json()["wiki_saved"] is False
    assert r.json()["wiki"]["pay_note"] == "старое условие"
    assert "не сохранена" in caplog.text
    assert log("m-1") == []


def test_чистка_заголовка():
    from audit import clean_on_behalf
    assert clean_on_behalf(quote(" Елена\n\tЮрьевна ")) == ELENA
    assert clean_on_behalf(None) is clean_on_behalf("%0A") is None
    assert len(clean_on_behalf("я" * 500)) == 80

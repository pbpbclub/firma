"""Аннулирование ошибочного черновика сметы (ТЗ Баффета 11.12.2026, кейс ORD-107):
POST /estimates/sets/{id}/void — expected, отказы при деньгах/обязательствах, план → 0, аудит."""
import pytest
from fastapi import HTTPException


@pytest.fixture
def env(migrated):
    import db
    c = db.get_production()
    c.execute("INSERT INTO orders (id, number, title, activity, brand, status, price_plan, cost_plan, archived) "
              "VALUES ('o-7','ORD-907','Дом','production','MèRA','estimate',780000,622561,0)")
    c.execute("INSERT INTO estimate_sets (id, order_id, title, status, created_at, updated_at) "
              "VALUES ('s-1','o-7','Смета','draft','2026-12-01','2026-12-01')")
    c.execute("INSERT INTO estimate_items (id, set_id, title, quantity, cost_total, sale_price) "
              "VALUES ('i-1','s-1','Дом',1,622561,780000)")
    c.execute("INSERT INTO estimate_lines (id, item_id, type, title, qty, unit_price, line_total) "
              "VALUES ('l-1','i-1','material','Брус',1,622561,622561)")
    c.commit(); c.close()
    from routers import estimates
    return estimates


def _body(est, **exp):
    return est.VoidIn(expected=est.VoidExpected(**{"order_id": "o-7", **exp}), reason="ошибочно заведён")


def _q(sql, *a):
    import db
    c = db.get_production()
    try:
        return c.execute(sql, a).fetchall()
    finally:
        c.close()


def test_аннулирование_обнуляет_план_и_пишет_аудит(env):
    r = env.void_draft_set("s-1", _body(env, updated_at="2026-12-01"))
    assert r["plan"]["price_after"] == 0 and r["plan"]["cost_after"] == 0
    assert r["order"]["price_plan"] == 0 and r["order"]["debt"] == 0
    assert not _q("SELECT 1 FROM estimate_sets WHERE id='s-1'")
    assert not _q("SELECT 1 FROM estimate_items WHERE set_id='s-1'")
    assert not _q("SELECT 1 FROM estimate_lines WHERE id='l-1'")
    a = _q("SELECT action, summary, changes FROM audit_log WHERE entity_id='s-1'")
    assert a and a[0]["action"] == "delete" and "o-7" in a[0]["changes"]


def test_гонка_и_чужой_заказ_409(env):
    for exp in ({"updated_at": "2026-11-30"}, {"order_id": "o-x"}):
        with pytest.raises(HTTPException) as e:
            env.void_draft_set("s-1", _body(env, **exp))
        assert e.value.status_code == 409 and e.value.detail["code"] == "estimate_changed"
    assert _q("SELECT 1 FROM estimate_sets WHERE id='s-1'")


def test_утверждённую_нельзя(env):
    import db
    c = db.get_production(); c.execute("UPDATE estimate_sets SET status='approved' WHERE id='s-1'"); c.commit(); c.close()
    with pytest.raises(HTTPException) as e:
        env.void_draft_set("s-1", _body(env))
    assert e.value.status_code == 409


def test_обязательства_блокируют(env):
    import db
    c = db.get_production()
    c.execute("INSERT INTO creditors (id, name, total, paid, status, order_id, estimate_line_id) "
              "VALUES ('c-1','Брус',622561,0,'open','o-7','l-1')")
    c.commit(); c.close()
    with pytest.raises(HTTPException) as e:
        env.void_draft_set("s-1", _body(env))
    assert e.value.detail["code"] == "estimate_has_obligations"
    assert _q("SELECT 1 FROM estimate_sets WHERE id='s-1'")


@pytest.mark.parametrize("sql", [
    "INSERT INTO payments (id, order_id, amount, paid_at) VALUES ('p','o-7',100,'2026-12-02')",
    "INSERT INTO expenses (id, order_id, title, amount, category, expense_date, source) "
    "VALUES ('e','o-7','Брус',100,'material','2026-12-02','manual')"])
def test_деньги_по_заказу_блокируют_последнюю_смету(env, sql):
    import db
    c = db.get_production(); c.execute(sql); c.commit(); c.close()
    with pytest.raises(HTTPException) as e:
        env.void_draft_set("s-1", _body(env))
    assert e.value.detail["code"] == "order_has_money"


def test_вторая_смета_остаётся_и_задаёт_план(env):
    import db
    c = db.get_production()
    c.execute("INSERT INTO estimate_sets (id, order_id, title, status, created_at, updated_at) "
              "VALUES ('s-2','o-7','Проект','draft','2026-12-05','2026-12-05')")
    c.execute("INSERT INTO estimate_items (id, set_id, title, quantity, cost_total, sale_price) "
              "VALUES ('i-2','s-2','Проект',1,0,150000)")
    c.execute("INSERT INTO payments (id, order_id, amount, paid_at) VALUES ('p','o-7',100,'2026-12-02')")
    c.commit(); c.close()
    r = env.void_draft_set("s-1", _body(env))
    assert r["plan"]["sets_left"] == 1 and r["plan"]["cost_after"] == 0

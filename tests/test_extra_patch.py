"""PATCH допработы: частичная правка, защита от гонки (expected), след в истории заказа."""
import pytest
from fastapi import HTTPException


@pytest.fixture
def ex(migrated):
    import db
    c = db.get_production()
    c.execute("INSERT INTO orders (id, number, title) VALUES ('o-1','ORD-901','Тест')")
    c.execute("INSERT INTO order_extras (id, order_id, title, price, cost, note) "
              "VALUES ('x-1','o-1','Светильник',15000,11500,'заметка')")
    c.commit(); c.close()
    from routers import orders
    return orders


def _audit():
    import db
    c = db.get_production()
    try:
        return [dict(r) for r in c.execute("SELECT * FROM audit_log WHERE entity_id='o-1'")]
    finally:
        c.close()


def test_правит_только_присланное_и_пишет_журнал(ex):
    out = ex.patch_extra("ORD-901", "x-1", ex.ExtraPatch(
        price=14000, expected=ex.ExtraExpected(price=15000, cost=11500)))
    assert (out["price"], out["cost"], out["title"], out["note"]) == (14000, 11500, "Светильник", "заметка")
    assert out["changed"] == ["price"]
    a = _audit()
    assert len(a) == 1 and "15000" in a[0]["summary"] and "14000" in a[0]["summary"]
    assert '"price": 15000' in a[0]["changes"]


def test_гонка_даёт_409_и_ничего_не_пишет(ex):
    with pytest.raises(HTTPException) as e:
        ex.patch_extra("o-1", "x-1", ex.ExtraPatch(price=14000, expected=ex.ExtraExpected(price=20300)))
    assert e.value.status_code == 409 and e.value.detail["code"] == "extra_changed"
    assert e.value.detail["current"]["price"] == 15000
    assert ex._extras_list(__import__("db").get_production(), "o-1")[0]["price"] == 15000
    assert _audit() == []


def test_переименование_и_без_изменений(ex):
    out = ex.patch_extra("o-1", "x-1", ex.ExtraPatch(title="  Монтажи  "))
    assert out["title"] == "Монтажи"
    out = ex.patch_extra("o-1", "x-1", ex.ExtraPatch(title="Монтажи", price=15000))
    assert out["changed"] == [] and len(_audit()) == 1


@pytest.mark.parametrize("body,code", [({}, 400), ({"price": -1}, 400), ({"title": " "}, 400)])
def test_отказы(ex, body, code):
    with pytest.raises(HTTPException) as e:
        ex.patch_extra("o-1", "x-1", ex.ExtraPatch(**body))
    assert e.value.status_code == code


def test_чужой_заказ_404(ex):
    import db
    c = db.get_production()
    c.execute("INSERT INTO orders (id, number, title) VALUES ('o-2','ORD-902','Другой')"); c.commit(); c.close()
    with pytest.raises(HTTPException) as e:
        ex.patch_extra("o-2", "x-1", ex.ExtraPatch(price=1))
    assert e.value.status_code == 404

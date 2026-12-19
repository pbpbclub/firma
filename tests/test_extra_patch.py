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


def test_между_сверкой_expected_и_записью_никто_не_вклинится(ex):
    """Чужая запись в момент сверки: либо ждёт блокировку, либо была бы молча затёрта."""
    import sqlite3
    import db
    blocked = []

    class Expected:
        price, cost = 15000, None

        @property
        def title(self):   # читается уже ПОСЛЕ SELECT строки и ДО UPDATE
            c = sqlite3.connect(db.PRODUCTION_DB, timeout=0)
            try:
                c.execute("UPDATE order_extras SET price = 20300 WHERE id = 'x-1'")
                c.commit()
                blocked.append(False)
            except sqlite3.OperationalError as e:
                assert "locked" in str(e)
                blocked.append(True)
            finally:
                c.close()
            return None

    body = ex.ExtraPatch.model_construct(_fields_set={"price", "expected"}, price=14000, expected=Expected())
    assert ex.patch_extra("o-1", "x-1", body)["price"] == 14000
    assert blocked == [True]
    # Второй PATCH с тем же expected получает 409, а не затирает цену первого.
    with pytest.raises(HTTPException) as e:
        ex.patch_extra("o-1", "x-1", ex.ExtraPatch(price=13000, expected=ex.ExtraExpected(price=15000)))
    assert e.value.status_code == 409
    # Отказ не оставил блокировку записи.
    assert ex.patch_extra("o-1", "x-1", ex.ExtraPatch(price=13000))["price"] == 13000

"""Цена позиции, пропавшей из прайса (решение Юры 23.12.2026, docs/code_rules.md).

Остаётся последняя известная цена с пометкой «нет в прайсе с …»; действующая цена
другого поставщика всегда главнее; вся история наружу не отдаётся."""
import sqlite3

import pytest

@pytest.fixture
def mat(tmp_path, monkeypatch):
    """materials.db: у ВРЭП прайсы 1/2/3 декабря, у Металлинвеста — 1 и 5 ноября."""
    path = tmp_path / "materials.db"

    def connect():
        c = sqlite3.connect(path)
        c.row_factory = sqlite3.Row
        return c

    c = connect()
    c.executescript("""
        CREATE TABLE prices (id INTEGER PRIMARY KEY, supplier TEXT, name TEXT, unit TEXT,
                             price REAL, price_date TEXT, UNIQUE (supplier, name, price_date));
        CREATE TABLE links (supplier TEXT, supplier_name TEXT, code TEXT);
        CREATE TABLE catalog (code TEXT PRIMARY KEY, title TEXT, unit TEXT, mine INTEGER DEFAULT 0);
        INSERT INTO catalog VALUES ('LIVE','Живая','м',0), ('GONE','Пропала','м',0), ('MIX','Смесь','м',0),
                                   ('GONE2','Пропала у двух','м',0), ('NONE','Без цен','м',0);
        INSERT INTO links VALUES ('vrep','live','LIVE'), ('vrep','gone','GONE'),
            ('metplus','mix','MIX'), ('vrep','mix','MIX'),
            ('metplus','g2','GONE2'), ('vrep','g2','GONE2');
        INSERT INTO prices (supplier,name,unit,price,price_date) VALUES
            ('vrep','live','м',90,'2026-12-01'), ('vrep','live','м',95,'2026-12-02'), ('vrep','live','м',100,'2026-12-03'),
            ('vrep','gone','м',110,'2026-12-01'),
            ('metplus','mix','м',10,'2026-11-01'), ('vrep','mix','м',200,'2026-12-03'),
            ('metplus','g2','м',5,'2026-11-01'), ('vrep','g2','м',50,'2026-12-02'),
            ('metplus','other','м',1,'2026-11-05');
    """)
    c.commit()
    c.close()
    import routers.estimates as est
    import routers.materials as m
    monkeypatch.setattr(m, "get_materials", connect)
    monkeypatch.setattr(est, "get_materials", connect)
    return connect


def _offers(mat, code):
    from routers.materials import _supplier_prices
    c = mat()
    try:
        return _supplier_prices(c, code)
    finally:
        c.close()


def test_позиция_в_последнем_прайсе(mat):
    [o] = _offers(mat, "LIVE")   # одна строка, а не история из трёх
    assert (o["price"], o["price_date"]) == (100, "2026-12-03")
    assert (o["price_stale"], o["missing_since"], o["price_note"]) == (False, None, None)


def test_позиция_пропала(mat):
    """Дата пропажи — ПЕРВЫЙ прайс без позиции (02.12), а не последний (03.12)."""
    [o] = _offers(mat, "GONE")
    assert (o["price"], o["price_stale"], o["missing_since"]) == (110, True, "2026-12-02")
    assert o["price_note"] == "нет в прайсе с 02.12.2026"


def test_пропала_у_одного_есть_у_другого(mat):
    """Действующая 200 главнее пропавшей 10, старая остаётся в списке с пометкой."""
    live, old = _offers(mat, "MIX")
    assert (live["supplier"], live["price"], live["price_stale"]) == ("vrep", 200, False)
    assert (old["supplier"], old["price"], old["price_note"]) == ("metplus", 10, "нет в прайсе с 05.11.2026")


def test_пропала_у_обоих_основная_самая_свежая(mat):
    assert [o["price"] for o in _offers(mat, "GONE2")] == [50, 5]


def test_дату_пропажи_не_определить(mat):
    from routers.materials import _stale_marks
    assert _stale_marks("2026-12-01", []) == {
        "price_stale": True, "missing_since": None, "price_note": "последняя цена от 01.12.2026"}


def test_цена_null_в_последнем_прайсе_это_пропажа(mat):
    c = mat()
    c.execute("INSERT INTO prices (supplier,name,price,price_date) VALUES ('vrep','gone',NULL,'2026-12-03')")
    c.commit()
    c.close()
    [o] = _offers(mat, "GONE")
    assert (o["price"], o["missing_since"]) == (110, "2026-12-02")


def test_поиск_отдаёт_пометку(mat):
    from fastapi import HTTPException
    from routers.materials import material_prices, search_materials
    rows = {r["id"]: r for r in search_materials(limit=40)}
    assert rows["GONE"]["price"] == 110 and rows["GONE"]["price_stale"] is True
    assert rows["GONE"]["missing_since"] == "2026-12-02" and rows["GONE"]["no_price"] is False
    assert rows["MIX"]["price"] == 200 and rows["MIX"]["price_stale"] is False
    assert rows["NONE"]["no_price"] is True and rows["NONE"]["price_stale"] is False
    # у выбранного поставщика действующей нет — его последняя цена, но с пометкой
    met = {r["id"]: r for r in search_materials(limit=40, supplier="metplus")}
    assert met["MIX"]["price"] == 10 and met["MIX"]["price_note"] == "нет в прайсе с 05.11.2026"
    # «дешевле на N%» не считается против снятой с прайса цены
    assert material_prices("MIX")["cheaper_by_pct"] is None
    with pytest.raises(HTTPException) as e:
        search_materials(limit=40, supplier="нет такого")
    assert e.value.status_code == 400


def test_сверка_и_подбор_в_смете(mat, migrated):
    import db
    from routers.costing import cost_check
    from routers.estimates import price_check
    c = db.get_production()
    c.execute("PRAGMA foreign_keys=OFF")
    c.execute("INSERT INTO estimate_sets (id, order_id, title, status) VALUES ('s','o','С','draft')")
    c.execute("INSERT INTO estimate_items (id, set_id, title) VALUES ('i','s','Стол')")
    for lid, price, code, sup in [("live", 100, "LIVE", "vrep"), ("gone", 100, "GONE", "vrep"),
                                  ("mix", 10, "MIX", "metplus"), ("new", 0, "GONE", None)]:
        c.execute("INSERT INTO estimate_lines (id, item_id, type, title, qty, unit, unit_price, material_code, price_supplier)"
                  " VALUES (?,'i','material',?,1,'м',?,?,?)", (lid, lid, price, code, sup))
    c.commit()
    c.close()

    r = price_check("s")
    off = {o["line_id"]: o for o in r["off_list"]}
    assert set(off) == {"gone", "mix", "new"}
    assert off["gone"]["price_note"] == "нет в прайсе с 02.12.2026" and off["gone"]["current_price"] is None
    assert (off["mix"]["last_price"], off["mix"]["current_price"]) == (10, 200)
    risen = {x["line_id"]: x for x in r["risen"]}
    assert risen["gone"]["price_stale"] is True      # 100 → 110: последняя известная, не «сейчас»
    assert risen["mix"]["price_stale"] is False

    props = {l["line_id"]: l.get("proposal") for l in cost_check("s")["items"][0]["lines"]}
    assert props["new"]["unit_price"] == 110 and props["new"]["price_stale"] is True
    assert props["mix"]["unit_price"] == 200 and props["mix"]["price_stale"] is False

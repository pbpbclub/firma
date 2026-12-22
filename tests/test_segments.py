"""Классификация заказа и отчёт по направлениям (ТЗ Баффета 11.12.2026):
канон бренда MèRA, PATCH classification/terms с expected, GET /reports/segments, by_brand."""
import pytest
from fastapi import HTTPException


@pytest.fixture
def env(migrated):
    import db
    c = db.get_production()
    rows = [("o-1", "ORD-901", "production", "MèRA", "in_production", 100000),
            ("o-2", "ORD-902", "production", "pbpb", "completed", 40000),
            ("o-3", "ORD-903", "design", "pbpb", "completed", 0),
            ("o-4", "ORD-904", "transit", "Транзит", "completed", 50000)]
    for oid, num, act, br, st, price in rows:
        c.execute("INSERT INTO orders (id, number, title, activity, brand, status, price_plan, cost_plan, archived) "
                  "VALUES (?,?,?,?,?,?,?,0,0)", (oid, num, "Заказ " + num, act, br, st, price))
    pays = [("p1", "o-1", 60000, "2026-11-05"), ("p2", "o-2", 40000, "2026-11-10"),
            ("p3", "o-3", 17000, "2026-11-12"), ("p4", "o-4", 50000, "2026-10-01")]
    for pid, oid, amt, d in pays:
        c.execute("INSERT INTO payments (id, order_id, amount, paid_at) VALUES (?,?,?,?)", (pid, oid, amt, d))
    c.execute("INSERT INTO expenses (id, order_id, title, amount, category, expense_date, source, master_id) "
              "VALUES ('e1','o-1','Металл',20000,'material','2026-11-06','manual',NULL)")
    c.commit(); c.close()
    from routers import orders
    return orders


def _audit(oid):
    import db
    c = db.get_production()
    try:
        return [dict(r) for r in c.execute("SELECT * FROM audit_log WHERE entity_id=?", (oid,))]
    finally:
        c.close()


@pytest.mark.parametrize("raw,canon", [("MeRA", "MèRA"), ("mera", "MèRA"), (" MÈRA ", "MèRA"), ("Mera", "MèRA"),
                                       ("PBPB", "pbpb"), ("", None), (None, None), ("Транзит", "Транзит")])
def test_канон_бренда(raw, canon):
    from segments import brand_canon
    assert brand_canon(raw) == canon


@pytest.mark.parametrize("act,brand,seg", [("production", "MeRA", "mera_production"),
                                           ("production", "pbpb", "pbpb_catalog"),
                                           ("design", "MèRA", "mera_design"),
                                           ("transit", "pbpb", "transit"),
                                           ("design", "pbpb", "unclassified"),
                                           ("production", None, "unclassified")])
def test_сегмент(act, brand, seg):
    from segments import segment_of
    assert segment_of(act, brand) == seg


def test_миграция_сводит_дубли_бренда(migrated):
    import db
    c = db.get_production()
    c.execute("UPDATE brands SET name='MeRA' WHERE name='MèRA'")
    c.execute("INSERT INTO orders (id, number, title, brand) VALUES ('a','ORD-1','x','MeRA'),('b','ORD-2','y','mera')")
    c.commit(); c.close()
    db.ensure_brand_canon(); db.ensure_brand_canon()
    c = db.get_production()
    assert [r[0] for r in c.execute("SELECT name FROM brands WHERE name LIKE 'M%'")] == ["MèRA"]
    got = {r[0]: (r[1], r[2]) for r in c.execute(
        "SELECT o.id, o.brand, b.name FROM orders o LEFT JOIN brands b ON b.id=o.brand_id WHERE o.id IN ('a','b')")}
    assert got == {"a": ("MèRA", "MèRA"), "b": ("MèRA", "MèRA")}
    c.close()


def test_запись_бренда_канонизируется_и_проверяется(env):
    out = env.patch_classification("ORD-902", env.ClassificationPatch(
        brand="MeRA", expected=env.ClassificationExpected(activity="production", brand="pbpb")))
    assert out["order"]["brand"] == "MèRA" and out["order"]["segment"] == "mera_production"
    with pytest.raises(HTTPException) as e:
        env.patch_classification("ORD-902", env.ClassificationPatch(
            brand="Икея", expected=env.ClassificationExpected(activity="production", brand="MèRA")))
    assert e.value.status_code == 400


def test_переклассификация_design_с_аудитом(env):
    out = env.patch_classification("ORD-903", env.ClassificationPatch(
        brand="MèRA", expected=env.ClassificationExpected(activity="design", brand="pbpb")))
    assert out["changed"] == ["brand"] and out["order"]["segment"] == "mera_design"
    a = _audit("o-3")
    assert len(a) == 1 and "pbpb → MèRA" in a[0]["summary"] and "mera_design" in a[0]["summary"]


def test_классификация_гонка_409(env):
    with pytest.raises(HTTPException) as e:
        env.patch_classification("ORD-903", env.ClassificationPatch(
            brand="MèRA", expected=env.ClassificationExpected(activity="production", brand="pbpb")))
    assert e.value.status_code == 409 and e.value.detail["code"] == "classification_changed"
    assert e.value.detail["current"] == {"activity": "design", "brand": "pbpb"}
    assert _audit("o-3") == []


def test_цена_заказа_ORD066_кейс(env):
    out = env.patch_terms("ORD-903", env.TermsPatch(price_plan=17000, expected=env.TermsExpected(price_plan=0)))
    o = out["order"]
    assert (o["price_plan"], o["paid"], o["debt"]) == (17000, 17000, 0)
    assert len(_audit("o-3")) == 1
    with pytest.raises(HTTPException) as e:
        env.patch_terms("ORD-903", env.TermsPatch(price_plan=18000, expected=env.TermsExpected(price_plan=0)))
    assert e.value.status_code == 409 and e.value.detail["code"] == "terms_changed"
    assert e.value.detail["current"]["price_plan"] == 17000


def test_цена_со_сметой_отказ(env):
    import db
    c = db.get_production()
    c.execute("INSERT INTO estimate_sets (id, order_id, title, status) VALUES ('s1','o-2','Смета','approved')")
    c.commit(); c.close()
    with pytest.raises(HTTPException) as e:
        env.patch_terms("ORD-902", env.TermsPatch(price_plan=1, expected=env.TermsExpected(price_plan=40000)))
    assert e.value.status_code == 409 and e.value.detail["code"] == "price_from_estimate"


def test_отчёт_по_сегментам(env):
    import db
    from routers import segment_report
    c = db.get_production()
    try:
        r = segment_report.build(c, "2026-11-01", "2026-11-30")
    finally:
        c.close()
    g = {x["key"]: x for x in r["groups"]}
    assert g["mera_production"]["income"] == 60000 and g["mera_production"]["expense"] == 20000
    assert g["mera_production"]["profit"] == 40000 and g["mera_production"]["receivables"] == 40000
    assert g["pbpb_catalog"]["avg_check"] == 40000
    assert g["unclassified"]["income"] == 17000           # design+pbpb — дыра в разметке видна
    assert g["transit"]["income"] == 0 and g["transit"]["orders_count"] == 1   # платёж транзита в октябре
    assert g["transit"]["orders_paid"] == 0 and g["transit"]["avg_check"] is None
    assert r["operating"]["income"] == 117000
    c = db.get_production()
    try:
        r = segment_report.build(c, None, None, view="dds", group_by="activity")
    finally:
        c.close()
    assert r["transit"]["income"] == 50000 and r["operating"]["income"] == 117000
    assert r["all"]["income"] == 167000
    assert {x["key"] for x in r["groups"]} == {"production", "design", "transit"}
    assert "in_by_channel" in r["groups"][0]


def test_by_brand_канон_и_правило(env):
    import db
    c = db.get_production()
    c.execute("INSERT INTO orders (id, number, title, activity, brand, status, price_plan, archived) "
              "VALUES ('o-9','ORD-909','x','production','MeRA','draft',0,0)")
    c.commit(); c.close()
    from routers import finance
    rows = {r["brand"]: r for r in finance.finance_by_brand(split_design=True)}
    assert "MeRA" not in rows and rows["MèRA"]["orders_count"] == 2
    assert rows["Проектные работы"]["rule"].startswith("activity=design")


def _dds(**kw):
    import db
    from routers import segment_report
    c = db.get_production()
    try:
        return segment_report.build(c, "2026-11-01", "2026-11-30", view="dds", **kw)
    finally:
        c.close()


def test_dds_оплаченное_обязательство_не_в_unallocated(env):
    import db
    f = db.get_finance()
    f.execute("CREATE TABLE transactions (id INTEGER PRIMARY KEY, date, amount, direction)")
    f.executemany("INSERT INTO transactions VALUES (?,?,?,?)",
                  [(1, "2026-11-07", 5000, "out"), (2, "2026-11-08", 700, "out")])
    f.commit(); f.close()
    c = db.get_production()
    c.execute("INSERT INTO creditors (id, name, total, paid, status, order_id, finance_tx_id) "
              "VALUES ('c1','Мастер',5000,5000,'closed','o-1',1)")
    c.commit(); c.close()
    r = _dds()
    assert r["operating"]["undated_paid_obligations"] == 5000
    assert r["unallocated_bank"] == {"in": 0, "out": 700} and r["bank_unavailable"] is False


def test_dds_выписка_недоступна_с_признаком(env, caplog):
    r = _dds()                                           # finance.db без таблицы transactions
    assert r["unallocated_bank"] is None and r["bank_unavailable"] is True
    assert "finance.db недоступна" in caplog.text


@pytest.mark.parametrize("kw", [{"activity": "produktion"}, {"brand": "Merra"}])
def test_отчёт_неизвестный_фильтр_400(env, kw):
    with pytest.raises(HTTPException) as e:
        _dds(**kw)
    assert e.value.status_code == 400 and "допустимо" in e.value.detail


@pytest.mark.parametrize("kw", [{"activity": "design"}, {"activity": "unclassified"}, {"brand": "mera"},
                                {"brand": "Транзит"}, {"brand": "none"}])
def test_отчёт_известный_фильтр_проходит(env, kw):
    _dds(**kw)

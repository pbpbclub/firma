"""Признание работы поверх частичной оплаты и сегмент общих расходов (ТЗ Баффета 12.12.2026).

ORD-047: покраска принята на 15 000, 7 000 уже выплачено расходом с ZenMoney-ссылкой.
Себестоимость работы должна стать 15 000 (не 22 000), долг по ней — 8 000.
"""
import pytest
from fastapi import HTTPException


@pytest.fixture
def env(migrated):
    import db
    c = db.get_production()
    c.execute("INSERT INTO orders (id, number, title, status, activity, brand) "
              "VALUES ('o-1','ORD-947','Мебель','in_production','production','MèRA')")
    c.execute("INSERT INTO masters (id, name) VALUES ('m-1','Спектр-Колор')")
    c.execute("INSERT INTO expenses (id, order_id, title, amount, category, expense_date, source, master_id, "
              "zenmoney_tx_id, settled_by) VALUES ('e-paid','o-1','Покраска аванс',7000,'work','2026-12-11',"
              "'zenmoney','m-1','zen-1','cash')")
    c.commit(); c.close()


def _fact(oid="o-1"):
    import db
    c = db.get_production()
    try:
        from routers.orders import _plan_fact
        return _plan_fact(c, oid, 0, 0)
    finally:
        c.close()


def _balance():
    import db
    from routers.ledger import _entries, _totals
    c = db.get_production()
    try:
        m = dict(c.execute("SELECT * FROM masters WHERE id='m-1'").fetchone())
        return _totals(_entries(c, m))
    finally:
        c.close()


def _body(**kw):
    from routers.ledger import RecognizeWorkIn
    base = dict(order_id="ORD-947", master_id="m-1", total=15000, paid_expense_ids=["e-paid"],
                title="Покраска", work_date="2026-12-12", expected_paid=7000)
    base.update(kw)
    return RecognizeWorkIn(**base)


def test_признание_без_дубля_себестоимости(env):
    from routers.ledger import recognize_work
    assert _balance()["balance"] == -7000
    preview = recognize_work(_body(dry_run=True))
    assert preview["ledger"]["after"]["balance"] == 8000 and preview["creditor_id"] is None
    assert _balance()["balance"] == -7000                       # dry_run откатился
    res = recognize_work(_body())
    t = _balance()
    assert (t["accrued"], t["paid"], t["balance"], t["accepted"]) == (15000, 7000, 8000, 8000)
    assert res["rest_accepted"] == 8000 and res["order_cost_delta"] == 8000
    import db
    c = db.get_production()
    e = dict(c.execute("SELECT * FROM expenses WHERE id='e-paid'").fetchone())
    assert e["zenmoney_tx_id"] == "zen-1" and e["creditor_id"] == res["creditor_id"] and e["amount"] == 7000
    assert c.execute("SELECT SUM(amount) FROM expenses WHERE order_id='o-1'").fetchone()[0] == 15000
    c.close()
    pf = _fact()
    assert pf["cost_fact"] == 15000


def test_повтор_и_переплата_отказ(env):
    from routers.ledger import recognize_work
    recognize_work(_body())
    with pytest.raises(HTTPException) as ex:
        recognize_work(_body())
    assert ex.value.status_code == 409
    with pytest.raises(HTTPException) as ex:
        recognize_work(_body(total=5000, paid_expense_ids=[], expected_paid=7000))
    assert ex.value.status_code == 409                          # сумма выплат не та, что видел вызывающий


def test_сегмент_общего_расхода(env):
    from routers.general_expenses import create_general, update_general, GeneralExpenseIn, GeneralExpenseUpdate
    from routers.segment_report import build
    import db
    r = create_general(GeneralExpenseIn(title="Отклики Профи.ру", amount=1200, purpose="overhead",
                                        expense_date="2026-12-05", supplier="Профи.ру", segment="mera_design"))
    assert r["segment"] == "mera_design"
    with pytest.raises(HTTPException):
        create_general(GeneralExpenseIn(title="x", amount=1, purpose="overhead", segment="nope"))
    r2 = create_general(GeneralExpenseIn(title="Связь", amount=500, purpose="overhead", expense_date="2026-12-06",
                                         zenmoney_tx_id="zen-9"))
    out = update_general(r2["id"], GeneralExpenseUpdate(segment="mera_design", expected_segment=None))
    assert out["segment"] == "mera_design" and out["zenmoney_tx_id"] == "zen-9"
    with pytest.raises(HTTPException) as ex:
        update_general(r2["id"], GeneralExpenseUpdate(segment=None, expected_segment="pbpb_catalog"))
    assert ex.value.status_code == 409
    c = db.get_production()
    try:
        rep = build(c, "2026-12-01", "2026-12-31")
        g = {x["key"]: x for x in rep["groups"]}
        assert g["mera_design"]["general_expense"] == 1700 and g["mera_design"]["expense"] == 1700
        assert rep["operating"]["general_expense"] == 1700
        by_act = {x["key"]: x for x in build(c, "2026-12-01", "2026-12-31", group_by="activity")["groups"]}
        assert by_act["design"]["general_expense"] == 1700
        assert build(c, "2026-12-01", "2026-12-31", segment="pbpb_catalog")["all"]["general_expense"] == 0
    finally:
        c.close()

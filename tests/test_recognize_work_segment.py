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
    # сумма выплат не та, что видел вызывающий — до первого признания, иначе ответит дубль
    with pytest.raises(HTTPException) as ex:
        recognize_work(_body(total=5000, paid_expense_ids=[], expected_paid=7000))
    assert ex.value.status_code == 409 and ex.value.detail["error"] == "paid_changed"
    recognize_work(_body())
    with pytest.raises(HTTPException) as ex:
        recognize_work(_body())
    assert ex.value.status_code == 409
    with pytest.raises(HTTPException) as ex:
        recognize_work(_body(total=5000, paid_expense_ids=[], expected_paid=7000))
    assert ex.value.status_code == 409 and ex.value.detail["error"] == "work_already_recognized"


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


def test_сегмент_ровно_один_раз_и_банк_не_трогает(env, tmp_path, monkeypatch):
    """Поручение Баффета 12.12.2026 (fcde18e0ce7e): размеченный общий расход входит в сегментные
    ДДС и P&L ровно один раз, снятие сегмента его убирает, банковские dds/pl без группировки
    не меняются (они читают только finance.db)."""
    import sqlite3
    from datetime import date
    import db
    from routers import period_accounts
    from routers.general_expenses import create_general, update_general, GeneralExpenseIn, GeneralExpenseUpdate
    from routers.segment_report import build

    fin, ana = db.FINANCE_DB, tmp_path / "ana_bank.db"   # та же finance.db, что видит сегментный dds
    f = sqlite3.connect(fin)
    f.execute("CREATE TABLE transactions (id INTEGER PRIMARY KEY, bank, account, date, amount, direction, "
              "counterparty, purpose, doc_num)")
    f.executemany("INSERT INTO transactions (bank, account, date, amount, direction) VALUES (?,?,?,?,?)",
                  [("tbank", "a", "2026-12-03", 50000, "in"), ("tbank", "a", "2026-12-05", 1200, "out")])
    f.commit(); f.close()
    a = sqlite3.connect(ana)
    a.execute("CREATE TABLE tx_categories (tx_id INTEGER, category TEXT)")
    a.execute("INSERT INTO tx_categories VALUES (2, 'marketing')")
    a.commit(); a.close()
    monkeypatch.setattr(period_accounts, "FINANCE_DB", fin)
    monkeypatch.setattr(period_accounts, "ANALYTICS_DB", ana)
    bank = lambda: [period_accounts.period(r, date(2026, 12, 1), date(2026, 12, 12)) for r in ("dds", "pl")]
    bank_before = bank()

    def rep(view, segment=None):
        c = db.get_production()
        try:
            return build(c, "2026-12-01", "2026-12-12", view=view, segment=segment)
        finally:
            c.close()

    zero = {v: rep(v, "mera_design")["all"]["general_expense"] for v in ("pnl", "dds")}
    assert zero == {"pnl": 0, "dds": 0}
    r = create_general(GeneralExpenseIn(title="Отклики Профи.ру", amount=1200, purpose="overhead",
                                        expense_date="2026-12-05", supplier="Профи.ру", finance_tx_id="2"))
    assert r["segment"] is None                                   # чтение отдаёт null явно
    assert rep("pnl", "mera_design")["all"]["general_expense"] == 0   # без разметки не попадает
    update_general(r["id"], GeneralExpenseUpdate(segment="mera_design", expected_segment=None))
    for view in ("pnl", "dds"):
        all_ = rep(view, "mera_design")["all"]
        assert all_["general_expense"] == 1200, view               # ровно один раз, не 2400
        groups = {x["key"]: x["general_expense"] for x in rep(view)["groups"]}
        assert sum(groups.values()) == 1200 and groups["mera_design"] == 1200, view
    # повтор той же правки с устаревшим expected — 409, дубля нет
    with pytest.raises(HTTPException) as ex:
        update_general(r["id"], GeneralExpenseUpdate(segment="mera_design", expected_segment=None))
    assert ex.value.status_code == 409
    assert rep("pnl", "mera_design")["all"]["general_expense"] == 1200
    assert bank() == bank_before                                  # банковские dds/pl не тронуты
    # снять сегмент
    out = update_general(r["id"], GeneralExpenseUpdate(segment=None, expected_segment="mera_design"))
    assert out["segment"] is None and out["finance_tx_id"] == "2"
    assert rep("pnl", "mera_design")["all"]["general_expense"] == 0
    assert bank() == bank_before


def test_зачёт_не_считается_наличными(env):
    from routers.ledger import recognize_work
    import db
    c = db.get_production()
    c.execute("INSERT INTO expenses (id, order_id, title, amount, category, expense_date, source, master_id, "
              "settled_by) VALUES ('e-off','o-1','Зачёт',2000,'work','2026-12-11','manual','m-1','offset')")
    c.commit(); c.close()
    res = recognize_work(_body(paid_expense_ids=["e-paid", "e-off"], expected_paid=9000))
    assert (res["paid"], res["paid_cash"], res["paid_offset"], res["paid_advance"]) == (9000, 7000, 2000, 0)
    assert res["rest_accepted"] == 6000


def test_дата_не_iso_отказ_во_всех_дверях_лицевого_счёта(env):
    from routers.ledger import (ContractorPayIn, EntryIn, OffsetIn, contractor_pay, create_entry,
                                create_offset, recognize_work)
    import db
    bad = "12.12.2026"
    before = _balance()
    for call in (lambda: recognize_work(_body(work_date=bad)),
                 lambda: create_entry(EntryIn(master_id="m-1", kind="accrual", amount=1, happened_at=bad)),
                 lambda: create_offset(OffsetIn(master_id="m-1", amount=1, happened_at=bad)),
                 lambda: contractor_pay(ContractorPayIn(master_id="m-1", amount=1, kind="advance",
                                                        expense_date=bad))):
        with pytest.raises(HTTPException) as ex:
            call()
        assert ex.value.status_code == 400 and bad in ex.value.detail
    assert _balance() == before
    res = recognize_work(_body(work_date=""))        # пусто — сегодня, а не пустая строка
    c = db.get_production()
    due, today = c.execute("SELECT due_date, date('now') FROM creditors WHERE id=?", (res["creditor_id"],)).fetchone()
    c.close()
    assert due == today

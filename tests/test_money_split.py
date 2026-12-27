"""«Уже потратили / Ещё предстоит / Мы должны» (поручение Баффета 24.12.2026): ни рубля дважды."""
import pytest
from fastapi import HTTPException


@pytest.fixture
def env(migrated):
    c = migrated
    c.executemany("INSERT INTO masters (id, name, role) VALUES (?,?,'Мастер')",
                  [("m-a", "Александр"), ("m-b", "Борис"), ("m-c", "Семён")])
    c.executemany("INSERT INTO orders (id, number, title, status, cost_plan) VALUES (?,?,?,?,0)",
                  [("o-1", "ORD-904", "Стол", "in_production"), ("o-2", "ORD-905", "Полка", "in_production"),
                   ("o-3", "ORD-906", "Старый", "completed"), ("o-4", "ORD-907", "Просчёт", "estimate")])
    c.commit()
    return c


def cred(c, cid, name, total, order="o-1", **kw):
    f = {"id": cid, "name": name, "total": total, "paid": 0, "status": "open", "order_id": order, **kw}
    c.execute(f"INSERT INTO creditors ({','.join(f)}) VALUES ({','.join('?' * len(f))})", list(f.values()))
    c.commit()


def exp(c, eid, amount, order="o-1", **kw):
    f = {"id": eid, "order_id": order, "title": eid, "amount": amount, "category": "work",
         "expense_date": "2026-12-20", "source": "manual", **kw}
    c.execute(f"INSERT INTO expenses ({','.join(f)}) VALUES ({','.join('?' * len(f))})", list(f.values()))
    c.commit()


def split(order=None, detail=False):
    from routers.finance import money_split
    return money_split(order, detail)


def three(r):
    return r["spent"]["total"], r["to_spend"]["total"], r["we_owe"]["total"]


def test_ord104_plan_is_not_debt_before_and_after_link(env):
    cred(env, "c-pack", "Пакет Александра", 145000)
    cred(env, "c-frame", "Металлокаркас", 22000)
    exp(env, "e-1", 100000, master_id="m-a")
    exp(env, "e-2", 2898, category="material")
    r = split()
    assert three(r) == (102898, 167000, 0)
    w = r["warnings"][0]
    assert (w["code"], w["amount"], r["to_spend"]["if_linked"]) == ("expenses_not_linked", 102898, 64102)
    assert {x["expense_id"] for x in r["orders"][0]["unlinked_rows"]} == {"e-1", "e-2"}
    env.execute("UPDATE expenses SET creditor_id = CASE id WHEN 'e-1' THEN 'c-pack' ELSE 'c-frame' END")
    env.commit()
    r = split()
    assert three(r) == (102898, 64102, 0) and r["warnings"] == []


def test_paid_line_of_bound_master_without_master_on_expense_is_not_debt(env):
    """Строка адресована мастеру, а расход заведён без мастера: в сальдо выплаты нет, долга тоже нет."""
    cred(env, "c-1", "Борис", 10000)
    exp(env, "e-1", 6000, creditor_id="c-1")
    assert three(split()) == (6000, 4000, 0)


def test_accepted_unpaid_is_debt_once(env):
    cred(env, "c-1", "Борис", 20000)
    exp(env, "e-pay", 15000, master_id="m-b")
    exp(env, "e-none", 3000, master_id="m-b", settled_by="none")
    r = split()
    assert three(r) == (15000, 2000, 3000)
    assert r["we_owe"]["items"][0]["accepted_unpaid"][0]["expense_id"] == "e-none"
    from routers.ledger import balances
    assert balances()["we_owe"] == 5000         # правила лицевого счёта прежние: 2 000 плана + 3 000 долга


def test_accepted_unpaid_on_unbound_line_is_visible(env):
    cred(env, "c-1", "Покраска", 8000)
    exp(env, "e-none", 5000, master_id="m-b", settled_by="none", creditor_id="c-1")
    assert three(split()) == (0, 3000, 5000)


def test_advance_counted_once_and_reduces_future_spend(env):
    exp(env, "adv", 12000, order=None, master_id="m-b", purpose="contractor_advance")
    cred(env, "c-1", "Борис", 20000)
    r = split()                                  # аванс выдан, работа не сделана
    assert three(r) == (0, 8000, 0) and r["to_spend"]["advance_offset"] == 12000
    exp(env, "e-adv", 12000, master_id="m-b", settled_by="advance", creditor_id="c-1")
    r = split()                                  # часть работы закрыта авансом
    assert three(r) == (12000, 8000, 0) and r["to_spend"]["advance_offset"] == 0


def test_ledger_payment_in_order_not_doubled_with_advance_row(env):
    env.execute("INSERT INTO master_ledger (id, master_id, kind, amount, order_id, happened_at, source)"
                " VALUES ('l-1','m-b','payment',10000,'o-1','2026-12-01','manual')")
    exp(env, "e-adv", 7000, master_id="m-b", settled_by="advance")
    assert split()["spent"]["total"] == 10000


def test_offset_is_neither_spent_nor_debt(env):
    cred(env, "c-1", "Борис", 9000)
    exp(env, "e-off", 9000, master_id="m-b", settled_by="offset")
    assert three(split()) == (0, 0, 0)


def test_paid_on_obligation_not_doubled_with_expense(env):
    cred(env, "c-1", "Борис", 9000, paid=4000, status="partial")
    assert three(split()) == (4000, 5000, 0)
    exp(env, "e-1", 4000, master_id="m-b", creditor_id="c-1")
    assert three(split()) == (4000, 5000, 0)


@pytest.mark.parametrize("master", ["m-b", None])
def test_paid_above_linked_expense_is_spent(env, master):
    """paid 4 000, расходом заведена 1 000: разница 3 000 не пропадает из сводки (ревью 28.12.2026)."""
    cred(env, "c-1", "Борис", 9000, paid=4000, status="partial")
    exp(env, "e-1", 1000, master_id=master, creditor_id="c-1")
    assert three(split()) == (4000, 5000, 0)
    exp(env, "e-2", 5000, master_id=master, creditor_id="c-1")
    assert three(split()) == (6000, 3000, 0)


def test_one_expense_covers_two_paid_lines_once(env):
    for cid in ("c-1", "c-2"):
        cred(env, cid, "Борис", 5000, paid=800, status="partial", finance_tx_id="tx")
    exp(env, "e-1", 1000, master_id="m-b", finance_tx_id="tx")
    assert split()["spent"]["total"] == 1600


def test_unstarted_and_closed_orders_outside_plan(env):
    cred(env, "c-est", "Борис", 5000, order="o-4")
    cred(env, "c-old", "Борис", 7000, order="o-3")
    r = split()
    assert three(r) == (0, 0, 0)
    assert [(w["code"], w["amount"]) for w in r["warnings"]] == [("unused_plan_in_closed_order", 7000)]


def test_recognized_work_is_debt_not_plan(env):
    cred(env, "c-1", "Борис", 6000, order="o-3", status="closed", closed_reason="recognized")
    assert three(split()) == (0, 0, 6000)


def test_extras_rest(env):
    env.execute("INSERT INTO order_extras (id, order_id, title, price, cost) VALUES ('x-1','o-1','Доп',9000,5000)")
    exp(env, "e-x", 2000, extra_id="x-1")
    r = split()
    assert three(r) == (2000, 3000, 0) and r["to_spend"]["extras"] == 3000 and r["warnings"] == []


def test_complete_order_drops_unused_plan_keeps_debt(env):
    """ORD-047: завершение убирает неиспользованный план, принятое неоплаченное остаётся долгом."""
    from routers.orders import _apply_status
    cred(env, "c-1", "Борис", 20000)
    cred(env, "c-mat", "Материал: труба", 4000)
    exp(env, "e-pay", 15000, master_id="m-b")
    exp(env, "e-none", 3000, master_id="m-b", settled_by="none")
    assert three(split()) == (15000, 6000, 3000)
    row = env.execute("SELECT * FROM orders WHERE id='o-1'").fetchone()
    _apply_status(env, row, "completed", close_obligations=True)
    env.commit()
    r = split()
    assert three(r) == (0, 0, 3000) and r["warnings"] == []


def test_reserve_capped_by_rest(env):
    cred(env, "c-1", "Борис", 5000)
    env.execute("UPDATE orders SET reserved_amount = 9000 WHERE id = 'o-1'")
    env.commit()
    assert split()["to_spend"]["reserved"] == 5000


def test_read_only_order_scope_and_sums(env):
    cred(env, "c-1", "Борис", 20000)
    cred(env, "c-2", "Семён", 3000, order="o-2")
    exp(env, "e-none", 3000, master_id="m-b", settled_by="none")
    dump = lambda: [tuple(r) for t in ("expenses", "creditors", "master_ledger", "orders", "audit_log")
                    for r in env.execute(f"SELECT * FROM {t}")]
    before = dump()
    r, one = split(detail=True), split("ORD-904")
    assert dump() == before
    assert r["to_spend"]["total"] == sum(x["to_spend"] for o in r["orders"] for x in o["to_spend_rows"]) == 20000
    for m in r["we_owe"]["items"]:
        assert m["debt"] == round(sum(b["amount"] for b in m["by_order"]), 2)
    assert one["to_spend"]["total"] == 17000 and one["we_owe"]["items"][0]["in_order"] == 3000
    for bad, code in (("ORD-906", 409), ("ORD-000", 404)):
        with pytest.raises(HTTPException) as e:
            split(bad)
        assert e.value.status_code == code


@pytest.mark.parametrize("settled", ["none", "offset"])
@pytest.mark.parametrize("name", ["Борис", "Покраска"])
def test_paid_on_obligation_survives_non_money_expense(env, name, settled):
    """Оплату на строке гасит только расход, который сам посчитан в «потратили» (ревью 26.12.2026)."""
    cred(env, "c-1", name, 10000, paid=4000, status="partial")
    exp(env, "e-1", 3000, creditor_id="c-1", settled_by=settled)
    assert three(split()) == (4000, 6000, 0)


def test_accepted_unpaid_without_master_is_debt(env):
    exp(env, "e-1", 3000, supplier="Цех", settled_by="none")
    env.execute("INSERT INTO order_extras (id, order_id, title, price, cost) VALUES ('x-1','o-1','Доп',9000,5000)")
    exp(env, "e-x", 2000, supplier="Цех", settled_by="none", extra_id="x-1")
    r = split()
    assert three(r) == (0, 3000, 5000)
    assert {x["name"] for x in r["we_owe"]["items"]} == {"Цех"}
    cred(env, "c-1", "Цех", 2500)                # часть разобрана строкой плана — не дважды
    assert three(split()) == (0, 3000, 5000)


def test_snoozed_plan_row_is_named_not_silent(env):
    cred(env, "c-1", "Борис", 7000)
    env.execute("INSERT INTO snoozes (entity_type, entity_id, reason) VALUES ('creditor','c-1','позже')")
    env.commit()
    r = split()
    assert three(r) == (0, 0, 0) and r["to_spend"]["snoozed"] == 7000
    assert [(w["code"], w["amount"]) for w in r["warnings"]] == [("snoozed_plan_rows", 7000)]

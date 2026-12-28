"""№ 1–5 и 21 из списка ошибок (f6/errors.md): случаи сверх test_errors_f6.py.

Банк подменён файлом с таблицей transactions, ZenMoney — пустой: боевые базы не открываются."""
import sqlite3
from datetime import date

import pytest
from fastapi import HTTPException

from test_errors_f6 import balance, c, cred, exp, ins, one, users  # noqa: F401 — общие фикстуры


@pytest.fixture
def bank(c, monkeypatch):
    import db as dbm
    import creditor_payments
    from routers import expenses
    f = sqlite3.connect(dbm.FINANCE_DB)
    f.execute("CREATE TABLE transactions (id INTEGER PRIMARY KEY, bank, account, date, amount REAL, direction, counterparty, purpose, doc_num)")
    f.executemany("INSERT INTO transactions VALUES (?,'tbank','a','2026-12-20',?,?,'Пётр','работа','1')",
                  [(77, 15000, "out"), (78, 25000, "out"), (79, 40000, "out"), (80, 5000, "in")])
    f.commit(); f.close()

    def zen(*_a, **_k):
        z = sqlite3.connect(":memory:"); z.row_factory = sqlite3.Row
        z.execute("CREATE TABLE zm_links (zm_tx_id, order_id)")
        return z
    monkeypatch.setattr(expenses, "get_zenmoney", zen)
    monkeypatch.setattr(creditor_payments, "get_zenmoney", zen)
    return c


def link(cid, tx, **kw):
    from routers.finance import LinkTxIn, link_creditor_tx
    return link_creditor_tx(cid, LinkTxIn(source="bank", tx_id=str(tx), **kw))


def unlink(cid, tx):
    from routers.finance import UnlinkTxIn, unlink_creditor_tx
    return unlink_creditor_tx(cid, UnlinkTxIn(source="bank", tx_id=str(tx)))


def refused(status, fn, *a, **kw):
    with pytest.raises(HTTPException) as e:
        fn(*a, **kw)
    assert e.value.status_code == status
    return e.value.detail


def state(db, cid="c1"):
    return tuple(db.execute("SELECT paid, status, finance_tx_id FROM creditors WHERE id=?", (cid,)).fetchone())


def spread(tx, *rows):
    """«Разноска»: rows — (сумма, обязательство|None)."""
    from routers.expenses import Allocation, FromTxIn, create_from_tx
    return create_from_tx(FromTxIn(source="bank", tx_id=str(tx), title="Работа", category="work", master_id="m1",
                                   allocations=[Allocation(order_id="o1", amount=a, creditor_id=cid) for a, cid in rows]))


def fact(db):
    from routers.orders import _plan_fact
    return _plan_fact(db, "o1", 0, 0)["cost_fact"]


# ── № 1 ──────────────────────────────────────────────────────────────────────

def edit(eid, **f):
    from routers.orders import ExpenseIn, update_expense
    return update_expense("o1", eid, ExpenseIn(**{"title": "Имя", "amount": 12000, "category": "work", **f}))


def test_edit_keeps_every_unsent_field(c):
    ins(c, "funds", id="cash", name="Касса", kind="cash") if not one(c, "SELECT COUNT(*) FROM funds WHERE kind='cash'") else None
    cred(c, "c1", "Пётр", 12000)
    exp(c, "e1", 12000, zenmoney_tx_id="z1", creditor_id="c1", master_id="m1", supplier="Пётр", payment_source="cash_fund")
    r = edit("e1")
    assert (r["zenmoney_tx_id"], r["creditor_id"], r["master_id"], r["supplier"], r["payment_source"]) == \
        ("z1", "c1", "m1", "Пётр", "cash_fund")
    assert one(c, "SELECT amount FROM fund_transactions WHERE expense_id='e1'") == 12000


def test_explicit_null_unlinks_and_returns_debt(bank):
    cred(bank, "c1", "Пётр", 40000)
    eid = spread(79, (40000, "c1"))["items"][0]["id"]
    assert state(bank) == (40000, "closed", "79")
    r = edit(eid, amount=40000, finance_tx_id=None)
    assert r["finance_tx_id"] is None and r["creditor_id"] == "c1"
    assert state(bank) == (0, "open", None) and fact(bank) == 40000


def test_amount_edit_moves_payment_too(bank):
    cred(bank, "c1", "Пётр", 40000)
    eid = spread(79, (40000, "c1"))["items"][0]["id"]
    edit(eid, amount=30000)
    assert state(bank)[:2] == (30000, "open")
    from routers.orders import delete_expense
    assert delete_expense("o1", eid)["obligations_returned"] == ["c1"]
    assert state(bank) == (0, "open", None)


# ── № 2 ──────────────────────────────────────────────────────────────────────

def test_second_payment_is_added_and_each_unlinks_separately(bank):
    from routers.expenses import _allocated_ids
    from alloc_map import build
    cred(bank, "c1", "Пётр", 40000)
    assert link("c1", 77)["paid"] == 15000
    r = link("c1", 78)
    assert (r["paid"], r["status"], r["closed_reason"]) == (40000, "closed", "paid_in_full")
    assert [t["tx_id"] for t in r["linked_txs"]] == ["77", "78"] and fact(bank) == 40000
    assert {"77", "78"} <= _allocated_ids()[0]                       # вторая не вернулась в «Разноску»
    m = build(with_transactions=False)["map"]
    assert m["bank:77"][0]["kind"] == m["bank:78"][0]["kind"] == "creditor"
    assert link("c1", 78)["result"] == "already_linked" and state(bank)[0] == 40000
    assert unlink("c1", 77)["paid"] == 25000 and state(bank) == (25000, "open", "78")
    unlink("c1", 78)
    assert state(bank) == (0, "open", None) and not {"77", "78"} & _allocated_ids()[0]
    refused(404, unlink, "c1", 78)


def test_unlink_then_spread_counts_once(bank):
    cred(bank, "c1", "Пётр", 40000)
    link("c1", 79)
    unlink("c1", 79)
    spread(79, (40000, "c1"))
    assert state(bank) == (40000, "closed", "79") and fact(bank) == 40000


def test_old_screen_patch_goes_the_same_way(bank):
    """Открытая до выкладки вкладка шлёт PATCH с готовой суммой — сумму всё равно считает сервер."""
    from routers.finance import CreditorPatch, update_creditor
    cred(bank, "c1", "Пётр", 40000)
    update_creditor("c1", CreditorPatch(finance_tx_id="77", paid=15000))
    update_creditor("c1", CreditorPatch(finance_tx_id="78", paid=25000))
    assert state(bank)[0] == 40000
    update_creditor("c1", CreditorPatch(finance_tx_id=None, paid=0))
    assert state(bank) == (25000, "open", "78")


def test_legacy_link_returns_only_its_part(bank):
    cred(bank, "c1", "Пётр", 40000, paid=20000, finance_tx_id="77")   # 15 000 операцией + 5 000 руками
    unlink("c1", 77)
    assert state(bank) == (5000, "open", None)


def test_one_tx_on_two_obligations_by_parts(bank):
    cred(bank, "c1", "Лист 5", 10000)
    cred(bank, "c2", "Лист 8", 30000)
    assert refused(409, link, "c1", 79)["code"] == "amount_needed" and state(bank)[0] == 0
    link("c1", 79, amount=10000)
    assert link("c2", 79)["paid"] == 30000
    cred(bank, "c3", "Лист 9", 100)
    refused(409, link, "c3", 79)


def test_link_refusals(bank):
    cred(bank, "c1", "Пётр", 40000)
    refused(400, link, "c1", 80)                                      # поступление
    refused(404, link, "c1", 999)
    refused(400, link, "c1", 77, amount=15001)
    ins(bank, "master_ledger", id="l1", master_id="m1", kind="payment", amount=15000, happened_at="2026-12-20", finance_tx_id="77")
    refused(409, link, "c1", 77)                                      # уже выплата лицевого счёта
    spread(78, (25000, "c1"))
    refused(409, link, "c1", 79)                                      # уже оплачивают расходами
    refused(409, unlink, "c1", 78)                                    # снимается откатом разноски
    assert state(bank) == (25000, "open", "78")


def test_closed_for_other_reason_stays_closed(bank):
    cred(bank, "c1", "Пётр", 40000, status="closed", closed_reason="order_completed")
    link("c1", 77)
    unlink("c1", 77)
    assert state(bank) == (0, "closed", None)


def test_lowering_paid_by_hand_reopens(c):
    from routers.finance import CreditorPatch, update_creditor
    cred(c, "c1", "Пётр", 40000, paid=40000, status="closed", closed_reason="paid_in_full")
    assert update_creditor("c1", CreditorPatch(paid=10000))["status"] == "open"


# ── № 3 ──────────────────────────────────────────────────────────────────────

def test_group_rollback_returns_each_obligation(bank):
    from routers.expenses import _allocated_ids, delete_group
    cred(bank, "c1", "Пётр", 10000)
    cred(bank, "c2", "Иван", 60000)
    r = spread(79, (10000, "c1"), (20000, "c2"), (10000, "c2"))
    assert state(bank)[:2] == (10000, "closed") and state(bank, "c2")[0] == 30000
    assert delete_group(r["group_id"])["obligations_returned"] == ["c1", "c2"]
    assert state(bank) == (0, "open", None) and state(bank, "c2") == (0, "open", None)
    assert "79" not in _allocated_ids()[0]


def test_rollback_of_old_group_without_records(bank):
    from routers.expenses import delete_group
    cred(bank, "c1", "Пётр", 40000, paid=40000, status="closed", closed_reason="paid_in_full", finance_tx_id="79")
    for i, a in enumerate((25000, 15000)):
        exp(bank, f"e{i}", a, source="bank", finance_tx_id="79", creditor_id="c1", group_id="g")
    delete_group("g")
    assert state(bank) == (0, "open", None)


def test_deleting_expense_that_never_moved_paid(bank):
    """Привязка к плану (link-obligations) paid не двигала — и откат его не трогает."""
    from routers.orders import delete_expense
    cred(bank, "c1", "Пётр", 40000, paid=7000)
    exp(bank, "e1", 5000, source="bank", finance_tx_id="77", creditor_id="c1", matched_by="inbox")
    exp(bank, "e2", 5000, creditor_id="c1")
    delete_expense("o1", "e1"); delete_expense("o1", "e2")
    assert state(bank)[:2] == (7000, "open")


def test_split_then_delete_part(bank):
    from routers.orders import SplitIn, SplitPart, delete_expense, split_expense
    cred(bank, "c1", "Пётр", 40000)
    eid = spread(79, (40000, "c1"))["items"][0]["id"]
    parts = [SplitPart(amount=30000, category="work"), SplitPart(amount=6000, category="material"),
             SplitPart(amount=4000, category="other", purpose="stock")]
    r = split_expense("o1", eid, SplitIn(parts=parts))
    assert state(bank) == (36000, "open", "79")                       # запас обязательство не гасит
    part = next(x["id"] for x in r["items"] if x["amount"] == 6000)
    delete_expense("o1", part)
    assert state(bank) == (30000, "open", "79")
    delete_expense("o1", eid)
    assert state(bank) == (0, "open", None)


# ── № 4 ──────────────────────────────────────────────────────────────────────

def periods(db):
    return [r[0] for r in db.execute("SELECT period FROM creditors WHERE kind='fixed' ORDER BY period")]


@pytest.fixture
def december(monkeypatch):
    from routers import finance
    monkeypatch.setattr(finance, "_current_month", lambda: "2026-12")


def fixed(db, **kw):
    ins(db, "fixed_obligations", **{"id": "f1", "name": "Аренда мастерской", "amount": 4000, "active": 1,
                                    "master_id": "m1", "created_at": "2026-09-05", **kw})


def by_hand(db, lid, when, note, amount=4000):
    ins(db, "master_ledger", id=lid, master_id="m1", kind="accrual", amount=amount, happened_at=when, note=note)


def test_accrue_fills_gaps_once_and_never_the_future(c, december):
    from routers.finance import accrue_fixed_obligations, list_fixed_obligations
    fixed(c)
    list_fixed_obligations("2027-03")
    assert periods(c) == ["2026-09", "2026-10", "2026-11", "2026-12"]
    assert accrue_fixed_obligations()["created"] == 0
    list_fixed_obligations("2026-01")
    assert len(periods(c)) == 4 and balance() == 16000


def test_by_hand_month_is_skipped_and_named(c, december):
    from routers.finance import accrue_fixed_obligations, list_fixed_obligations
    fixed(c)
    cred(c, "s", "Аренда мастерской", 4000, order_id=None, kind="fixed", period="2026-09", fixed_id="f1")
    by_hand(c, "l1", "2026-10-21", "Аренда мастерской — 2026-10")
    by_hand(c, "l2", "2026-11-03", "аренда за ноябрь")
    by_hand(c, "l3", "2026-12-03", "Сварка каркаса")                  # та же сумма, другая работа
    accrue_fixed_obligations()
    assert periods(c) == ["2026-09", "2026-12"] and balance() == 20000
    item = list_fixed_obligations("2026-10")["items"][0]
    assert item["creditor_id"] is None and item["accrued_by_hand"] == 4000


def test_pause_makes_no_debt_and_price_change_is_not_retroactive(c, december, monkeypatch):
    from routers import finance
    fixed(c)
    monkeypatch.setattr(finance, "_current_month", lambda: "2026-10")
    finance.update_fixed_obligation("f1", finance.FixedObligationPatch(active=0, amount=5000))
    monkeypatch.setattr(finance, "_current_month", lambda: "2026-12")
    finance.update_fixed_obligation("f1", finance.FixedObligationPatch(active=1))
    finance.accrue_fixed_obligations()
    assert [tuple(r) for r in c.execute("SELECT period, total FROM creditors ORDER BY period")] == \
        [("2026-09", 4000), ("2026-10", 4000), ("2026-12", 5000)]


# ── № 5 ──────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("table,row", [
    ("payments", dict(id="p1", order_id="o1", amount=100, paid_at="2026-12-01")),
    ("creditors", dict(id="c9", name="Пётр", total=100, paid=50, status="open", order_id="o1")),
    ("master_ledger", dict(id="l1", master_id="m1", kind="payment", amount=5, happened_at="2026-12-01", order_id="o1")),
])
def test_order_with_any_money_is_kept(c, table, row):
    from routers.orders import delete_order
    ins(c, table, **row)
    d = refused(409, delete_order, "o1")
    assert d["code"] == "order_has_money" and "архив" in d["message"]
    assert one(c, "SELECT COUNT(*) FROM orders WHERE id='o1'") == one(c, f"SELECT COUNT(*) FROM {table}") == 1


def test_empty_order_is_still_deleted(c):
    from routers.orders import delete_order
    cred(c, "c1", "Пётр", 100)
    assert delete_order("o1") == {"ok": True}
    assert one(c, "SELECT COUNT(*) FROM orders WHERE id='o1'") == 0


# ── № 21 ─────────────────────────────────────────────────────────────────────

OWNER = {"email": "own@x.ru", "role": "admin", "id": 1}


def test_owner_account_is_closed_for_others(users):
    import auth
    from routers.users import (CreateUserRequest, ServiceTokenRequest, add_user, delete_user,
                               issue_service_token, revoke_service_token)
    refused(403, delete_user, 1, users)
    refused(403, issue_service_token, ServiceTokenRequest(agent="fin", sub=" OWN@X.ru"), users)
    t = issue_service_token(ServiceTokenRequest(agent="fin", sub="OWN@x.ru"), OWNER)
    assert t["sub"] == "own@x.ru"
    refused(403, revoke_service_token, t["jti"], users)
    assert revoke_service_token(t["jti"], OWNER)["ok"]
    # учётки владельца в базе нет — занять его почту всё равно нельзя
    delete_user(1, OWNER)
    refused(403, add_user, CreateUserRequest(email="Own@x.ru", name="x", password="password3", role="admin"), users)
    c = auth.get_db()
    assert [r[0] for r in c.execute("SELECT email FROM users")] == ["acc@x.ru"]
    c.close()


def test_owner_and_ordinary_accounts_still_work(users):
    from routers.users import (CreateUserRequest, LoginRequest, ResetPasswordRequest, add_user, login, reset_password)
    assert reset_password(1, ResetPasswordRequest(new_password="password9"), OWNER)["ok"]
    assert reset_password(2, ResetPasswordRequest(new_password="password8"), users)["ok"]
    assert login(LoginRequest(email="OWN@x.ru", password="password9"))["user"]["is_owner"] is True
    add_user(CreateUserRequest(email=" New@X.ru ", name="n", password="password7"), users)
    assert login(LoginRequest(email="new@x.ru", password="password7"))["user"]["email"] == "new@x.ru"
    refused(400, add_user, CreateUserRequest(email="NEW@x.ru", name="n", password="password7"), users)


# ── находки ревью Code monkey 28.12.2026 ─────────────────────────────────────

def test_spread_over_direct_payment_is_refused(bank):
    """Расход на обязательстве выключил бы прямую оплату из факта: 25 000 вместо 40 000."""
    cred(bank, "c1", "Пётр", 40000)
    link("c1", 77)
    assert "15000" in refused(409, spread, 78, (25000, "c1"))
    assert link("c1", 78)["paid"] == 40000 and fact(bank) == 40000


def test_two_spreads_on_one_obligation(bank):
    cred(bank, "c1", "Пётр", 40000)
    spread(77, (15000, "c1")); spread(78, (25000, "c1"))
    assert state(bank)[:2] == (40000, "closed") and fact(bank) == 40000
    refused(409, spread, 78, (25000, None))


def old_spread(db, *amounts):
    cred(db, "c1", "Пётр", 40000, paid=40000, status="closed", closed_reason="paid_in_full", finance_tx_id="79")
    for i, a in enumerate(amounts):
        exp(db, f"e{i}", a, source="bank", finance_tx_id="79", creditor_id="c1", group_id="g")


def test_old_spread_edit_and_split_return_everything(bank):
    from routers.orders import SplitIn, SplitPart, delete_expense, split_expense
    old_spread(bank, 30000, 10000)
    edit("e0", amount=20000)
    assert state(bank)[:2] == (30000, "open")
    split_expense("o1", "e1", SplitIn(parts=[SplitPart(amount=6000, category="work"),
                                             SplitPart(amount=4000, category="other", purpose="stock")]))
    assert state(bank)[0] == 26000
    delete_expense("o1", "e1")
    assert state(bank) == (20000, "open", "79")
    delete_expense("o1", "e0")
    assert state(bank) == (0, "open", None)


def test_second_link_refused_when_first_tx_is_an_expense(bank):
    cred(bank, "c1", "Пётр", 40000)
    exp(bank, "e1", 15000, finance_tx_id="77")
    link("c1", 77)
    assert fact(bank) == 15000
    refused(409, link, "c1", 78)


def test_raising_total_reopens(c):
    from routers.finance import CreditorPatch, update_creditor
    cred(c, "c1", "Пётр", 40000, paid=40000, status="closed", closed_reason="paid_in_full")
    assert update_creditor("c1", CreditorPatch(paid=40000, total=50000))["status"] == "open"


def test_explicit_null_creditor_is_not_relinked(bank):
    cred(bank, "c1", "Пётр", 40000)
    eid = spread(77, (15000, "c1"))["items"][0]["id"]
    r = edit(eid, amount=15000, creditor_id=None)
    assert r["creditor_id"] is None and r["finance_tx_id"] == "77" and state(bank) == (0, "open", None)


def test_deleted_obligation_frees_its_tx(bank):
    from routers.expenses import _allocated_ids
    from routers.finance import CreditorPatch, delete_creditor, update_creditor
    cred(bank, "c1", "Пётр", 40000)
    link("c1", 77)
    update_creditor("c1", CreditorPatch(paid=0))
    delete_creditor("c1")
    assert "77" not in _allocated_ids()[0]


def test_by_hand_month_survives_price_and_master_change(c, december):
    from routers.finance import FixedObligationPatch, accrue_fixed_obligations, update_fixed_obligation
    ins(c, "masters", id="m2", name="Иван", role="Мастер")
    fixed(c)
    cred(c, "s", "Аренда мастерской", 4000, order_id=None, kind="fixed", period="2026-09", fixed_id="f1")
    by_hand(c, "l1", "2026-11-03", "аренда за ноябрь")
    update_fixed_obligation("f1", FixedObligationPatch(amount=5000, master_id="m2"))
    accrue_fixed_obligations()
    assert periods(c) == ["2026-09", "2026-10", "2026-12"]
    c.execute("DELETE FROM master_ledger WHERE id='l1'"); c.commit()  # проводку сняли — месяц снова к начислению
    accrue_fixed_obligations()
    assert "2026-11" in periods(c)


def test_deleted_month_stays_deleted_and_surcharge_is_not_a_month(c, december):
    from routers.finance import accrue_fixed_obligations, delete_creditor, list_fixed_obligations
    fixed(c)
    by_hand(c, "l1", "2026-10-21", "Аренда мастерской — доплата", 500)
    accrue_fixed_obligations()
    assert "2026-10" in periods(c)
    delete_creditor(one(c, "SELECT id FROM creditors WHERE period='2026-11'"))
    item = list_fixed_obligations("2026-11")["items"][0]
    assert item["creditor_id"] is None and item["skipped"] and "2026-11" not in periods(c)


def test_order_is_not_deleted_when_payouts_are_unreadable(c, monkeypatch):
    from routers import orders
    def broken():
        raise sqlite3.OperationalError("unable to open database file")
    monkeypatch.setattr(orders, "get_zenmoney", broken)
    refused(503, orders.delete_order, "o1")
    assert one(c, "SELECT COUNT(*) FROM orders WHERE id='o1'") == 1


# ── Второе ревью ─────────────────────────────────────────────────────────────

def test_payment_marked_by_hand_is_not_doubled_by_its_operation(bank):
    """Оплату отметили руками, потом нашли операцию: та же ли это оплата — говорит человек."""
    cred(bank, "c1", "Пётр", 40000, paid=15000)
    assert refused(409, link, "c1", 77)["code"] == "paid_by_hand"
    assert state(bank) == (15000, "open", None)
    assert link("c1", 77, same_payment=True)["paid"] == 15000
    assert link("c1", 78)["paid"] == 40000                                # рука уже опознана — больше не спрашиваем
    assert unlink("c1", 77)["paid"] == 25000


def test_operation_beside_hand_payment_adds_when_it_is_another_one(bank):
    cred(bank, "c1", "Пётр", 40000, paid=15000)
    assert link("c1", 78, same_payment=False)["paid"] == 40000


def test_no_expense_door_hides_direct_payment(bank):
    from routers.ledger import _settle_on_order
    from routers.orders import ExpenseIn, add_expense, update_expense
    cred(bank, "c1", "Пётр", 40000)
    link("c1", 77)
    new = dict(title="Работа", amount=25000, category="work", master_id="m1")
    refused(409, add_expense, "o1", ExpenseIn(**new, creditor_id="c1"))
    eid = add_expense("o1", ExpenseIn(**new))["id"]
    refused(409, update_expense, "o1", eid, ExpenseIn(**new, creditor_id="c1"))
    refused(409, _settle_on_order, bank, order_id="o1", master=dict(id="m1", name="Пётр"), amount=25000,
            settled_by="cash", creditor_id="c1")
    assert fact(bank) == 40000


def test_expense_of_the_same_operation_or_hand_payment_is_allowed(bank):
    """Расход той же операцией и расход к отметке руками — тот же платёж, а не второй."""
    from routers.orders import ExpenseIn, add_expense
    cred(bank, "c1", "Пётр", 15000)
    link("c1", 77)
    add_expense("o1", ExpenseIn(title="Работа", amount=15000, category="work", master_id="m1", finance_tx_id="77"))
    cred(bank, "c2", "Пётр", 5000, paid=5000)
    add_expense("o1", ExpenseIn(title="Работа", amount=5000, category="work", master_id="m1", creditor_id="c2"))
    assert fact(bank) == 20000


def test_month_named_by_hand_with_smaller_sum_is_not_accrued_again(c, december):
    from routers.finance import accrue_fixed_obligations, list_fixed_obligations
    fixed(c)
    by_hand(c, "l1", "2026-10-21", "Аренда мастерской — 2026-10", 3500)
    accrue_fixed_obligations()
    assert "2026-10" not in periods(c)
    assert list_fixed_obligations("2026-10")["items"][0]["accrued_by_hand"] == 3500


def test_second_operation_is_known_to_report_and_self_transfers(bank):
    import self_transfers
    cred(bank, "c1", "Пётр", 40000)
    ins(bank, "creditor_payments", id="p1", creditor_id="c1", source="zen", tx_id="z-2", amount=100)
    assert "z-2" in self_transfers.referenced_ids(bank)


# ── Третье ревью ─────────────────────────────────────────────────────────────

def expense_doors(db, cid):
    """Три двери, которыми на обязательство вешают расход 25 000 ₽ без ссылки на операцию."""
    from routers.ledger import _settle_on_order
    from routers.orders import ExpenseIn, add_expense, update_expense
    new = dict(title="Работа", amount=25000, category="work", master_id="m1")
    exp(db, "plain", 25000, master_id="m1")
    return [lambda: add_expense("o1", ExpenseIn(**new, creditor_id=cid)),
            lambda: update_expense("o1", "plain", ExpenseIn(**new, creditor_id=cid)),
            lambda: _settle_on_order(db, order_id="o1", master=dict(id="m1", name="Пётр"), amount=25000,
                                     settled_by="cash", creditor_id=cid)]


@pytest.mark.parametrize("col", ["finance_tx_id", "zenmoney_tx_id"])
@pytest.mark.parametrize("door", [0, 1, 2])
def test_no_expense_door_hides_payment_linked_before_release(bank, door, col):
    """Операцию привязали до выкладки: записи в creditor_payments нет, а прятать её всё равно нельзя."""
    cred(bank, "c1", "Пётр", 40000, paid=15000, **{col: "77"})
    doors = expense_doors(bank, "c1")
    assert fact(bank) == 40000                                            # 15 000 привязкой + 25 000 расходом
    assert "15000" in refused(409, doors[door])
    assert fact(bank) == 40000 and state(bank)[0] == 15000


@pytest.mark.parametrize("door", [0, 1, 2])
def test_old_spread_and_hand_mark_still_accept_expense(bank, door):
    """Старая «Разноска» уже стоит расходом, отметка руками — обычно тот же платёж: отказа нет."""
    cred(bank, "c1", "Пётр", 40000, paid=15000, finance_tx_id="77")
    exp(bank, "old", 15000, source="bank", finance_tx_id="77", creditor_id="c1", matched_by="inbox")
    expense_doors(bank, "c1")[door]()
    bank.execute("DELETE FROM expenses"); bank.commit()
    cred(bank, "c2", "Пётр", 25000, paid=25000)
    expense_doors(bank, "c2")[door]()


def test_old_link_whose_operation_is_already_an_expense_is_not_a_reason_to_refuse(bank):
    """Операция стоит в заказе расходом без creditor_id — она уже в факте, прятать нечего."""
    from routers.orders import ExpenseIn, add_expense
    cred(bank, "c1", "Пётр", 40000, paid=15000, finance_tx_id="77")
    exp(bank, "e1", 15000, finance_tx_id="77")
    assert fact(bank) == 15000
    add_expense("o1", ExpenseIn(title="Работа", amount=25000, category="work", master_id="m1", creditor_id="c1"))
    assert fact(bank) == 40000


def test_expense_of_the_second_operation_is_not_counted_twice(bank):
    """В поле обязательства помещается одна операция; вторую автопривязка обязана найти в creditor_payments."""
    from routers.orders import ExpenseIn, add_expense
    cred(bank, "c1", "Пётр", 40000)
    link("c1", 77); link("c1", 78)
    for tx, amount in (("77", 15000), ("78", 25000)):
        refused(409, add_expense, "o1", ExpenseIn(title="Работа", amount=amount, category="work", master_id="m1", finance_tx_id=tx))
        assert fact(bank) == 40000


def test_second_operation_shared_with_another_obligation_is_still_found(bank):
    """Операция 79: 10 000 второй оплатой на c1 и 30 000 первой на c2 — поле c2 не должно заслонить c1."""
    from routers.orders import ExpenseIn, add_expense
    cred(bank, "c1", "Пётр", 25000)
    cred(bank, "c2", "Иван", 30000)
    link("c1", 77); link("c1", 79, amount=10000); link("c2", 79)
    assert fact(bank) == 55000
    refused(409, add_expense, "o1", ExpenseIn(title="Работа", amount=40000, category="work", finance_tx_id="79"))
    assert fact(bank) == 55000


def test_rollback_releases_operation_that_no_longer_pays(bank):
    """Вторая строка разноски только ссылалась на обязательство. Первую удалили — оплаты операцией
    больше нет, и ссылка не остаётся: иначе следующую отметку руками сочли бы этой операцией."""
    from routers.expenses import _allocated_ids
    from routers.finance import CreditorPatch, update_creditor
    from routers.orders import delete_expense
    cred(bank, "c1", "Пётр", 40000)
    paid, only_ref = (x["id"] for x in sorted(spread(78, (10000, "c1"), (15000, None))["items"], key=lambda x: x["amount"]))
    assert state(bank) == (10000, "open", "78") and one(bank, f"SELECT creditor_id FROM expenses WHERE id='{only_ref}'") == "c1"
    delete_expense("o1", paid)
    assert state(bank) == (0, "open", None) and fact(bank) == 15000
    assert "78" in _allocated_ids()[0]                                    # операцию держит оставшийся расход
    update_creditor("c1", CreditorPatch(paid=5000))
    delete_expense("o1", only_ref)
    assert state(bank) == (5000, "open", None)                            # отметка руками цела

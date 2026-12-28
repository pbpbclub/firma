"""Ошибки из errors.md: каждый тест описывает ВЕРНОЕ поведение и падает, пока ошибка жива.

Положить в tests/ репозитория Фирмы. Какой тест к какой строке — написано в errors.md. Ещё не исправленные перечислены в конце файла (NOT_FIXED): починил — убери имя из списка, иначе strict-xfail упадёт.
Боевые базы не трогаются: production.db и auth.db подменены пустыми копиями схемы."""
import asyncio
import sqlite3

import pytest
from fastapi import HTTPException


@pytest.fixture
def c(migrated):
    db = migrated
    db.execute("INSERT INTO masters (id,name,role) VALUES ('m1','Пётр','Мастер')")
    db.execute("INSERT INTO orders (id,number,title,status,cost_plan,price_plan) VALUES ('o1','ORD-901','Стол','in_production',0,0)")
    db.commit()
    return db


def ins(db, table, **f):
    db.execute(f"INSERT INTO {table} ({','.join(f)}) VALUES ({','.join('?' * len(f))})", list(f.values()))
    db.commit()


def exp(db, eid, amount, **kw):
    ins(db, "expenses", **{"id": eid, "order_id": "o1", "title": eid, "amount": amount, "category": "work",
                           "expense_date": "2026-12-20", "source": "manual", **kw})


def cred(db, cid, name, total, **kw):
    ins(db, "creditors", **{"id": cid, "name": name, "total": total, "paid": 0, "status": "open", "order_id": "o1", **kw})


def one(db, sql, *a):
    return db.execute(sql, a).fetchone()[0]


def allow_409(fn):
    """Отказ 409 — тоже верное поведение."""
    try:
        fn()
        return False
    except HTTPException as e:
        assert e.status_code == 409
        return True


def balance(mid="m1"):
    from routers.ledger import master_ledger
    return master_ledger(mid)["balance"]


# ── порча денег ──────────────────────────────────────────────────────────────

def test_d01_edit_expense_keeps_bank_link(c):
    from routers.orders import ExpenseIn, update_expense
    exp(c, "e1", 12000, finance_tx_id="77")
    update_expense("o1", "e1", ExpenseIn(title="Новое имя", amount=12000, category="work"))
    assert one(c, "SELECT finance_tx_id FROM expenses WHERE id='e1'") == "77"


def _alloc_40k(c):
    from routers.expenses import Allocation, FromTxIn, create_from_tx
    import db as dbm
    f = sqlite3.connect(dbm.FINANCE_DB)
    f.execute("CREATE TABLE transactions (id INTEGER PRIMARY KEY, bank, account, date, amount REAL, direction, counterparty, purpose, doc_num)")
    f.execute("INSERT INTO transactions VALUES (77,'tbank','a','2026-12-20',40000,'out','Пётр','работа','1')")
    f.commit(); f.close()
    cred(c, "c1", "Пётр", 40000)
    create_from_tx(FromTxIn(source="bank", tx_id="77", title="Работа", category="work", master_id="m1",
                            allocations=[Allocation(order_id="o1", amount=40000, creditor_id="c1")]))


def test_d02_rollback_group_returns_obligation(c):
    from routers.expenses import delete_group
    _alloc_40k(c)
    r = c.execute("SELECT id, group_id FROM expenses").fetchone()
    if r["group_id"]:
        delete_group(r["group_id"])
    else:
        from routers.orders import delete_expense
        delete_expense("o1", r["id"])
    row = c.execute("SELECT paid, status, finance_tx_id FROM creditors WHERE id='c1'").fetchone()
    assert (row["paid"], row["status"], row["finance_tx_id"]) == (0, "open", None)


def test_d03_unlink_payment_reopens_debt(c):
    from routers.finance import CreditorPatch, update_creditor
    cred(c, "c1", "Пётр", 40000, paid=40000, status="closed", finance_tx_id="77", closed_reason="paid_in_full")
    update_creditor("c1", CreditorPatch(paid=0, finance_tx_id=None))          # «Отвязать» в «Обязательствах»
    assert one(c, "SELECT status FROM creditors WHERE id='c1'") == "open"


def test_d03b_unlink_from_dds_drops_paid(c):
    from routers.finance import CreditorPatch, update_creditor
    cred(c, "c1", "Пётр", 40000, paid=40000, status="closed", finance_tx_id="77", closed_reason="paid_in_full")
    update_creditor("c1", CreditorPatch(finance_tx_id=None))                   # «Отвязать» в ДДС
    assert one(c, "SELECT paid FROM creditors WHERE id='c1'") == 0


def test_d04_viewing_past_month_creates_no_debt(c):
    from routers.finance import list_fixed_obligations
    ins(c, "fixed_obligations", id="f1", name="Аренда", amount=40000, active=1, master_id="m1", created_at="2026-12-01")
    for m in ("2026-06", "2026-07", "2026-08"):
        list_fixed_obligations(m)
    assert one(c, "SELECT COUNT(*) FROM creditors") == 0


def test_d05_delete_fixed_keeps_past_accruals(c):
    from routers.finance import delete_fixed_obligation
    ins(c, "fixed_obligations", id="f1", name="Аренда", amount=40000, active=1, master_id="m1")
    for i in range(1, 6):
        cred(c, f"c{i}", "Аренда", 40000, order_id=None, kind="fixed", period=f"2026-0{i}", fixed_id="f1", due_date=f"2026-0{i}-01")
    before = balance()
    assert before == 200000
    allow_409(lambda: delete_fixed_obligation("f1"))
    assert balance() == before


def test_d06_rename_master_keeps_balance(c):
    from routers.masters import MasterUpdate, update_master
    cred(c, "c1", "Пётр", 30000)
    before = balance()
    assert before == 30000
    update_master("m1", MasterUpdate(name="Пётр Иванов"))
    assert balance() == before


def test_d07_delete_master_with_money_is_refused(c):
    from routers.masters import delete_master
    exp(c, "e1", 50000, order_id=None, purpose="contractor_advance", master_id="m1")
    allow_409(lambda: delete_master("m1"))
    assert one(c, "SELECT master_id FROM expenses WHERE id='e1'") == "m1"


def test_d08_delete_order_with_money_is_refused(c):
    from routers.orders import delete_order
    cred(c, "c1", "Пётр", 30000, paid=20000)
    exp(c, "e1", 20000, creditor_id="c1")
    allow_409(lambda: delete_order("o1"))
    assert one(c, "SELECT COUNT(*) FROM expenses") == 1


def test_d09_delete_cash_movement_of_expense_is_refused(c):
    from routers.funds import delete_transaction
    exp(c, "e1", 5000, payment_source="cash_fund")
    fund = one(c, "SELECT id FROM funds LIMIT 1") if one(c, "SELECT COUNT(*) FROM funds") else None
    cols = [r[1] for r in c.execute("PRAGMA table_info(fund_transactions)")]
    f = {"id": "t1", "fund_id": fund or "fx", "amount": -5000, "expense_id": "e1"}
    if not fund:
        ins(c, "funds", id="fx", name="Касса")
    if "direction" in cols:
        f.update(direction="out", amount=5000)
    ins(c, "fund_transactions", **f)
    allow_409(lambda: delete_transaction("t1"))
    assert one(c, "SELECT COUNT(*) FROM fund_transactions") == 1


def test_d10_delete_written_off_stock_returns_it(c):
    from routers.orders import delete_expense
    exp(c, "p1", 6000, order_id=None, purpose="stock")
    exp(c, "e1", 4000, stock_parent_id="p1")
    refused = allow_409(lambda: delete_expense("o1", "e1"))
    assert one(c, "SELECT SUM(amount) FROM expenses") == 10000, refused


def _sets(c, *pairs):
    for sid, st in pairs:
        ins(c, "estimate_sets", id=sid, order_id="o1", title=sid, status=st, payment_type="cash", created_at="2026-12-01")
        ins(c, "estimate_items", id=f"i-{sid}", set_id=sid, title="Стол", quantity=1, cost_total=10000, sale_price=20000, sort_order=0)
        ins(c, "estimate_lines", id=f"l-{sid}", item_id=f"i-{sid}", type="labor", title="Сварка", qty=1, unit_price=10000,
            line_total=10000, sort_order=0, master_id="m1")


def test_d11_new_version_does_not_duplicate_paid_obligation(c):
    from routers.estimates import ApproveIn, approve_set
    _sets(c, ("s1", "approved"), ("s2", "draft"))
    cred(c, "c1", "Пётр", 10000, paid=10000, status="closed", closed_reason="paid_in_full",
         estimate_item_id="i-s1", estimate_line_id="l-s1")
    approve_set("s2", ApproveIn())
    assert one(c, "SELECT COUNT(*) FROM creditors") == 1


def test_d12_blur_on_approved_title_keeps_drafts(c):
    from routers.estimates import SetUpdate, update_set
    _sets(c, ("s1", "approved"), ("s2", "draft"))
    update_set("s1", SetUpdate(title="s1"))
    assert one(c, "SELECT status FROM estimate_sets WHERE id='s2'") == "draft"


def test_d13_keep_actual_does_not_kill_approved(c):
    from routers.costing import keep_actual
    _sets(c, ("s1", "approved"), ("s2", "draft"))
    if not allow_409(lambda: keep_actual("s2")):
        assert one(c, "SELECT superseded_by FROM estimate_sets WHERE id='s1'") == "s2"


def test_d14_catalog_delete_keeps_approved_estimates(c):
    from routers.catalog import DeleteByTitlesBody, delete_by_titles
    _sets(c, ("s1", "approved"))
    allow_409(lambda: delete_by_titles(DeleteByTitlesBody(titles=["Стол"])))
    assert one(c, "SELECT COUNT(*) FROM estimate_items") == 1


def test_d15_cost_fill_keeps_manual_cost(c):
    from routers.costing import CostFillIn, cost_fill
    from routers.catalog import ItemIn, LineIn, create_item
    create_item(ItemIn(title="Стол", lines=[LineIn(type="other", title="Набор", unit_price=12000)]))
    ins(c, "estimate_sets", id="s1", order_id="o1", title="s1", status="draft", payment_type="cash")
    ins(c, "estimate_items", id="i1", set_id="s1", title="Стол переговорный 3 м", quantity=1, cost_total=90000, sale_price=150000, sort_order=0)
    cost_fill("s1", CostFillIn())
    assert one(c, "SELECT cost_total FROM estimate_items WHERE id='i1'") == 90000


def test_d16_catalog_save_keeps_bindings(c):
    from routers.catalog import ItemIn, LineIn, create_item, update_item
    line = dict(type="labor", title="Сварка", unit_price=100)
    it = create_item(ItemIn(title="Стол", lines=[LineIn(**line, work_type_id=None, master_id="m1", material_code="T-1")]))
    update_item(it["id"], ItemIn(title="Стол", notes="правка", lines=[LineIn(**line)]))      # так шлёт Catalog.tsx
    assert one(c, "SELECT material_code FROM catalog_item_lines") == "T-1"


# ── права ────────────────────────────────────────────────────────────────────

@pytest.fixture
def users(tmp_path, monkeypatch):
    import auth
    monkeypatch.setattr(auth, "AUTH_DB", tmp_path / "auth.db")
    monkeypatch.setenv("FIRMA_PRIVATE_OWNERS", "own@x.ru")
    auth.create_user("own@x.ru", "Владелец", "password1", "admin")
    auth.create_user("acc@x.ru", "Бухгалтер", "password2", "admin")
    return {"email": "acc@x.ru", "role": "admin", "id": 2}


def test_r01_admin_cannot_reset_owner_password(users):
    from routers.users import ResetPasswordRequest, reset_password
    with pytest.raises(HTTPException) as e:
        reset_password(1, ResetPasswordRequest(new_password="hacked-123"), users)
    assert e.value.status_code == 403


def test_r01b_owner_email_twin_is_refused(users):
    from routers.users import CreateUserRequest, add_user
    with pytest.raises(HTTPException):
        add_user(CreateUserRequest(email="OWN@x.ru", name="x", password="password3", role="admin"), users)


def test_r01c_admin_cannot_issue_owner_token(users):
    from routers.users import ServiceTokenRequest, issue_service_token
    with pytest.raises(HTTPException) as e:
        issue_service_token(ServiceTokenRequest(agent="fin", sub="own@x.ru"), users)
    assert e.value.status_code == 403


def test_r02_viewer_cannot_delete(c, monkeypatch):
    from fastapi.testclient import TestClient
    import auth
    import main
    async def viewer():
        return {"email": "v@x.ru", "role": "viewer", "id": 9}
    main.app.dependency_overrides[auth.get_current_user] = viewer
    try:
        r = TestClient(main.app).delete("/api/orders/o1")          # без «with»: startup не запускается
    finally:
        main.app.dependency_overrides.clear()
    assert r.status_code == 403


# ── неверный показ ───────────────────────────────────────────────────────────

def _split():
    from routers.finance import money_split
    return money_split(None, False)


def test_s01_accepted_unpaid_with_master_is_debt(c):
    exp(c, "e1", 1400, master_id="m1", settled_by="none")
    assert _split()["we_owe"]["total"] == 1400


def test_s01b_accepted_unpaid_extra_is_debt(c):
    ins(c, "order_extras", id="x1", order_id="o1", title="Доп", price=9000, cost=5000)
    exp(c, "e1", 2000, master_id="m1", settled_by="none", extra_id="x1")
    r = _split()
    assert (r["to_spend"]["total"], r["we_owe"]["total"]) == (3000, 2000)


def test_s01c_transit_accepted_unpaid_is_not_spent(c):
    ins(c, "estimate_sets", id="s1", order_id="o1", title="s1", status="approved", payment_type="transit")
    exp(c, "e1", 20000, master_id="m1", settled_by="none")
    r = _split()
    assert (r["spent"]["total"], r["we_owe"]["total"]) == (0, 20000)


def test_d04c_fixed_month_already_accrued_by_hand_is_not_doubled(c):
    from routers.finance import list_fixed_obligations
    ins(c, "fixed_obligations", id="f1", name="Аренда мастерской", amount=4000, active=1, master_id="m1", created_at="2026-07-05")
    ins(c, "master_ledger", id="l1", master_id="m1", kind="accrual", amount=4000, happened_at="2026-11-01", note="Аренда мастерской — 2026-11")
    list_fixed_obligations("2026-11")
    assert balance() == 4000


def test_s02_unmarked_payout_is_named(c):
    cred(c, "c1", "Пётр", 10000)
    exp(c, "e1", 10000, order_id=None, purpose="contractor_pay", master_id="m1")
    r = _split()
    assert r["to_spend"]["total"] == 0 or any("Пётр" in w["message"] for w in r["warnings"])


def test_s03_split_in_transit_keeps_fact(c):
    from routers.orders import SplitIn, SplitPart, _transit_facts, split_expense
    ins(c, "estimate_sets", id="s1", order_id="o1", title="s1", status="approved", payment_type="transit")
    exp(c, "e1", 45500, zenmoney_tx_id="z1")
    split_expense("o1", "e1", SplitIn(parts=[SplitPart(amount=40000, category="work"), SplitPart(amount=5500, category="other")]))
    assert _transit_facts(c)["o1"]["fact"] == 45500


def test_s04_invoice_honours_discount(c, monkeypatch, tmp_path):
    import argparse
    import pathlib
    exists = pathlib.Path.exists

    def safe(p, *a, **k):
        try:
            return exists(p, *a, **k)
        except PermissionError:      # логотипы /opt/ai-os закрыты для не-root
            return False
    monkeypatch.setattr(pathlib.Path, "exists", safe)
    import invoice
    ins(c, "estimate_sets", id="s1", order_id="o1", title="s1", status="approved", payment_type="cash")
    ins(c, "estimate_items", id="i1", set_id="s1", title="Стол", quantity=1, cost_total=1, sale_price=100000, sort_order=0)
    c.execute("UPDATE orders SET discount=10000, price_plan=100000"); c.commit()
    import db as dbm
    real, got = sqlite3.connect, {}
    monkeypatch.setattr(sqlite3, "connect", lambda p, *a, **k: real(dbm.PRODUCTION_DB if "production.db" in str(p) else p, *a, **k))
    monkeypatch.setattr(invoice, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(invoice, "build_html", lambda d: got.update(d) or "")
    monkeypatch.setattr(invoice, "html_to_pdf", lambda h, o: o)
    invoice.cmd_order(argparse.Namespace(order="ORD-901", set_id="s1", num="TEST", bank="tbank", logo="pbpb"))
    assert sum(i["price"] * i["qty"] for i in got["items"]) == 90000


def test_s07_rolled_back_payout_is_not_called_allocated(c, monkeypatch):
    """Выплата 10 500 = 1 400 (расход был) + 9 100 (новый). После отката группы 9 100 снова не разнесены."""
    from routers.expenses import delete_group
    from routers import expenses as ex
    exp(c, "e1", 1400, master_id="m1", settled_by="cash", zenmoney_tx_id="z1")
    exp(c, "e2", 9100, master_id="m1", settled_by="cash", zenmoney_tx_id="z1", group_id="g1")
    delete_group("g1")
    import db as dbm
    monkeypatch.setattr(dbm, "ZENMONEY_DB", dbm.FINANCE_DB)      # пустая: без боевых zm_links
    _, zen, _ = ex._allocated_ids()
    assert "z1" not in zen


def test_s08_order_status_change_is_in_journal(c):
    """Держит единственную дверь _apply_status; production.py YOS ходит мимо неё."""
    import pathlib
    src = pathlib.Path("/opt/ai-os/tools/production.py").read_text()
    assert "UPDATE orders SET {sets}" not in src


def test_s09_unopened_month_is_accrued(c):
    """Аренда заведена в сентябре, октябрь никто не открывал: в ноябре долг всё равно за три месяца."""
    from routers.finance import list_fixed_obligations
    ins(c, "fixed_obligations", id="f1", name="Аренда", amount=4000, active=1, master_id="m1", created_at="2026-09-01")
    list_fixed_obligations("2026-09")
    list_fixed_obligations("2026-11")
    assert {r[0] for r in c.execute("SELECT period FROM creditors")} >= {"2026-09", "2026-10", "2026-11"}


def test_s05_history_search_ignores_cyrillic_case(tmp_path, monkeypatch):
    from routers import period_accounts as pa
    a = sqlite3.connect(tmp_path / "ana.db")
    a.executescript("CREATE TABLE contractors(id,name); CREATE TABLE contractor_events(id,contractor_id,happened_at);"
                    "INSERT INTO contractors VALUES (1,'Спектр-Колор');")
    a.commit(); a.close()
    monkeypatch.setattr(pa, "ANALYTICS_DB", tmp_path / "ana.db")
    assert len(pa.contractor_history("спектр", 0)) == 1


def test_s06_order_kind_is_asked_for_models(c):
    from routers.orders import create_order
    with pytest.raises(HTTPException):
        asyncio.run(create_order({"title": "3D-модель кресла 02"}, {"email": "t@x", "role": "admin"}))


# Ошибки, до которых очередь не дошла (№ 1–5 и 21 исправлены 28.12.2026)
NOT_FIXED = [
    "test_d05_delete_fixed_keeps_past_accruals",
    "test_d06_rename_master_keeps_balance",
    "test_d07_delete_master_with_money_is_refused",
    "test_d09_delete_cash_movement_of_expense_is_refused",
    "test_d10_delete_written_off_stock_returns_it",
    "test_d11_new_version_does_not_duplicate_paid_obligation",
    "test_d12_blur_on_approved_title_keeps_drafts",
    "test_d13_keep_actual_does_not_kill_approved",
    "test_d14_catalog_delete_keeps_approved_estimates",
    "test_d15_cost_fill_keeps_manual_cost",
    "test_d16_catalog_save_keeps_bindings",
    "test_r02_viewer_cannot_delete",
    "test_s01_accepted_unpaid_with_master_is_debt",
    "test_s01b_accepted_unpaid_extra_is_debt",
    "test_s01c_transit_accepted_unpaid_is_not_spent",
    "test_s02_unmarked_payout_is_named",
    "test_s03_split_in_transit_keeps_fact",
    "test_s04_invoice_honours_discount",
    "test_s07_rolled_back_payout_is_not_called_allocated",
    "test_s08_order_status_change_is_in_journal",
    "test_s05_history_search_ignores_cyrillic_case",
    "test_s06_order_kind_is_asked_for_models",
]
for _n in NOT_FIXED:
    globals()[_n] = pytest.mark.xfail(strict=True, reason="ошибка из errors.md ещё не исправлена")(globals()[_n])

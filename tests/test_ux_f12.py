"""Поля для чтения под новые экраны (28.12.2026): «ждёт с» и «за что» в сальдо, подсказка
«как в прошлый раз» и доля месяца в «Разноске», строки действующей сметы в карточке заказа.

Все они только показывают: суммы, сальдо и факт ни одно из них не меняет."""
import sqlite3
from datetime import date

import pytest

from test_link_bank_expenses import env  # noqa: F401 — finance.db и zenmoney.db с минимальной схемой

U = {"email": "yuranek@pbpb.club", "role": "admin"}


def _e(effect, day, order=None, plan=False, ref="r"):
    return {"kind": "accrual" if effect > 0 else "payment", "effect": effect, "date": day, "order_id": order,
            "order_number": order, "order_title": order and f"Заказ {order}", "title": "Работа", "ref_id": ref, "plan": plan}


class TestОткрытыеНачисления:
    def calc(self, *entries):
        from routers.ledger import _open_accruals
        return _open_accruals(list(entries))

    def test_выплата_гасит_сначала_свой_заказ(self):
        r = self.calc(_e(10_000, "2026-10-01", "A"), _e(8_000, "2026-11-01", "B"), _e(-8_000, "2026-11-05", "B"))
        assert [(x["order_id"], x["rest"], x["date"]) for x in r] == [("A", 10_000, "2026-10-01")]

    def test_лишнее_идёт_на_самое_старое(self):
        r = self.calc(_e(10_000, "2026-10-01", "A"), _e(8_000, "2026-11-01", "B"), _e(-12_000, "2026-11-05", "B"))
        assert [(x["order_id"], x["rest"]) for x in r] == [("A", 6_000)]

    def test_сумма_остатков_равна_сальдо(self):
        es = [_e(10_000, "2026-10-01", "A"), _e(700.5, "2026-10-02", None, ref="x"), _e(8_000, "2026-11-01", "B", plan=True),
              _e(-3_000, "2026-10-20"), _e(-1_200.25, "2026-11-05", "B")]
        r = self.calc(*es)
        assert round(sum(x["rest"] for x in r), 2) == round(sum(e["effect"] for e in es), 2)
        assert next(x for x in r if x["order_id"] == "B")["plan"] == 6_799.75

    def test_переплата_ничего_не_оставляет(self):
        assert self.calc(_e(5_000, "2026-10-01", "A"), _e(-9_000, "2026-10-02")) == []


def test_сальдо_прежнее_и_раскладка_с_ним_сходится(env):
    from routers.ledger import balances
    env.execute("INSERT INTO masters (id, name, role) VALUES ('m-1','Стекло Люкс','Подрядчик')")
    env.execute("UPDATE expenses SET master_id='m-1' WHERE id LIKE '%1'")
    env.commit()
    row = next(r for r in balances()["items"] if r["master_id"] == "m-1")
    assert row["balance"] == 9_048 and row["state"] == "we_owe"
    assert [(a["title"], a["rest"]) for a in row["open_accruals"]] == [("Temple", 9_048)]


def _tx(tid, day, amount, name):
    import db
    f = sqlite3.connect(db.FINANCE_DB)
    f.execute("INSERT INTO transactions (id,bank,date,amount,direction,counterparty,purpose) VALUES (?,?,?,?,'out',?,'счёт')",
              (tid, "tbank", day, amount, name))
    f.commit(); f.close()


def _inbox(**kw):
    from routers import expenses as x
    a = dict(source="bank", date_from=None, date_to=None, search=None, amount_min=None, amount_max=None,
             show_dismissed=False, transaction_id=None, limit=100, user=U)
    return x.inbox(**{**a, **kw})


class TestКакВПрошлыйРаз:
    def allocate(self, c, tx, order="o-1", eid="e-old", creditor=None):
        c.execute("INSERT INTO expenses (id, order_id, title, amount, category, expense_date, source, finance_tx_id, creditor_id)"
                  " VALUES (?,?,'Стекло',100,'material','2026-10-27','bank',?,?)", (eid, order, tx, creditor))
        c.commit()

    def hint(self, tx="8718"):
        return next(t for t in _inbox()["items"] if t["id"] == tx)["last_time"]

    def test_подсказывает_заказ_прошлого_платежа(self, env):
        assert self.hint() is None
        self.allocate(env, "8717")
        h = self.hint()
        assert (h["order_id"], h["category"], h["creditor_id"]) == ("o-1", "material", None)

    def test_строка_сметы_только_если_платёж_в_неё_помещается(self, env):
        env.execute("INSERT INTO creditors (id, name, total, paid, status, order_id) VALUES ('c-9','Стекло',50000,0,'open','o-1')")
        self.allocate(env, "8717", creditor="c-9")
        assert self.hint()["creditor_id"] == "c-9"
        assert self.hint()["line_rest"] > 0
        env.execute("UPDATE creditors SET total = 5000 WHERE id='c-9'"); env.commit()
        assert self.hint()["creditor_id"] is None

    @pytest.mark.parametrize("sql", ["UPDATE orders SET status='completed' WHERE id='o-1'",
                                     "UPDATE orders SET archived=1 WHERE id='o-1'"])
    def test_закрытый_заказ_не_предлагается(self, env, sql):
        self.allocate(env, "8717"); env.execute(sql); env.commit()
        assert self.hint() is None

    def test_разделённый_платёж_не_подсказка(self, env):
        self.allocate(env, "8717"); self.allocate(env, "8717", order="o-2", eid="e-2")
        assert self.hint() is None

    def test_берётся_последний_платёж_а_не_последний_удобный(self, env):
        self.allocate(env, "8717")
        _tx(8720, "2026-10-28", 500, "ООО Стекло Люкс")          # регистр другой — получатель тот же
        self.allocate(env, "8720", order="o-2", eid="e-3")
        assert self.hint()["order_id"] == "o-2"


    def rule(self, c, master="m-9", name="ооо стекло люкс"):
        c.executemany("INSERT INTO masters (id, name, role) VALUES (?,?,'Подрядчик')", [("m-9", "Андрей Тестов"), ("m-8", "Пётр Образцов")])
        c.execute("INSERT INTO payee_rules (pattern, match_type, entity_type, entity_id, display_name) VALUES (?,'exact','master',?,'Мастер')", (name, master))
        c.commit()

    def test_мастер_из_правила_если_прошлый_платёж_без_мастера(self, env):
        self.allocate(env, "8717"); self.rule(env)
        h = self.hint()
        assert (h["master_id"], h["supplier"]) == ("m-9", "Андрей Тестов")

    def test_разнесённое_по_подсказке_видит_лицевой_счёт(self, env):
        from routers.expenses import Allocation, FromTxIn, create_from_tx
        from routers.ledger import balances
        self.allocate(env, "8717"); self.rule(env)
        env.execute("INSERT INTO master_ledger (id, master_id, kind, amount, happened_at) VALUES ('ml-1','m-9','accrual',20000,'2026-10-01')")
        env.commit()
        h = self.hint()
        create_from_tx(FromTxIn(source="bank", tx_id="8718", title="Оплата", allocations=[Allocation(
            order_id=h["order_id"], amount=16_636, category=h["category"], master_id=h["master_id"], supplier=h["supplier"])]))
        assert next(r for r in balances()["items"] if r["master_id"] == "m-9")["balance"] == 3_364

    def test_правило_и_прошлый_платёж_о_разных_людях(self, env):
        self.allocate(env, "8717"); self.rule(env)
        env.execute("UPDATE expenses SET master_id='m-8' WHERE id='e-old'"); env.commit()
        assert self.hint() is None
        env.execute("UPDATE expenses SET master_id='m-9' WHERE id='e-old'"); env.commit()
        assert self.hint()["master_id"] == "m-9"

    @pytest.mark.parametrize("sql", ["UPDATE expenses SET extra_id='x-1' WHERE id='e-old'",
                                     "UPDATE expenses SET settled_by='offset' WHERE id='e-old'"])
    def test_допработа_и_зачёт_не_подсказка(self, env, sql):
        env.execute("INSERT INTO order_extras (id, order_id, title) VALUES ('x-1','o-1','Допработа')")
        self.allocate(env, "8717")
        assert self.hint()
        env.execute(sql); env.commit()
        assert self.hint() is None

    def test_принятая_неоплаченная_работа_не_подсказка(self, env):
        self.allocate(env, "8717"); self.rule(env)
        env.execute("INSERT INTO expenses (id, order_id, title, amount, category, master_id, settled_by) VALUES ('e-n','o-1','Остаток',500,'work','m-9','none')")
        env.commit()
        assert self.hint() is None


    def test_более_поздний_платёж_старому_не_подсказка(self, env):
        _tx(8720, "2026-11-20", 500, "ООО Стекло Люкс")
        self.allocate(env, "8720")
        assert self.hint() is None

    def test_внесённое_руками_на_ту_же_сумму_не_подсказка(self, env):
        """«Записать оплату» в «Мы должны», потом то же списание приходит из выписки."""
        self.allocate(env, "8717")
        assert self.hint()
        env.execute("INSERT INTO expenses (id, order_id, title, amount, category, expense_date, source, settled_by)"
                    " VALUES ('e-h','o-1','Оплата',16636,'work','2026-10-25','manual','cash')")
        env.commit()
        assert self.hint() is None
        env.execute("UPDATE expenses SET expense_date='2026-08-01' WHERE id='e-h'"); env.commit()
        assert self.hint()


class TestОплатаПринятойРаботы:
    """«Записать оплату» по остатку «ещё должны»: сальдо падает, себестоимость стоит."""

    @pytest.fixture
    def work(self, env):
        from routers.ledger import RecognizeWorkIn, recognize_work
        env.execute("INSERT INTO masters (id, name, role) VALUES ('m-9','Андрей Тестов','Мастер')")
        env.execute("INSERT INTO expenses (id, order_id, title, amount, category, expense_date, source, master_id, settled_by)"
                    " VALUES ('e-p','o-2','Сборка',25000,'work','2026-11-01','manual','m-9','cash')")
        env.commit()
        recognize_work(RecognizeWorkIn(order_id="o-2", master_id="m-9", total=40_000, paid_expense_ids=["e-p"], title="Сборка"))
        return env

    def state(self, c):
        from routers.ledger import balances
        from routers.orders import _plan_fact
        row = next((r for r in balances()["items"] if r["master_id"] == "m-9"), None)
        return (row["balance"] if row else 0, _plan_fact(c, "o-2", 0, 0)["cost_fact"], row and row["open_accruals"][0]["unpaid"])

    def pay(self, row, amount):
        """Те же запросы, что шлёт PayAcceptedModal."""
        from routers.orders import ExpenseIn, SplitIn, SplitPart, split_expense, update_expense
        left = row["amount"] - amount
        if left:
            split_expense("o-2", row["expense_id"], SplitIn(parts=[SplitPart(amount=a, category="work") for a in (amount, left)]))
        update_expense("o-2", row["expense_id"], ExpenseIn(title=row["title"], amount=amount, category="work", settled_by="cash",
                                                           expense_date="2026-12-01", payment_source=None))

    def test_целиком(self, work):
        balance, cost, unpaid = self.state(work)
        assert (balance, cost, [u["amount"] for u in unpaid]) == (15_000, 40_000, [15_000])
        self.pay(unpaid[0], 15_000)
        assert self.state(work)[:2] == (0, 40_000)

    def test_частями(self, work):
        self.pay(self.state(work)[2][0], 6_000)
        balance, cost, unpaid = self.state(work)
        assert (balance, cost, [u["amount"] for u in unpaid]) == (9_000, 40_000, [9_000])
        self.pay(unpaid[0], 9_000)
        assert self.state(work)[:2] == (0, 40_000)

    def cash(self, c, *ids):
        """Обе части заплачены из кассы: у каждой своё движение."""
        from routers.orders import ExpenseIn, update_expense
        c.execute("INSERT INTO funds (id, name, kind) SELECT 'f-c','Касса','cash' WHERE NOT EXISTS (SELECT 1 FROM funds WHERE kind='cash')")
        c.commit()
        for i in ids:
            r = c.execute("SELECT * FROM expenses WHERE id=?", (i,)).fetchone()
            update_expense("o-2", i, ExpenseIn(title=r["title"], amount=r["amount"], category="work", payment_source="cash_fund"))

    def two_payments(self, c):
        """Должны 15 000: заплатили 6 000, потом 9 000. Возвращает id обеих оплат."""
        first = self.state(c)[2][0]
        self.pay(first, 6_000)
        second = self.state(c)[2][0]
        self.pay(second, 9_000)
        self.cash(c, first["expense_id"], second["expense_id"])
        return first["expense_id"], second["expense_id"]

    @pytest.mark.parametrize("with_group", [True, False])
    @pytest.mark.parametrize("old_group", [False, True])
    def test_удаление_одной_оплаты_не_трогает_другую(self, work, with_group, old_group):
        """Ревью 28.12.2026: удаление ошибочных 9 000 стирало и настоящие 6 000. old_group —
        строки, поделённые до правки: общая группа у них уже записана в базе."""
        from routers.orders import delete_expense
        one, two = self.two_payments(work)
        if old_group:
            work.execute("UPDATE expenses SET group_id='g-old' WHERE id IN (?,?)", (one, two)); work.commit()
        assert delete_expense("o-2", two, with_group=with_group)["deleted"] == 1
        assert self.state(work)[:2] == (9_000, 31_000)
        assert [tuple(r) for r in work.execute("SELECT expense_id, amount FROM fund_transactions")] == [(one, 6_000)]

    def test_вернуть_в_неоплаченные_сохраняет_себестоимость(self, work):
        """Тот же запрос, что шлёт окно удаления: работа принята, денег не было."""
        from routers.orders import ExpenseIn, update_expense
        one, two = self.two_payments(work)
        update_expense("o-2", two, ExpenseIn(title="Сборка", amount=9_000, category="work", settled_by="none",
                                             payment_source=None, accountable_person_id=None))
        balance, cost, unpaid = self.state(work)
        assert (balance, cost, [u["amount"] for u in unpaid]) == (9_000, 40_000, [9_000])
        assert [r["expense_id"] for r in work.execute("SELECT expense_id FROM fund_transactions")] == [one]

    def test_деление_без_операции_группы_не_создаёт(self, work):
        """Общая группа значит «части одной операции»: по ней откатывают целиком и отказывают в привязке."""
        row = self.state(work)[2][0]
        self.pay(row, 6_000)
        assert not work.execute("SELECT 1 FROM expenses WHERE group_id IS NOT NULL").fetchone()

    def test_части_одной_операции_удаляются_вместе(self, env):
        from routers.orders import SplitIn, SplitPart, delete_expense, split_expense
        env.execute("INSERT INTO expenses (id, order_id, title, amount, category, expense_date, source, finance_tx_id)"
                    " VALUES ('e-b','o-2','Стекло',16636,'material','2026-10-28','bank','8718')")
        env.commit()
        split_expense("o-2", "e-b", SplitIn(parts=[SplitPart(amount=16_000, category="material"), SplitPart(amount=636, category="delivery")]))
        # Чужая строка в той же группе, но без этой операции, остаётся
        gid = env.execute("SELECT group_id FROM expenses WHERE id='e-b'").fetchone()[0]
        env.execute("INSERT INTO expenses (id, order_id, title, amount, category, group_id) VALUES ('e-x','o-2','Другое',10,'other',?)", (gid,))
        env.commit()
        assert gid and delete_expense("o-2", "e-b", with_group=True)["deleted"] == 2
        assert env.execute("SELECT 1 FROM expenses WHERE id='e-x'").fetchone()

    def test_карточка_заказа_отличает_принятое_от_оплаченного(self, work):
        from routers.orders import list_obligations
        o = list_obligations("o-2")["items"][0]
        assert (o["paid"], o["settled"]["none"]) == (40_000, 15_000)


def test_скрытое_не_считается_разнесённым(env):
    today = date.today().isoformat()
    for i, a in ((9001, 3_000), (9002, 1_000), (9003, 6_000)):
        _tx(i, today, a, f"ООО {i}")
    env.execute("INSERT INTO expenses (id, order_id, title, amount, category, expense_date, source, finance_tx_id)"
                " VALUES ('e-m','o-1','А',3000,'material',?,'bank','9001')", (today,))
    env.execute("INSERT INTO inbox_dismissed (source, tx_id, reason) VALUES ('bank-out','9003','Не разобрать')")
    env.commit()
    assert _inbox()["month"] == {"month": today[:7], "total": 4_000, "left": 1_000, "done": 3_000, "hidden": 6_000}


def test_привязка_сверяется_с_планом_а_не_с_остатком(env):
    """Расход уже учтён по имени и съел остаток строки; привязать его всё равно можно."""
    from routers.expenses import router  # noqa: F401
    from routers.obligation_links import LinkObligationsIn, link_obligations
    from routers.orders import list_obligations
    env.execute("INSERT INTO masters (id, name, role) VALUES ('m-9','Андрей Тестов','Мастер')")
    env.execute("INSERT INTO creditors (id, name, total, paid, status, order_id) VALUES ('c-9','Андрей Тестов',82000,0,'open','o-2')")
    env.execute("INSERT INTO expenses (id, order_id, title, amount, category, expense_date, source, master_id, supplier)"
                " VALUES ('e-9','o-2','Сборка',60000,'work','2026-11-01','manual','m-9','Андрей Тестов')")
    env.commit()
    o = list_obligations("o-2")["items"][0]
    assert (o["rest"], o["planned_amount"] - o["paid"]) == (22_000, 82_000)
    r = link_obligations(LinkObligationsIn(order_id="o-2", links=[{"creditor_id": "c-9", "expense_ids": ["e-9"]}], dry_run=True), U)
    assert r["obligations"][0]["rest_after"] == 22_000


def test_доля_месяца_сходится_с_очередью(env):
    today = date.today().isoformat()
    _tx(9001, today, 3_000, "ООО А"); _tx(9002, today, 1_000, "ООО Б")
    env.execute("INSERT INTO expenses (id, order_id, title, amount, category, expense_date, source, finance_tx_id)"
                " VALUES ('e-m','o-1','А',3000,'material',?,'bank','9001')", (today,))
    env.commit()
    assert _inbox()["month"] == {"month": today[:7], "total": 4_000, "left": 1_000, "done": 3_000, "hidden": 0}
    # Отбор или неполная очередь — доли нет: считать её не из чего
    assert _inbox(search="ООО")["month"] is None
    assert _inbox(limit=1)["month"] is None


def test_строки_заказа_знают_свою_смету_и_остаток(env):
    from routers.orders import list_obligations
    c = env
    for s, st in (("s-old", "superseded"), ("s-new", "approved")):
        c.execute("INSERT INTO estimate_sets (id, order_id, status) VALUES (?,'o-1',?)", (s, st))
        c.execute("INSERT INTO estimate_items (id, set_id, title) VALUES (?,?,'Изделие')", (f"i-{s}", s))
        c.execute("INSERT INTO estimate_lines (id, item_id, title, type) VALUES (?,?,'Стекло','material')", (f"l-{s}", f"i-{s}"))
    c.execute("UPDATE creditors SET estimate_line_id='l-s-old' WHERE id='c-0'")
    # Оплата привязана операцией без расхода: «оплачено» по расходам 0, а остаток её видит
    c.execute("INSERT INTO creditors (id, name, total, paid, status, order_id, estimate_line_id) VALUES ('c-7','Л',1000,400,'partial','o-1','l-s-new')")
    c.commit()
    r = list_obligations("o-1")
    by = {o["creditor_id"]: o for o in r["items"]}
    assert r["active_set"]["id"] == "s-new"
    assert (by["c-0"]["set_id"], by["c-7"]["set_id"], by["c-1"]["set_id"]) == ("s-old", "s-new", None)
    assert by["c-7"]["rest"] == 600 and by["c-0"]["rest"] == 0


def test_принятая_строка_без_расхода_показывает_неоплаченное(env):
    """Приняли 41 300, оплатили 17 300, расхода «ещё должны» нет: 24 000 не должны пропасть из вида."""
    from routers.orders import list_obligations
    env.execute("INSERT INTO masters (id, name, role) VALUES ('m-9','Андрей Тестов','Мастер')")
    env.execute("INSERT INTO creditors (id, name, total, paid, status, closed_reason, order_id)"
                " VALUES ('c-9','Андрей Тестов',41300,0,'closed','recognized','o-2')")
    env.execute("INSERT INTO expenses (id, order_id, title, amount, category, expense_date, source, master_id, creditor_id)"
                " VALUES ('e-9','o-2','Стекло',17300,'material','2026-11-01','manual','m-9','c-9')")
    env.commit()
    line = lambda: next(o for o in list_obligations("o-2")["items"] if o["creditor_id"] == "c-9")
    assert (line()["rest"], line()["accepted_rest"]) == (0, 24_000)
    env.execute("INSERT INTO expenses (id, order_id, title, amount, category, master_id, creditor_id, settled_by)"
                " VALUES ('e-10','o-2','Остаток',24000,'material','m-9','c-9','none')"); env.commit()
    assert (line()["settled"]["none"], line()["accepted_rest"]) == (24_000, 0)      # второй раз не считаем
    env.execute("UPDATE creditors SET closed_reason='manual' WHERE id='c-9'"); env.execute("DELETE FROM expenses WHERE id='e-10'"); env.commit()
    assert line()["accepted_rest"] == 0      # списали прикидку: долга нет


def test_битая_дата_не_гасит_подсказки_у_всей_очереди(env):
    env.execute("INSERT INTO expenses (id, order_id, title, amount, category, expense_date, source, finance_tx_id)"
                " VALUES ('e-old','o-1','Стекло',100,'material','2026-10-27','bank','8717')")
    env.execute("INSERT INTO expenses (id, order_id, title, amount, category, expense_date, source)"
                " VALUES ('e-bad','o-1','Руками',777,'work','27.10.2026','manual')")
    env.commit()
    _tx(8721, "не дата", 500, "ООО Стекло Люкс")
    r = _inbox(); by = {t["id"]: t for t in r["items"]}
    assert by["8718"]["last_time"] and not r["hints_failed"]
    assert by["8721"]["last_time"] is None
    # Та же сумма, а день неизвестен: возможно, это она и есть — без подсказки
    env.execute("UPDATE expenses SET amount=16636 WHERE id='e-bad'"); env.commit()
    assert next(t for t in _inbox()["items"] if t["id"] == "8718")["last_time"] is None


def test_сбой_подсказок_виден_в_журнале_и_на_экране(env, monkeypatch, caplog):
    from routers import expenses as x
    monkeypatch.setattr(x, "_last_time_hints", lambda items: 1 / 0)
    r = _inbox()
    assert r["items"] and r["hints_failed"] is True
    assert "ZeroDivisionError" in caplog.text


@pytest.mark.parametrize("kind", ["personal", "self"])
def test_личное_и_перевод_себе_в_доле_месяца_не_разнесены(env, kind):
    today = date.today().isoformat()
    for i, a, n in ((9001, 3_000, "ООО А"), (9002, 1_000, "ООО Б"), (9003, 6_000, "Свой Получатель")):
        _tx(i, today, a, n)
    env.execute("INSERT INTO expenses (id, order_id, title, amount, category, expense_date, source, finance_tx_id)"
                " VALUES ('e-m','o-1','А',3000,'material',?,'bank','9001')", (today,))
    env.execute("INSERT INTO payee_rules (pattern, match_type, entity_type, display_name) VALUES ('свой получатель','exact',?,'Своё')", (kind,))
    env.commit()
    assert _inbox()["month"] == {"month": today[:7], "total": 4_000, "left": 1_000, "done": 3_000, "hidden": 6_000}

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
        _tx(8720, "2026-10-29", 500, "ООО Стекло Люкс")          # регистр другой — получатель тот же
        self.allocate(env, "8720", order="o-2", eid="e-3")
        assert self.hint()["order_id"] == "o-2"


def test_доля_месяца_сходится_с_очередью(env):
    today = date.today().isoformat()
    _tx(9001, today, 3_000, "ООО А"); _tx(9002, today, 1_000, "ООО Б")
    env.execute("INSERT INTO expenses (id, order_id, title, amount, category, expense_date, source, finance_tx_id)"
                " VALUES ('e-m','o-1','А',3000,'material',?,'bank','9001')", (today,))
    env.commit()
    assert _inbox()["month"] == {"month": today[:7], "total": 4_000, "left": 1_000, "done": 3_000}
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

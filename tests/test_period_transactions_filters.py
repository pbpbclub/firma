"""period-transactions для MCP find_transactions (11.12.2026): сумма, поиск словами, подпись разноски.

Только временные базы, как в test_period_accounts_rows.py.
"""
import sqlite3
import sys
import types
from datetime import date

from routers import period_accounts as reports


def _bank(tmp_path, monkeypatch):
    bank = tmp_path / "bank.db"
    categories = tmp_path / "categories.db"
    with sqlite3.connect(bank, timeout=15) as conn:
        conn.execute("""CREATE TABLE transactions(id INTEGER PRIMARY KEY, date TEXT, account TEXT,
                      bank TEXT, direction TEXT, amount REAL, counterparty TEXT, purpose TEXT)""")
        conn.executemany("INSERT INTO transactions VALUES (?,?,?,?,?,?,?,?)", [
            (1, "2026-11-03", "A", "B", "in", 54000, "ИП ЧАЙНИК ВСЕВОЛОД", "Оплата по счёту 129-Н/26"),
            (2, "2026-11-04", "A", "B", "in", 11500, "ООО ЛОРО", "Аванс за перегородку"),
            (3, "2026-11-05", "A", "B", "out", 54000, "СТЕКЛО ЛЮКС", "Стекло флутис"),
        ])
    with sqlite3.connect(categories, timeout=15) as conn:
        conn.execute("CREATE TABLE tx_categories(tx_id INTEGER PRIMARY KEY,category TEXT)")
    monkeypatch.setattr(reports, "FINANCE_DB", bank)
    monkeypatch.setattr(reports, "ANALYTICS_DB", categories)


def _rows(**kw):
    kw.setdefault("offset", 0)
    kw.setdefault("limit", 50)
    return reports.period_transactions(date(2026, 11, 1), date(2026, 11, 30), **kw)["items"]


def test_сумма(tmp_path, monkeypatch):
    _bank(tmp_path, monkeypatch)
    assert [r["id"] for r in _rows(amount_min=53999.5, amount_max=54000.5)] == [3, 1]
    assert [r["id"] for r in _rows(amount_min=54000, amount_max=54000, direction="in")] == [1]


def test_поиск_словами_без_регистра(tmp_path, monkeypatch):
    _bank(tmp_path, monkeypatch)
    assert [r["id"] for r in _rows(search="чайник оплата")] == [1]     # слова из разных полей
    assert [r["id"] for r in _rows(search="Лоро")] == [2]
    assert _rows(search="лоро стекло") == []                          # все слова обязательны


def test_подпись_разноски(tmp_path, monkeypatch):
    _bank(tmp_path, monkeypatch)
    fake = types.SimpleNamespace(build=lambda with_transactions=False: {
        "degraded": [], "map": {"bank:2": [{"label": "ORD-045 MIRRA", "kind": "payment"}]}})
    monkeypatch.setitem(sys.modules, "alloc_map", fake)
    rows = {r["id"]: r for r in _rows(with_allocation=True)}
    assert rows[2]["allocated_to"] == ["ORD-045 MIRRA"]
    assert rows[1]["allocated_to"] == []
    assert [r["id"] for r in _rows(allocated=False, with_allocation=True)] == [3, 1]

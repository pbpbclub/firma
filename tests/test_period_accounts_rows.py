"""Cross-year reconciliation of legacy cash-basis reports, using only temporary databases."""
import sqlite3
from datetime import date

from routers import period_accounts as reports


def test_cross_year_source_rows(tmp_path, monkeypatch):
    bank = tmp_path / "bank.db"
    categories = tmp_path / "categories.db"
    with sqlite3.connect(bank, timeout=15) as conn:
        conn.execute("""CREATE TABLE transactions(id INTEGER PRIMARY KEY, date TEXT, account TEXT,
                      bank TEXT, direction TEXT, amount REAL, counterparty TEXT, purpose TEXT)""")
        conn.executemany("INSERT INTO transactions VALUES (?,?,?,?,?,?,?,?)", [
            (1, "2025-12-30", "A", "B", "in", 999, "Клиент", "до периода"),
            (2, "2025-12-31", "A", "B", "out", 150, "Свой", "перевод"),
            (3, "2025-12-31", "C", "B", "in", 150, "Свой", "перевод"),
            (4, "2025-12-31", "A", "B", "in", 200, "Клиент", "аванс"),
            (5, "2026-01-01", "A", "B", "out", 40, "Клиент", "возврат"),
            (6, "2026-01-02", "A", "B", "in", 888, "Клиент", "после периода"),
        ])
    with sqlite3.connect(categories, timeout=15) as conn:
        conn.execute("CREATE TABLE tx_categories(tx_id INTEGER PRIMARY KEY,category TEXT)")
        conn.executemany("INSERT INTO tx_categories VALUES (?,?)", [(2,"transfer"), (3,"transfer")])
    monkeypatch.setattr(reports, "FINANCE_DB", bank)
    monkeypatch.setattr(reports, "ANALYTICS_DB", categories)
    start, end = date(2025,12,31), date(2026,1,1)
    for name, income, expense in [("pl",200,40), ("dds",350,190)]:
        result = reports.period(name,start,end)
        assert (result["income"],result["expense"],result["net"]) == (income,expense,160)
    first = reports.period_transactions(start,end,offset=0,limit=2)
    second = reports.period_transactions(start,end,offset=first["next_offset"],limit=2)
    assert [r["id"] for r in first["items"] + second["items"]] == [5,4,3,2]
    assert second["next_offset"] is None
    own = reports.period_transactions(start,end,category="transfer",search="СВОЙ",offset=0,limit=10)
    assert [r["id"] for r in own["items"]] == [3,2]

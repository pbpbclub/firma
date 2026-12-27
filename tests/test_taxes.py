"""Налоги ИП: база только из поступлений, без собственных средств; книга, сверка с бухгалтером, ЕНС.

Инциденты: 29.07.2026 — в базу попадали списания (direction забыт); 27.12.2026 — переводы собственных средств
(25 700 ₽) считались доходом, вычет взносов был 0. Опорные числа 27.12.2026 — расчёт бухгалтера."""
import asyncio
import importlib.util as iu
import json
import os
import sqlite3
import sys
from datetime import date

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

MCP = os.environ.get("FIRMA_MCP_PATH", "/opt/ai-os/services/firma_mcp.py")
SRC = "расчёт бухгалтера"
Y26 = [("2026-03-31", 1483025), ("2026-06-30", 2333730), ("2026-09-21", 1753640), ("2026-12-10", 407840)]
Q4 = dict(year=2026, quarter=4, calc_date="2026-12-27", income_ytd=5978235, tax_ytd=358694, fixed_deduction=57390,
          extra_deduction=56782, deduction=114172, prior_advances=224130, due=20392, preliminary=True, source=SRC)


@pytest.fixture
def api(migrated, monkeypatch):
    import db
    from auth import get_current_user
    from routers import taxes

    class Now(taxes.datetime):
        @classmethod
        def now(cls, tz=None): return cls(2026, 12, 27, 12)

    class Today(date):
        @classmethod
        def today(cls): return cls(2026, 12, 27)
    monkeypatch.setattr(taxes, "datetime", Now)
    monkeypatch.setattr(taxes, "date", Today)
    f = sqlite3.connect(db.FINANCE_DB)
    f.execute("CREATE TABLE IF NOT EXISTS transactions (id INTEGER PRIMARY KEY, bank TEXT, account TEXT, date TEXT, amount REAL,"
              " direction TEXT, counterparty TEXT, purpose TEXT, doc_num TEXT)")
    add = lambda d, a, way="in", who="ООО Клиент", why="оплата": f.execute(  # noqa: E731
        "INSERT INTO transactions (bank, account, date, amount, direction, counterparty, purpose) VALUES ('tbank','a',?,?,?,?,?)",
        (d, a, way, who, why))
    for d, a in Y26:
        add(d, a)
    for d, a in (("2026-08-13", 700), ("2026-12-22", 25000)):
        add(d, a, who="НЕКРАСОВ ЮРИЙ ВЛАДИМИРОВИЧ", why="Перевод с карты *7704, Перевод собственных средств. НДС не облагается.")
    add("2026-05-01", 40000, "out")
    add("2026-11-24", 7000, "out", "МИ ФНС РОССИИ", "ЕНП. НДС не облагается.")
    add("2025-05-01", 1300000)
    f.commit()
    app = FastAPI()
    app.include_router(taxes.router, prefix="/api/taxes")
    app.dependency_overrides[get_current_user] = lambda: {"email": "t@t"}
    c = TestClient(app)
    c.app, c.db, c.fin = app, migrated, f
    yield c
    f.close()


def book(api, year=2026):
    return api.get("/api/taxes/book", params={"year": year}).json()


def post(api, path, code=200, **body):
    r = api.post("/api/taxes/" + path, json=body)
    assert r.status_code == code, r.text
    return r.json() if code == 200 else r.json()["detail"]


def test_matches_accountant(api):
    b = book(api)
    q = b["quarters"][3]
    assert {k: q[k] for k in ("income_ytd", "tax_ytd", "fixed_deduction", "extra_deduction", "deduction", "prior_advances", "due")} == {
        k: Q4[k] for k in ("income_ytd", "tax_ytd", "fixed_deduction", "extra_deduction", "deduction", "prior_advances", "due")}
    assert b["income_excluded"] == 25700 and sum(x["due"] for x in b["quarters"]) == 358694 - 114172
    assert q["deadline"] == "2027-04-28" and b["ens"]["enp_bank"] == 7000
    s = api.get("/api/taxes/summary").json()
    assert (s["income_year"], s["insurance_fixed"], s["insurance_deduction"], s["tax_to_pay"]) == (5978235, 57390, 114172, 20392)


def test_income_breakdown_and_mark(api):
    r = api.get("/api/taxes/income", params={"year": 2026, "quarter": 4}).json()
    assert (r["taxable"], r["excluded"]) == (407840, 25000)
    own = next(i for i in r["items"] if not i["taxable"])
    body = dict(taxable=True, reason="проверка", expected_date=own["date"], expected_amount=1)
    assert api.put(f"/api/taxes/income/{own['id']}", json=body).status_code == 409
    assert api.put(f"/api/taxes/income/{own['id']}", json={**body, "expected_amount": 25000}).json()["record"]["taxable"] is True
    assert book(api)["income_year"] == 6003235
    api.put(f"/api/taxes/income/{own['id']}", json={**body, "expected_amount": 25000, "taxable": None})
    assert book(api)["income_year"] == 5978235


def test_calc_history(api):
    p = post(api, "calcs", **Q4, dry_run=True)
    assert p["check"]["matches"] and not p["warnings"] and not api.get("/api/taxes/history?year=2026").json()["calculations"]
    first = post(api, "calcs", **{**Q4, "calc_date": "2026-12-20", "due": 20000})
    assert first["check"]["diff"] == {"due": 392} and first["warnings"]
    rid = post(api, "calcs", **Q4)["record"]["id"]
    assert post(api, "calcs", **Q4)["status"] == "already_recorded"
    assert post(api, "calcs", 409, **{**Q4, "due": 1})["error"] == "calc_exists"
    assert book(api)["quarters"][3]["check"]["matches"]
    assert [c["state"] for c in api.get("/api/taxes/history?year=2026").json()["calculations"]] == ["current", "history"]
    post(api, f"calcs/{rid}/void", reason="ошибка ввода")
    assert book(api)["quarters"][3]["accountant"]["id"] == first["record"]["id"]
    assert post(api, "calcs", **Q4)["status"] == "recorded"        # после аннулирования вносится заново
    assert post(api, "calcs", 400, **{**Q4, "calc_date": "2027-01-05"})["error"] == "future_date"


def test_ens(api):
    e = dict(entry_date="2026-12-01", source="ЛК ФНС")
    post(api, "ens", kind="saldo", amount=-1500, **e)
    assert post(api, "ens", kind="saldo", amount=-1500, **e)["status"] == "already_recorded"
    assert post(api, "ens", 409, kind="saldo", amount=5, **e)["error"] == "saldo_exists"
    assert post(api, "ens", 409, kind="enp", amount=7000, entry_date="2026-11-25", source="чек")["error"] == "enp_in_bank"
    post(api, "ens", kind="enp", amount=300, entry_date="2026-12-05", source="чек")
    fixed = dict(kind="offset", target="fixed", target_year=2026, **e)
    post(api, "ens", amount=57000, **fixed)
    assert post(api, "ens", 409, amount=1000, **fixed)["error"] == "offset_over_due"
    assert post(api, "ens", 400, kind="offset", amount=1, target="usn", target_year=2026, **e)["error"] == "target_required"
    b = book(api)
    assert (b["ens"]["saldo"]["amount"], b["ens"]["enp_after_saldo"], b["ens"]["enp_bank"], b["ens"]["enp_other"]) == (-1500, 300, 7000, 300)
    assert (b["contributions"][0]["offset"], b["contributions"][0]["rest"]) == (57000, 390)
    assert b["quarters"][3]["deduction"] == 114172                  # вычет от оплаты не зависит


def test_carry_never_counts_twice(api):
    before = book(api, 2025)["quarters"][3]["extra_deduction"], book(api)["quarters"][3]["extra_deduction"]
    assert before == (10000, 56782)
    put = lambda **b: api.put("/api/taxes/extra-carry/2025", json={"note": "решение", **b})  # noqa: E731
    assert put(amount=10001).status_code == 409
    assert put(amount=10000).status_code == 200 and put(amount=5).status_code == 409
    after = book(api, 2025)["quarters"][3]["extra_deduction"], book(api)["quarters"][3]["extra_deduction"]
    assert after == (0, 66782) and sum(after) == sum(before)


def test_tariffs(api):
    assert book(api, 2024)["tariff"] is None and book(api, 2024)["issues"]
    put = lambda **b: api.put("/api/taxes/tariffs/2027", json={"source": "НК РФ", **b}).status_code  # noqa: E731
    assert put(fixed=60000) == 200 and put(fixed=61000) == 409 and put(fixed=61000, expected_fixed=60000) == 200
    import db
    db.ensure_tax_book_schema()
    assert api.db.execute("SELECT fixed FROM tax_tariffs WHERE year=2027").fetchone()[0] == 61000
    row = lambda: tuple(api.db.execute("SELECT fixed, extra_cap, usn_rate, extra_threshold FROM tax_tariffs WHERE year=2027").fetchone())  # noqa: E731
    assert put(fixed=61000, expected_fixed=61000, extra_cap=300000, usn_rate=5, extra_threshold=400000) == 200
    assert put(fixed=62000, expected_fixed=61000) == 200 and row() == (62000, 300000, 5, 400000)
    assert put(fixed=62000, expected_fixed=62000, extra_cap=None) == 200 and row() == (62000, None, 5, 400000)


def test_mcp(api, tmp_path, monkeypatch):
    pytest.importorskip("mcp.server.mcpserver")
    import httpx
    monkeypatch.setenv("FIRMA_TOKEN", "t")
    monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
    sp = iu.spec_from_file_location("firma_mcp_tax", MCP)
    m = iu.module_from_spec(sp)
    sys.modules["firma_mcp_tax"] = m
    sp.loader.exec_module(m)
    if not hasattr(m, "tax_book"):
        pytest.skip("в этой версии сервера инструментов ещё нет")
    real = m.client
    monkeypatch.setattr(m, "client", lambda: httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="http://t",
                                                               headers=real().headers))

    def run(name, **a):
        r = asyncio.run(m.server.call_tool(name, a))
        r = getattr(r, "structured_content", None) or json.loads(r.content[0].text)
        return r.get("result", r)["data"]
    assert run("record_tax_calculation", **Q4, dry_run=True)["status"] == "preview"
    rid = run("record_tax_calculation", **Q4)["record"]["details"]["record"]["id"]
    assert run("record_tax_calculation", **Q4)["record"]["details"]["status"] == "already_recorded"
    assert run("tax_book", year=2026)["quarters"][3]["check"]["matches"] is True
    assert run("tax_book", year=2026, view="income", quarter=3)["excluded"] == 700
    run("void_tax_record", record="calculation", record_id=rid, reason="проверка")
    assert run("record_tax_calculation", **Q4)["record"]["details"]["status"] == "recorded"
    run("record_ens_entry", kind="saldo", entry_date="2026-12-27", amount=100, source="ЛК ФНС")
    run("set_tax_tariff", year=2027, fixed=60000, source="НК РФ")
    run("set_extra_contribution_carry", year=2025, amount=100, note="решение")
    run("mark_tax_income", transaction_id="1", taxable=False, reason="проверка", expected_date="2026-03-31", expected_amount=1483025)
    h = run("tax_book", year=2026, view="history")
    assert [c["state"] for c in h["calculations"]] == ["current", "void"] and len(h["ens_entries"]) == 1

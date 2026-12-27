"""Налоговая книга ИП: УСН «доходы» нарастающим итогом, взносы к вычету, ЕНС (поручение Баффета 27.12.2026).

Расчёт живой — из поступлений выписки и тарифов года. Рядом лежат датированные расчёты бухгалтера
(`tax_calcs`) и движения ЕНС (`tax_ens`): они НЕ подменяют расчёт, а сверяются с ним.

🔒 Взносы уменьшают налог по НАЧИСЛЕНИЮ (подлежат уплате за год), оплаты вычет не ждёт: ИП без работников,
вычет до 100% налога. 1% берётся с дохода нарастающим итогом.
🔒 Двойного зачёта 1% нет по построению: перенос `tax_extra_carry(year)` вычитается из года Y и ровно он же
прибавляется в Y+1.
🔒 ЕНП (деньги ушли в казну) и зачёт (на что налоговая их разнесла) — разные записи, вместе не складываются."""
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

CALC_FIELDS = ("income_quarter", "income_ytd", "tax_ytd", "fixed_deduction", "extra_deduction", "deduction",
               "prior_advances", "due")


def rub(x) -> int:
    """Полные рубли, 50 копеек — вверх (так налог считается в декларации)."""
    return int(Decimal(str(x)).quantize(Decimal(1), ROUND_HALF_UP))


def workday(d: date) -> str:
    """Срок на выходной переезжает на понедельник (праздники не учитываются)."""
    return (d + timedelta(days={5: 2, 6: 1}.get(d.weekday(), 0))).isoformat()


def quarter_deadline(year: int, q: int) -> str:
    return workday(date(year + 1, 4, 28) if q == 4 else date(year, q * 3 + 1, 28))


def income_rows(fconn, conn, year: int) -> list[dict]:
    """Все поступления р/с за год с решением «в базе / нет» и причиной. Единственное место, где решается база."""
    from routers.finance import TRANSFER_REASON, is_own_transfer_tx
    marks = {r["tx_id"]: r for r in conn.execute("SELECT * FROM tax_income_marks")}
    manual = {str(r["tx_id"]) for r in conn.execute(
        "SELECT tx_id FROM inbox_dismissed WHERE reason = ? AND source = 'bank-in'", (TRANSFER_REASON,))}
    out = []
    for r in fconn.execute("""SELECT id, date, bank, amount, counterparty, purpose, doc_num FROM transactions
                               WHERE direction = 'in' AND amount > 0 AND strftime('%Y', date) = ?
                               ORDER BY date, id""", (str(year),)):
        d, tid = dict(r), str(r["id"])
        own = tid in manual or is_own_transfer_tx(r["counterparty"], r["purpose"])
        d.update(quarter=(int(r["date"][5:7]) + 2) // 3, taxable=not own,
                 reason="перевод собственных средств" if own else None, marked=False)
        if tid in marks:
            d.update(taxable=bool(marks[tid]["taxable"]), reason=marks[tid]["reason"], marked=True)
        out.append(d)
    return out


def tariff(conn, year: int):
    r = conn.execute("SELECT * FROM tax_tariffs WHERE year = ?", (year,)).fetchone()
    return dict(r) if r else None


def carry(conn, year: int) -> float:
    r = conn.execute("SELECT amount FROM tax_extra_carry WHERE year = ?", (year,)).fetchone()
    return r["amount"] if r else 0


def extra_of(t, income) -> int:
    if not t:
        return 0
    v = max(0, income - t["extra_threshold"]) * t["extra_rate"] / 100
    return rub(min(v, t["extra_cap"]) if t["extra_cap"] else v)


def taxable_sum(rows, upto=4, only=None) -> float:
    return round(sum(r["amount"] for r in rows if r["taxable"]
                     and (r["quarter"] == only if only else r["quarter"] <= upto)), 2)


def quarters(conn, rows, year: int, upto: int) -> list[dict]:
    t = tariff(conn, year)
    rate = t["usn_rate"] if t else 6.0
    c_out, c_in = carry(conn, year), carry(conn, year - 1)
    out, prev = [], 0
    for q in range(1, upto + 1):
        ytd = taxable_sum(rows, q)
        tax, extra = rub(ytd * rate / 100), extra_of(t, ytd)
        fixed = rub(t["fixed"]) if t else 0
        extra_ded = max(0, extra - rub(c_out)) + rub(c_in)
        ded = min(tax, fixed + extra_ded)
        adv = tax - ded
        out.append({"quarter": q, "income_quarter": taxable_sum(rows, only=q), "income_ytd": ytd,
                    "excluded_quarter": round(sum(r["amount"] for r in rows if r["quarter"] == q and not r["taxable"]), 2),
                    "tax_ytd": tax, "extra_accrued": extra, "fixed_deduction": fixed, "extra_deduction": extra_ded,
                    "deduction": ded, "advance_ytd": adv, "prior_advances": prev, "due": adv - prev,
                    "deadline": quarter_deadline(year, q)})
        prev = adv
    return out


def calcs(conn, year: int) -> list[dict]:
    """История расчётов бухгалтера. Действующий у квартала — самый поздний по дате из неаннулированных."""
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM tax_calcs WHERE year = ? ORDER BY quarter, calc_date DESC, voided_at IS NOT NULL, created_at DESC", (year,))]
    seen = set()
    for r in rows:
        r["preliminary"] = bool(r["preliminary"])
        r["state"] = "void" if r["voided_at"] else "history" if r["quarter"] in seen else "current"
        if r["state"] == "current":
            seen.add(r["quarter"])
    return rows


def compare(calc: dict, q: dict, rows) -> dict:
    """Наш расчёт минус бухгалтерский, по присланным полям; до рубля — сошлось."""
    diff = {f: round(q[f] - calc[f], 2) for f in CALC_FIELDS if calc.get(f) is not None and abs(q[f] - calc[f]) >= 1}
    later = round(sum(r["amount"] for r in rows if r["taxable"] and r["quarter"] <= q["quarter"]
                      and r["date"] > calc["calc_date"]), 2)
    return {"matches": not diff, "diff": diff, "income_after_calc_date": later}


def ens_entries(conn) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM tax_ens ORDER BY entry_date DESC, created_at DESC")]


def offset_sum(entries, target, year, quarter=None) -> float:
    return round(sum(e["amount"] for e in entries if e["kind"] == "offset" and not e["voided_at"]
                     and (e["target"], e["target_year"], e["target_quarter"]) == (target, year, quarter)), 2)


def bank_enp(fconn, year=None) -> list[dict]:
    from routers.taxes import TAX_TX_SQL
    return [dict(r) for r in fconn.execute(
        f"""SELECT id, date, amount, counterparty, purpose, bank FROM transactions WHERE direction = 'out' AND {TAX_TX_SQL}
              AND (? IS NULL OR strftime('%Y', date) = ?) ORDER BY date DESC, id DESC""",
        (year and str(year), year and str(year)))]


def book(fconn, conn, year: int, today: date) -> dict:
    upto = 4 if year < today.year else (today.month + 2) // 3 if year == today.year else 0
    rows, t = income_rows(fconn, conn, year), tariff(conn, year)
    qs, entries, hist = quarters(conn, rows, year, upto), ens_entries(conn), calcs(conn, year)
    live = {c["quarter"]: c for c in hist if c["state"] == "current"}
    issues = []
    if not t:
        issues.append(f"Тариф {year} года не заведён: взносы к вычету не посчитаны, ставка УСН взята 6%")
    for q in qs:
        done = offset_sum(entries, "usn", year, q["quarter"])
        q["offset"], q["offset_rest"] = done, round(q["due"] - done, 2)
        c = live.get(q["quarter"])
        if c:
            q["accountant"] = {k: c[k] for k in ("id", "calc_date", "preliminary", "source", *CALC_FIELDS)}
            q["check"] = compare(c, q, rows)
            if not q["check"]["matches"]:
                issues.append(f"Q{q['quarter']}: расчёт расходится с бухгалтером от {c['calc_date']}")
    income = taxable_sum(rows)
    fixed, extra = rub(t["fixed"]) if t else 0, extra_of(t, income)
    contributions = []
    for kind, due, dl in (("fixed", fixed, date(year, 12, 28)), ("extra", extra, date(year + 1, 7, 1))):
        done = offset_sum(entries, kind, year)
        contributions.append({"kind": kind, "accrued": due, "offset": done, "rest": round(due - done, 2), "deadline": workday(dl)})
    ok = [e for e in entries if not e["voided_at"]]
    saldo = next((e for e in ok if e["kind"] == "saldo"), None)
    bank = bank_enp(fconn, year)
    other = [e for e in ok if e["kind"] == "enp" and e["entry_date"][:4] == str(year)]
    after = None
    if saldo:
        every = [(p["date"], p["amount"]) for p in bank_enp(fconn)] + [(e["entry_date"], e["amount"]) for e in ok if e["kind"] == "enp"]
        after = round(sum(a for d, a in every if d > saldo["entry_date"]), 2)
    return {
        "year": year, "tariff": t, "current_quarter": upto, "quarters": qs, "income_year": income,
        "income_excluded": round(sum(r["amount"] for r in rows if not r["taxable"]), 2),
        "contributions": contributions,
        "extra_carry": {"to_next_year": carry(conn, year), "from_previous_year": carry(conn, year - 1)},
        "ens": {"saldo": saldo, "enp_after_saldo": after,
                "enp_bank": round(sum(p["amount"] for p in bank), 2), "enp_bank_count": len(bank),
                "enp_other": round(sum(e["amount"] for e in other), 2),
                "offsets": round(sum(e["amount"] for e in ok if e["kind"] == "offset" and e["entry_date"][:4] == str(year)), 2)},
        "bank_last_date": fconn.execute("SELECT MAX(date) d FROM transactions").fetchone()["d"],
        "issues": issues,
        "method": ("УСН «доходы» нарастающим итогом: налог − вычет (фиксированные взносы года + 1% с дохода сверх порога, "
                   "по начислению, без условия об оплате, до 100% налога, ИП без работников) − авансы прошлых кварталов. "
                   "База — поступления р/с без переводов собственных средств и строк с ручной отметкой. "
                   "check.diff = наш расчёт минус расчёт бухгалтера. ЕНП — деньги, ушедшие в казну; offset — на что они "
                   "зачтены; сальдо ЕНС — только как внесено на дату, само не пересчитывается."),
    }

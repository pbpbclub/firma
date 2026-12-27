"""Налоги ИП: сводка, налоговая книга и её ведение (поручение Баффета 27.12.2026).

Расчёт — `tax_book.py`. Записи здесь только справочные: расчёты бухгалтера, движения ЕНС, тарифы, отметки базы.
Платежей ручки не проводят, заказы, расходы и чужие базы не трогают. Строки не правятся и не удаляются:
ошибка аннулируется с причиной, новое значение вносится новой строкой."""
import uuid
from datetime import date, datetime, timedelta
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

import tax_book as tb
from audit import audit, current_actor
from auth import get_current_user
from db import get_finance, get_production

router = APIRouter()

# ── Признак платежа в налоговую («контрагент-налоговая», решение Юры 24.07.2026) ──
# Матчим по контрагенту (ФНС/Казначейство России) и назначению (ЕНП/Единый налоговый).
# НЕ матчить по подстроке «налог»: она ловит переводы самому Юре («…налог» в назначении).
# SQL- и Python-версии держать согласованными; используется здесь (факт оплат),
# в expenses.py (авто-исключение из Разноски) и в finance.py (бейдж «налог» в ДДС).
TAX_TX_SQL = ("(counterparty LIKE '%ФНС%' OR counterparty LIKE '%Казначейство России%'"
              " OR purpose LIKE '%ЕНП%' OR purpose LIKE '%Единый налоговый%')")


def is_tax_tx(counterparty, purpose) -> bool:
    c = counterparty or ""
    p = purpose or ""
    return ("ФНС" in c or "Казначейство России" in c
            or "ЕНП" in p or "Единый налоговый" in p)


def current_quarter():
    m = datetime.now().month
    return (m - 1) // 3 + 1


def _refuse(code: int, error: str, message: str, **extra):
    raise HTTPException(code, {"error": error, "message": message, **extra})


@router.get("/summary")
def tax_summary():
    """Текущий квартал одной строкой — главная и шапка «Налогов». Ключи прежние, цифры из книги."""
    fin, conn = get_finance(), get_production()
    try:
        today = datetime.now().date()
        b = tb.book(fin, conn, today.year, today)
        q = b["quarters"][-1]
        payments = tb.bank_enp(fin)
        return {
            "year": b["year"], "quarter": q["quarter"],
            "income_year": b["income_year"], "income_quarter": q["income_quarter"],
            "income_excluded": b["income_excluded"],
            "tax_rate": (b["tariff"]["usn_rate"] if b["tariff"] else 6.0) / 100,
            "tax_year": q["tax_ytd"], "tax_quarter": tb.rub(q["income_quarter"] * (b["tariff"]["usn_rate"] if b["tariff"] else 6) / 100),
            "insurance_fixed": b["contributions"][0]["accrued"], "insurance_extra": b["contributions"][1]["accrued"],
            "insurance_paid": round(sum(c["offset"] for c in b["contributions"]), 2),
            "insurance_deduction": q["deduction"], "prior_advances": q["prior_advances"],
            "tax_to_pay": max(0, q["due"]), "deadline": q["deadline"],
            "accountant": q.get("accountant"), "check": q.get("check"),
            "contributions": b["contributions"], "ens": b["ens"], "issues": b["issues"],
            "tax_paid_year": b["ens"]["enp_bank"],
            "tax_paid_total": round(sum(p["amount"] for p in payments), 2), "tax_payments": payments,
        }
    finally:
        fin.close(); conn.close()


Year = Query(..., ge=2020, le=2100)


@router.get("/book")
def tax_book(year: int = Year):
    fin, conn = get_finance(), get_production()
    try:
        return tb.book(fin, conn, year, datetime.now().date())
    finally:
        fin.close(); conn.close()


@router.get("/income")
def tax_income(year: int = Year, quarter: Optional[int] = Query(None, ge=1, le=4)):
    """Расшифровка базы: каждое поступление р/с, в базе оно или нет и почему."""
    fin, conn = get_finance(), get_production()
    try:
        rows = [r for r in tb.income_rows(fin, conn, year) if quarter in (None, r["quarter"])]
        return {"year": year, "quarter": quarter, "count": len(rows), "taxable": tb.taxable_sum(rows),
                "excluded": round(sum(r["amount"] for r in rows if not r["taxable"]), 2), "items": rows}
    finally:
        fin.close(); conn.close()


@router.get("/history")
def tax_history(year: int = Year):
    """Все расчёты бухгалтера за год (действующие, прежние, аннулированные), движения ЕНС и тарифы."""
    fin, conn = get_finance(), get_production()
    try:
        ens = [e for e in tb.ens_entries(conn) if str(year) in (e["entry_date"][:4], str(e["target_year"]))]
        return {"year": year, "calculations": tb.calcs(conn, year), "ens_entries": ens, "enp_bank": tb.bank_enp(fin, year),
                "tariffs": [dict(r) for r in conn.execute("SELECT * FROM tax_tariffs ORDER BY year")],
                "income_marks": [dict(r) for r in conn.execute("SELECT * FROM tax_income_marks ORDER BY created_at")]}
    finally:
        fin.close(); conn.close()


class CalcIn(BaseModel):
    year: int = Field(ge=2020, le=2100)
    quarter: int = Field(ge=1, le=4)
    calc_date: date
    income_ytd: float = Field(ge=0)
    due: float
    income_quarter: Optional[float] = Field(None, ge=0)
    tax_ytd: Optional[float] = Field(None, ge=0)
    fixed_deduction: Optional[float] = Field(None, ge=0)
    extra_deduction: Optional[float] = Field(None, ge=0)
    deduction: Optional[float] = Field(None, ge=0)
    prior_advances: Optional[float] = None
    preliminary: bool = False
    source: str = Field(min_length=3, max_length=500)
    note: Optional[str] = Field(None, max_length=1000)
    dry_run: bool = False


def _insert(conn, table: str, row: dict):
    conn.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))


def _same(a, b) -> bool:
    return a == b if a is None or b is None or isinstance(a, str) else abs(a - b) < 0.01


@router.post("/calcs")
def add_calc(body: CalcIn, user=Depends(get_current_user)):
    """Внести расчёт бухгалтера на дату. Поздний по дате становится действующим, прежний остаётся историей.
    Та же дата и те же цифры — `already_recorded`; та же дата с другими — 409, сначала аннулировать."""
    if body.calc_date > date.today():
        _refuse(400, "future_date", "Дата расчёта в будущем")
    fin, conn = get_finance(), get_production()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = {**body.model_dump(exclude={"dry_run"}), "calc_date": body.calc_date.isoformat(), "preliminary": int(body.preliminary)}
        old = conn.execute("SELECT * FROM tax_calcs WHERE year = ? AND quarter = ? AND calc_date = ? AND voided_at IS NULL",
                           (body.year, body.quarter, row["calc_date"])).fetchone()
        if old:
            differs = [f for f in (*tb.CALC_FIELDS, "preliminary") if not _same(old[f], row[f])]
            if differs:
                _refuse(409, "calc_exists", f"На {row['calc_date']} за Q{body.quarter} {body.year} уже внесён расчёт {old['id']} с другими "
                        f"значениями: {', '.join(differs)}. Исправление — аннулировать его и внести новый", current=dict(old))
            return {"status": "already_recorded", "record": dict(old)}
        warnings = []
        parts = (body.fixed_deduction, body.extra_deduction, body.deduction)
        if None not in parts and abs(parts[0] + parts[1] - parts[2]) > 1:
            warnings.append(f"Вычет {parts[2]:g} не равен сумме фиксированных и 1% ({parts[0] + parts[1]:g})")
        if None not in (body.tax_ytd, body.deduction, body.prior_advances):
            left = body.tax_ytd - body.deduction - body.prior_advances
            if abs(left - body.due) > 1:
                warnings.append(f"Налог − вычет − прежние авансы = {left:g}, а к доплате указано {body.due:g}")
        rows = tb.income_rows(fin, conn, body.year)
        ours = tb.quarters(conn, rows, body.year, body.quarter)[-1]
        row = {"id": str(uuid.uuid4()), **row, "created_by": current_actor.get(), "created_at": datetime.now().isoformat(" ", "seconds")}
        result = {"status": "preview" if body.dry_run else "recorded", "record": row, "our_calculation": ours,
                  "check": tb.compare(row, ours, rows), "warnings": warnings}
        if body.dry_run:
            conn.rollback()
            return result
        _insert(conn, "tax_calcs", row)
        audit(conn, "tax_calc", row["id"], "create", f"Расчёт бухгалтера Q{body.quarter} {body.year} от {row['calc_date']}: к доплате {body.due:g} ₽")
        conn.commit()
        return result
    finally:
        fin.close(); conn.close()


class EnsIn(BaseModel):
    kind: Literal["saldo", "enp", "offset"]
    entry_date: date
    amount: float
    target: Optional[Literal["usn", "fixed", "extra", "penalty", "other"]] = None
    target_year: Optional[int] = Field(None, ge=2020, le=2100)
    target_quarter: Optional[int] = Field(None, ge=1, le=4)
    doc: Optional[str] = Field(None, max_length=200)
    source: str = Field(min_length=3, max_length=500)
    dry_run: bool = False


@router.post("/ens")
def add_ens(body: EnsIn, user=Depends(get_current_user)):
    """Движение ЕНС: сальдо на дату | ЕНП не с р/с | зачёт на конкретный платёж. Платежи с р/с видны из выписки сами."""
    t, y, q = body.target, body.target_year, body.target_quarter
    if body.entry_date > date.today():
        _refuse(400, "future_date", "Дата записи в будущем")
    if body.kind != "saldo" and body.amount <= 0:
        _refuse(400, "bad_amount", "Сумма ЕНП и зачёта — больше нуля (минус бывает только у сальдо)")
    if body.kind != "offset" and (t or y or q):
        _refuse(400, "target_not_allowed", "На что зачтено — указывается только у зачёта (offset)")
    if body.kind == "offset" and (not t or (t in ("usn", "fixed", "extra") and not y) or (t == "usn") != bool(q)):
        _refuse(400, "target_required", "Зачёт: usn — год и квартал; fixed и extra — год без квартала; penalty и other — без квартала")
    fin, conn = get_finance(), get_production()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = {**body.model_dump(exclude={"dry_run"}), "entry_date": body.entry_date.isoformat(), "doc": (body.doc or "").strip() or None}
        live = [e for e in tb.ens_entries(conn) if not e["voided_at"] and e["kind"] == body.kind]
        same_day = [e for e in live if e["entry_date"] == row["entry_date"]]
        for e in same_day:
            if body.kind == "saldo" and not _same(e["amount"], body.amount):
                _refuse(409, "saldo_exists", f"Сальдо на {row['entry_date']} уже внесено: {e['amount']:g} ₽ ({e['id']}). "
                                             "Исправление — аннулировать его и внести новое", current=e)
            if _same(e["amount"], body.amount) and (e["target"], e["target_year"], e["target_quarter"]) == (t, y, q) \
                    and (body.kind == "saldo" or e["doc"] == row["doc"]):
                return {"status": "already_recorded", "record": e}
        warnings = []
        if body.kind == "enp":
            lo, hi = ((body.entry_date + timedelta(days=d)).isoformat() for d in (-3, 3))
            twin = next((p for p in tb.bank_enp(fin) if lo <= p["date"] <= hi and _same(p["amount"], body.amount)), None)
            if twin:
                _refuse(409, "enp_in_bank", f"Этот ЕНП уже есть в выписке р/с: {twin['date']}, {twin['amount']:g} ₽ (операция {twin['id']})")
        if t in ("usn", "fixed", "extra"):
            upto = q or 4
            rows = tb.income_rows(fin, conn, y)
            tariff = tb.tariff(conn, y)
            if t != "usn" and not tariff:
                _refuse(409, "tariff_missing", f"Тариф {y} года не заведён — внеси его до зачёта взносов")
            due = (tb.quarters(conn, rows, y, upto)[-1]["due"] if t == "usn" else
                   tb.rub(tariff["fixed"]) if t == "fixed" else tb.extra_of(tariff, tb.taxable_sum(rows)))
            total = round(tb.offset_sum(live, t, y, q) + body.amount, 2)
            if total > due + 1:
                text = f"Зачтено было бы {total:g} ₽ при начисленных {due:g} ₽"
                if t != "usn":      # взносы за год — твёрдая сумма, больше неё зачесть нельзя
                    _refuse(409, "offset_over_due", text)
                warnings.append(text)
        row = {"id": str(uuid.uuid4()), **row, "created_by": current_actor.get(), "created_at": datetime.now().isoformat(" ", "seconds")}
        if body.dry_run:
            conn.rollback()
            return {"status": "preview", "record": row, "warnings": warnings}
        _insert(conn, "tax_ens", row)
        name = {"saldo": "Сальдо ЕНС", "enp": "ЕНП не с р/с", "offset": f"Зачёт ЕНС ({t})"}[body.kind]
        audit(conn, "tax_ens", row["id"], "create", f"{name} на {row['entry_date']}: {body.amount:g} ₽")
        conn.commit()
        return {"status": "recorded", "record": row, "warnings": warnings}
    finally:
        fin.close(); conn.close()


class VoidIn(BaseModel):
    reason: str = Field(min_length=3, max_length=500)


@router.post("/{kind}/{rid}/void")
def void_record(kind: Literal["calcs", "ens"], rid: str, body: VoidIn, user=Depends(get_current_user)):
    """Аннулировать ошибочную запись: из расчётов уходит, в истории остаётся."""
    table, entity = {"calcs": ("tax_calcs", "tax_calc"), "ens": ("tax_ens", "tax_ens")}[kind]
    conn = get_production()
    try:
        conn.execute("BEGIN IMMEDIATE")
        old = conn.execute(f"SELECT * FROM {table} WHERE id = ?", (rid,)).fetchone()
        if not old:
            raise HTTPException(404, "Запись не найдена")
        if old["voided_at"]:
            return {"status": "already_void", "record": dict(old)}
        conn.execute(f"UPDATE {table} SET voided_at = datetime('now'), void_reason = ? WHERE id = ?", (body.reason, rid))
        audit(conn, entity, rid, "delete", f"Аннулировано: {body.reason}", before_row=old)
        conn.commit()
        return {"status": "void", "record": dict(conn.execute(f"SELECT * FROM {table} WHERE id = ?", (rid,)).fetchone())}
    finally:
        conn.close()


class TariffIn(BaseModel):
    fixed: float = Field(gt=0)
    extra_cap: Optional[float] = Field(None, gt=0)
    usn_rate: float = Field(6, gt=0, le=20)
    extra_rate: float = Field(1, ge=0, le=10)
    extra_threshold: float = Field(300000, ge=0)
    source: str = Field(min_length=3, max_length=500)
    expected_fixed: Optional[float] = None      # None — тарифа года ещё нет


@router.put("/tariffs/{year}")
def put_tariff(year: int, body: TariffIn, user=Depends(get_current_user)):
    if not 2020 <= year <= 2100:
        _refuse(400, "bad_year", "Год вне диапазона")
    conn = get_production()
    try:
        conn.execute("BEGIN IMMEDIATE")
        old = tb.tariff(conn, year)
        if not _same(old and old["fixed"], body.expected_fixed):
            _refuse(409, "tariff_changed", f"Сейчас фиксированные взносы {year}: {old['fixed'] if old else 'не заведены'}", current=old)
        # Непереданное поле заведённого тарифа остаётся прежним (дефолты — только новому году); extra_cap=null — снять предел.
        new = {"year": year, **body.model_dump(exclude={"expected_fixed"}), **{
            k: v for k, v in (old or {}).items() if k in TariffIn.model_fields and k not in body.model_fields_set}}
        conn.execute("DELETE FROM tax_tariffs WHERE year = ?", (year,))
        _insert(conn, "tax_tariffs", new)
        audit(conn, "tax_tariff", year, "update" if old else "create", f"Тариф {year}: взносы {body.fixed:g} ₽", before_row=old)
        conn.commit()
        return {"status": "saved", "record": new}
    finally:
        conn.close()


class CarryIn(BaseModel):
    amount: float = Field(ge=0)
    expected_amount: float = 0
    note: str = Field(min_length=3, max_length=500)


@router.put("/extra-carry/{year}")
def put_carry(year: int, body: CarryIn, user=Depends(get_current_user)):
    """Какую часть 1% за `year` вычесть в следующем году вместо этого. 0 — вернуть в свой год."""
    fin, conn = get_finance(), get_production()
    try:
        conn.execute("BEGIN IMMEDIATE")
        old = tb.carry(conn, year)
        if not _same(old, body.expected_amount):
            _refuse(409, "carry_changed", f"Сейчас перенесено {old:g} ₽")
        t = tb.tariff(conn, year)
        if not t:
            _refuse(409, "tariff_missing", f"Тариф {year} года не заведён")
        accrued = tb.extra_of(t, tb.taxable_sum(tb.income_rows(fin, conn, year)))
        if body.amount > accrued:
            _refuse(409, "carry_over_accrued", f"1% за {year} начислен на {accrued:g} ₽ — перенести больше нельзя")
        conn.execute("INSERT OR REPLACE INTO tax_extra_carry (year, amount, note) VALUES (?,?,?)", (year, body.amount, body.note))
        audit(conn, "tax_carry", year, "update", f"1% за {year}: в вычет {year + 1} перенесено {body.amount:g} ₽ (было {old:g})")
        conn.commit()
        return {"status": "saved", "record": {"year": year, "amount": body.amount, "accrued": accrued}}
    finally:
        fin.close(); conn.close()


class IncomeMarkIn(BaseModel):
    taxable: Optional[bool] = None      # None — снять отметку, решает автоматика
    reason: str = Field(min_length=3, max_length=500)
    expected_date: date
    expected_amount: float


@router.put("/income/{tx_id}")
def mark_income(tx_id: str, body: IncomeMarkIn, user=Depends(get_current_user)):
    fin, conn = get_finance(), get_production()
    try:
        tx = fin.execute("SELECT * FROM transactions WHERE CAST(id AS TEXT) = ? AND direction = 'in'", (tx_id,)).fetchone()
        if not tx:
            raise HTTPException(404, "Поступление не найдено")
        if tx["date"] != body.expected_date.isoformat() or not _same(tx["amount"], body.expected_amount):
            _refuse(409, "tx_changed", f"Операция {tx_id} — это {tx['date']}, {tx['amount']:g} ₽")
        conn.execute("BEGIN IMMEDIATE")
        old = conn.execute("SELECT * FROM tax_income_marks WHERE tx_id = ?", (tx_id,)).fetchone()
        conn.execute("DELETE FROM tax_income_marks WHERE tx_id = ?", (tx_id,))
        if body.taxable is not None:
            _insert(conn, "tax_income_marks", {"tx_id": tx_id, "taxable": int(body.taxable), "reason": body.reason,
                                               "created_by": current_actor.get()})
        word = {True: "в базе УСН", False: "не в базе УСН", None: "отметка снята"}[body.taxable]
        audit(conn, "tax_income", tx_id, "update", f"Поступление {tx['date']} на {tx['amount']:g} ₽: {word} — {body.reason}", before_row=old)
        conn.commit()
        return {"status": "saved", "record": next(r for r in tb.income_rows(fin, conn, int(tx["date"][:4])) if str(r["id"]) == tx_id)}
    finally:
        fin.close(); conn.close()

"""Живые прайсы поставщиков (materials.db) для смет.

materials.db (read-only):
  catalog(code, title, unit, mine, ...)   — единая номенклатура Юры
  links(supplier, supplier_name, code)     — карточка ↔ строка прайса поставщика
  prices(supplier, name, unit, price, price_date, ...) — прайсы ВРЭП/Металлинвест

Смета замораживает цену на момент составления (unit_price + price_date), а этот
роутер даёт актуальную цену и «у кого дешевле», плюс проверку протухшей сметы.
"""
from fastapi import APIRouter, HTTPException, Query
from typing import Optional

from db import get_materials
import textsearch

router = APIRouter()

SUPPLIER_LABEL = {"vrep": "ВРЭП", "metplus": "Металлинвест"}


SUPPLIER_ALIASES = {"vrep": "vrep", "врэп": "vrep", "metplus": "metplus", "металлинвест": "metplus"}


def supplier_code(value: Optional[str]) -> Optional[str]:
    """vrep|metplus|ВРЭП|Металлинвест → код prices.supplier; пусто → None (без фильтра);
    незнакомый — 400: пустая выдача читалась бы как «у поставщика этого нет»."""
    v = (value or "").strip().lower()
    if not v:
        return None
    if v not in SUPPLIER_ALIASES:
        allowed = ", ".join(f"{c} ({label})" for c, label in SUPPLIER_LABEL.items())
        raise HTTPException(status_code=400, detail=f"Неизвестный поставщик «{value}». Допустимо: {allowed}")
    return SUPPLIER_ALIASES[v]


def load_dates(mconn) -> dict:
    """Даты загрузок прайса каждого поставщика по возрастанию: {supplier: [price_date, …]}.
    Скан индекса — в цикле по карточкам считать один раз и передавать параметром."""
    out: dict = {}
    for supplier, d in mconn.execute(
            "SELECT DISTINCT supplier, price_date FROM prices ORDER BY supplier, price_date"):
        out.setdefault(supplier, []).append(d)
    return out


def _ru_date(iso: Optional[str]) -> str:
    y, _, rest = (iso or "")[:10].partition("-")
    m, _, d = rest.partition("-")
    return f"{d}.{m}.{y}" if d else (iso or "неизвестной даты")


def _stale_marks(price_date: Optional[str], dates: list) -> dict:
    """Действует ли цена: price_stale, missing_since (первый прайс поставщика, где позиции
    уже нет) и готовая пометка price_note. Решение Юры 23.12.2026."""
    if price_date and dates and price_date == dates[-1]:
        return {"price_stale": False, "missing_since": None, "price_note": None}
    since = next((d for d in dates if price_date and d > price_date), None)
    note = f"нет в прайсе с {_ru_date(since)}" if since else f"последняя цена от {_ru_date(price_date)}"
    return {"price_stale": True, "missing_since": since, "price_note": note}


def price_marks(offer: Optional[dict]) -> dict:
    """Пометки предложения — для ответов, куда цена едет без остальных полей."""
    return {k: (offer or {}).get(k) for k in ("price_stale", "missing_since", "price_note")}


def _supplier_prices(mconn, code: str, loads: Optional[dict] = None):
    """Предложения по карточке: одна последняя цена на связку поставщик + позиция.

    Сначала действующие (позиция есть в последнем прайсе поставщика), дешёвая→дорогая;
    за ними пропавшие из прайса — с пометкой, свежая→старая. Поэтому [0] — действующая
    цена, а старая становится основной, только когда действующих нет ни у кого.

    🔒 Решение Юры 23.12.2026: пропавшую позицию НЕ прячем и НЕ выдаём за действующую
    (price_stale / missing_since / price_note). Всю историю не отдаём: до 21.12.2026
    «лучшей» становилась майская цена Металлинвеста (PROF-40x40x1.5)."""
    if loads is None:
        loads = load_dates(mconn)
    rows = mconn.execute(
        """SELECT p.supplier, p.price, p.unit, p.price_date
           FROM links l JOIN prices p ON p.supplier = l.supplier AND p.name = l.supplier_name
           WHERE l.code = ? AND p.price IS NOT NULL
             AND p.price_date = (SELECT MAX(x.price_date) FROM prices x
                                 WHERE x.supplier = p.supplier AND x.name = p.name
                                   AND x.price IS NOT NULL)
           ORDER BY p.price ASC""",
        (code,),
    ).fetchall()
    offers = [
        {
            "supplier": r["supplier"],
            "supplier_label": SUPPLIER_LABEL.get(r["supplier"], r["supplier"]),
            "price": r["price"],
            "unit": r["unit"],
            "price_date": r["price_date"],
            **_stale_marks(r["price_date"], loads.get(r["supplier"]) or []),
        }
        for r in rows
    ]
    # sorted устойчив: при равной дате у пропавших остаётся порядок по цене
    gone = sorted((o for o in offers if o["price_stale"]), key=lambda o: o["price_date"], reverse=True)
    return [o for o in offers if not o["price_stale"]] + gone


def cheapest_price(mconn, code: str, loads: Optional[dict] = None):
    """Самая дешёвая действующая цена; действующих нет — последняя известная
    с price_stale=True; цен не было никогда — None."""
    prices = _supplier_prices(mconn, code, loads)
    return prices[0] if prices else None


@router.get("/search")
def search_materials(q: Optional[str] = None, limit: int = Query(40, le=200),
                     supplier: Optional[str] = None):
    """Поиск по номенклатуре с подстановкой самой дешёвой действующей цены (для автоподбора в смете).
    Действующих нет — последняя известная с price_stale/missing_since/price_note.
    supplier (vrep|metplus|ВРЭП|Металлинвест) — только карточки этого поставщика, цена и
    дата — его последнее предложение; незнакомый поставщик — 400."""
    sup = supplier_code(supplier)
    mconn = get_materials()
    try:
        # Cyrillic: SQLite LIKE фолдит только ASCII → фильтруем в Python (каталог небольшой).
        # Нормализация «×/х/x», «1,5/1.5» и слова в любом порядке — textsearch (11.12.2026).
        rows = mconn.execute("SELECT code, title, unit, mine FROM catalog ORDER BY mine DESC, title").fetchall()
        if q:
            rows = [r for r in rows if textsearch.matches(q, r["title"], r["code"])]
        if not sup:
            rows = rows[:limit]
        loads = load_dates(mconn)
        out = []
        for r in rows:
            if sup and len(out) >= limit:
                break
            prices = _supplier_prices(mconn, r["code"], loads)
            if sup:
                prices = [p for p in prices if p["supplier"] == sup]
                if not prices:
                    continue
            best = prices[0] if prices else None
            out.append({
                # поля совместимы с пикером материала (MaterialTitle/onPickMaterial)
                "id": r["code"],
                "name": r["title"],
                "unit": r["unit"] or best["unit"] if best else r["unit"],
                "price": best["price"] if best else 0,
                "supplier": best["supplier"] if best else None,
                "supplier_label": best["supplier_label"] if best else None,
                "price_date": best["price_date"] if best else None,
                **price_marks(best),
                "price_stale": bool(best and best["price_stale"]),
                "alternatives": prices,
                "no_price": best is None,
            })
        return out
    finally:
        mconn.close()


@router.get("/supplier-sync")
def supplier_sync(code: str):
    """Свежесть прайса поставщика (для карточки в Вики): дата последнего синка и
    число позиций. code — значение prices.supplier (vrep|metplus)."""
    mconn = get_materials()
    try:
        r = mconn.execute(
            "SELECT MAX(price_date) AS last_date, COUNT(*) AS count FROM prices WHERE supplier = ?",
            (code,),
        ).fetchone()
        return {"code": code, "last_date": r["last_date"] if r else None, "count": (r["count"] if r else 0) or 0}
    finally:
        mconn.close()


@router.get("/{code}/prices")
def material_prices(code: str):
    """Все цены поставщиков по карточке номенклатуры + карточка."""
    mconn = get_materials()
    try:
        card = mconn.execute("SELECT code, title, unit, mine FROM catalog WHERE code = ?", (code,)).fetchone()
        prices = _supplier_prices(mconn, code)
        best = prices[0] if prices else None
        cheaper_by = None
        live = [p for p in prices if not p["price_stale"]]   # «дешевле на N%» — только между действующими
        if len(live) >= 2 and live[-1]["price"] > 0:
            cheaper_by = round((live[-1]["price"] - live[0]["price"]) / live[-1]["price"] * 100)
        return {
            "code": code,
            "title": card["title"] if card else code,
            "unit": card["unit"] if card else (best["unit"] if best else None),
            "best": best,
            "prices": prices,
            "cheaper_by_pct": cheaper_by,
        }
    finally:
        mconn.close()

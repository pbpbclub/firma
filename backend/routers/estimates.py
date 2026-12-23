from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from typing import Optional, List, Literal
from pydantic import BaseModel
from audit import audit
from db import get_production, get_materials
from money import client_price, cash_from_client, DEFAULT_BANK_PCT
from routers.materials import (SUPPLIER_ALIASES, _supplier_prices, cheapest_price,
                               load_dates, price_marks)
from routers.masters import _norm_name
from routers.rates import (find_work_rate, upsert_work_rate, upsert_price_book,
                           effective_rate, batch_qty)
import uuid, subprocess, glob, os
from datetime import datetime

router = APIRouter()

# ─── helpers ────────────────────────────────────────────────────────────────

def _lookup_cheapest(code: str):
    """Самая дешёвая действующая цена по карточке номенклатуры (materials.db); действующих
    нет — последняя известная с price_stale=True; цен не было — None."""
    if not code:
        return None
    mconn = get_materials()
    try:
        return cheapest_price(mconn, code)
    except Exception:
        return None
    finally:
        mconn.close()

def _recalc_item(conn, item_id: str):
    """Recalculate cost_total from lines. Does NOT touch sale_price.

    Якорь = цена (решение Юры 23.07.2026): если цена клиенту уже задана
    (sale_price > 0), при пересчёте себестоимости она держится, а markup
    подстраивается (= sale/cost) и показывает фактическую маржу. Это же
    размыкает контур percent-ставок costing (цена → %-работа → cost):
    после cost-fill хранимый markup больше не врёт."""
    line_cost = conn.execute(
        "SELECT COALESCE(SUM(line_total), 0) FROM estimate_lines WHERE item_id = ?",
        (item_id,)
    ).fetchone()[0]
    row = conn.execute(
        "SELECT quantity, cost_total, sale_price FROM estimate_items WHERE id = ?", (item_id,)
    ).fetchone()
    quantity = row["quantity"] or 1
    if line_cost > 0:
        cost_total = round(line_cost * quantity, 2)
    else:
        cost_total = row["cost_total"] or 0
    sale_price = row["sale_price"] or 0
    if sale_price > 0 and cost_total > 0:
        conn.execute(
            "UPDATE estimate_items SET cost_total = ?, markup = ? WHERE id = ?",
            (cost_total, round(sale_price / cost_total, 3), item_id)
        )
    else:
        conn.execute(
            "UPDATE estimate_items SET cost_total = ? WHERE id = ?",
            (cost_total, item_id)
        )


def _now():
    return datetime.utcnow().isoformat()


def _touch_set(conn, item_id: str):
    conn.execute(
        """UPDATE estimate_sets SET updated_at = datetime('now')
           WHERE id = (SELECT set_id FROM estimate_items WHERE id = ?)""",
        (item_id,)
    )


def totals_from_items(items, payment_type, bank_pct) -> dict:
    """Формула себестоимости/цены по уже загруженным позициям сета. Чистая (без БД) —
    чтобы очередь ревью считала пачкой, а set_totals не дублировал выражение."""
    total_cost = sum((it["cost_total"] or 0) for it in items)
    set_bank_pct = bank_pct if bank_pct is not None else DEFAULT_BANK_PCT
    if payment_type == "bank":
        # Безнал: 13% удерживаются ИЗ суммы счёта, поэтому делим, а не умножаем,
        # и округляем итог вверх до 100 ₽ (правило Юры, см. money.py).
        total_price = sum(
            client_price(it["sale_price"] or 0, "bank", set_bank_pct) for it in items
        )
    else:
        total_price = sum((it["sale_price"] or 0) for it in items)
    return {"cost": round(total_cost, 2), "price": round(total_price, 2)}


def set_totals(conn, set_id: str) -> dict:
    """Себестоимость и цена для клиента по сету (с банковской надбавкой при безнале).

    Единственная формула этих сумм: её используют и синк заказа при approve,
    и orders._margin для draft-смет, и очередь ревью. Не дублировать выражением."""
    es = conn.execute(
        "SELECT payment_type, bank_pct FROM estimate_sets WHERE id = ?", (set_id,)
    ).fetchone()
    if not es:
        return {"cost": 0.0, "price": 0.0}
    items = conn.execute(
        "SELECT cost_total, sale_price, bank_pct FROM estimate_items WHERE set_id = ?",
        (set_id,)
    ).fetchall()
    return totals_from_items(items, es["payment_type"], es["bank_pct"])


def _sync_order_from_set(conn, set_id: str):
    """Recalculate order price_plan/cost_plan from all items in this set."""
    es = conn.execute("SELECT order_id FROM estimate_sets WHERE id = ?", (set_id,)).fetchone()
    if not es:
        return
    t = set_totals(conn, set_id)
    conn.execute(
        "UPDATE orders SET price_plan = ?, cost_plan = ?, updated_at = datetime('now') WHERE id = ?",
        (t["price"], t["cost"], es["order_id"])
    )


def _resync_order_plan(conn, order_id: str) -> dict:
    """План заказа = его активная смета (порядок как в orders._active_set).

    Смет не осталось (например, единственную перенесли в другой заказ) — план
    обнуляется: он был выведен из этой сметы, и оставленный «хвост» врал бы
    в план-факте и дашборде. Прежние значения возвращаются наружу — чтобы их
    было видно в ответе move и в журнале."""
    before = conn.execute(
        "SELECT price_plan, cost_plan FROM orders WHERE id = ?", (order_id,)
    ).fetchone()
    row = conn.execute(
        """SELECT id FROM estimate_sets WHERE order_id = ?
           ORDER BY CASE status WHEN 'approved' THEN 0 WHEN 'superseded' THEN 2 ELSE 1 END,
                    COALESCE(is_primary,0) DESC, created_at DESC
           LIMIT 1""", (order_id,)
    ).fetchone()
    if row:
        _sync_order_from_set(conn, row["id"])
    else:
        conn.execute(
            "UPDATE orders SET price_plan = 0, cost_plan = 0, updated_at = ? WHERE id = ?",
            (_now(), order_id)
        )
    after = conn.execute(
        "SELECT price_plan, cost_plan FROM orders WHERE id = ?", (order_id,)
    ).fetchone()
    return {
        "price_before": (before["price_plan"] or 0) if before else 0,
        "price_after": (after["price_plan"] or 0) if after else 0,
        "cost_before": (before["cost_plan"] or 0) if before else 0,
        "cost_after": (after["cost_plan"] or 0) if after else 0,
        "sets_left": conn.execute(
            "SELECT COUNT(*) FROM estimate_sets WHERE order_id = ?", (order_id,)
        ).fetchone()[0],
    }


def _move_set(conn, set_id: str, target_order_id: str, confirm: bool = False) -> dict:
    """Перенести смету в другой заказ (просьба фин-агента 07.08.2026: просчёт
    кресла Карин завели отдельным ORD-033, хотя это часть проекта Полисад ORD-035 —
    раньше приходилось пересоздавать смету инструментом).

    За сметой едут её обязательства (creditors по позициям/строкам) и планы
    ОБОИХ заказов. Заказ-донор, оставшийся без смет, НЕ трогаем: возвращаем флаг
    donor_empty, удалять или архивировать решает Юра.

    Не коммитит — коммит на вызывающем."""
    row = conn.execute("SELECT * FROM estimate_sets WHERE id = ?", (set_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Set not found")
    src_id = row["order_id"]
    donor = conn.execute(
        "SELECT id, number, title FROM orders WHERE id = ?", (src_id,)
    ).fetchone()
    target = conn.execute(
        "SELECT id, number, title FROM orders WHERE id = ?", (target_order_id,)
    ).fetchone()
    if not target:
        raise HTTPException(status_code=404, detail="Заказ-приёмник не найден")
    if src_id == target_order_id:
        return {"moved": False, "reason": "same_order", "set_id": set_id,
                "order_id": target_order_id}
    # Утверждённая смета станет активной у приёмника и вытеснит его утверждённую —
    # это молча переписало бы план чужого заказа. Спрашиваем.
    if row["status"] == "approved":
        clash = conn.execute(
            "SELECT id, title, number FROM estimate_sets WHERE order_id = ? AND status = 'approved'",
            (target_order_id,)
        ).fetchall()
        if clash and not confirm:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "target_has_approved",
                    "message": (f"У заказа «{target['title'] or target['number']}» уже есть "
                                f"утверждённая смета — перенос сделает её superseded. "
                                f"Повтори с confirm=true."),
                    "sets": [dict(c) for c in clash],
                },
            )
    conn.execute(
        "UPDATE estimate_sets SET order_id = ?, is_primary = 0, updated_at = ? WHERE id = ?",
        (target_order_id, _now(), set_id)
    )
    # Обязательства по позициям/строкам этой сметы — это план закупок ИМЕННО по ней,
    # у донора им делать нечего (иначе его сальдо «Мы должны» держит чужой долг).
    obligations_moved = conn.execute(
        """UPDATE creditors SET order_id = ?
           WHERE (order_id = ? OR order_id IS NULL)
             AND (estimate_item_id IN (SELECT id FROM estimate_items WHERE set_id = ?)
                  OR estimate_line_id IN (SELECT el.id FROM estimate_lines el
                                          JOIN estimate_items ei ON ei.id = el.item_id
                                          WHERE ei.set_id = ?))""",
        (target_order_id, src_id, set_id, set_id)
    ).rowcount
    if row["status"] == "approved":
        # supersede прочих смет приёмника + is_primary + синк его плана + догенерация
        # недостающих обязательств (дедуп по estimate_line_id — перенесённые не задвоятся).
        approve = _approve_set(conn, set_id)
        target_plan = {
            "price_before": approve["price_before"], "price_after": approve["price_after"],
            "cost_before": approve["cost_before"], "cost_after": approve["cost_after"],
            "sets_left": conn.execute(
                "SELECT COUNT(*) FROM estimate_sets WHERE order_id = ?", (target_order_id,)
            ).fetchone()[0],
        }
        obligations_created = approve["obligations"]
    else:
        target_plan = _resync_order_plan(conn, target_order_id)
        obligations_created = None
    donor_plan = _resync_order_plan(conn, src_id)
    donor_label = (donor["title"] or donor["number"] or src_id) if donor else src_id
    target_label = target["title"] or target["number"] or target_order_id
    audit(conn, "estimate", set_id, "move",
          f"Смета «{row['title'] or row['number'] or set_id}» перенесена: "
          f"{donor_label} → {target_label}; обязательств {obligations_moved}, "
          f"план донора {donor_plan['price_before']:g} → {donor_plan['price_after']:g} ₽, "
          f"план приёмника {target_plan['price_before']:g} → {target_plan['price_after']:g} ₽",
          before_row=row)
    return {
        "moved": True,
        "set_id": set_id,
        "status": row["status"],
        # Утверждение уже доведено здесь — вызывающему повторять _approve_set нельзя.
        "approved": row["status"] == "approved",
        "from_order": {"id": src_id, "number": donor["number"] if donor else None,
                       "title": donor["title"] if donor else None, **donor_plan},
        "to_order": {"id": target_order_id, "number": target["number"],
                     "title": target["title"], **target_plan},
        "obligations_moved": obligations_moved,
        "obligations_created": obligations_created,
        # Донор остался без смет — решение об удалении/архиве за Юрой, сами не трогаем.
        "donor_empty": donor_plan["sets_left"] == 0,
    }


def _sync_order_if_approved(conn, item_id: str):
    """Sync parent order totals if the item's set is approved."""
    row = conn.execute(
        """SELECT es.id, es.status FROM estimate_sets es
           JOIN estimate_items ei ON ei.set_id = es.id
           WHERE ei.id = ?""",
        (item_id,)
    ).fetchone()
    if row and row["status"] == "approved":
        _sync_order_from_set(conn, row["id"])


def _check_sellable(conn, set_id: str, force: bool = False):
    """Гейт «в смете нет продажных цен»: approve обнулит цену заказа.

    Сметы финагента бывают без sale_price, и _sync_order_from_set проставит заказу
    price_plan = 0 — молча, без единой ошибки. Проверка обязана стоять на КАЖДОЙ двери
    к approve: раньше она жила только в approve_set, а редактор смет утверждал через
    PUT /sets/{id} {status:"approved"} и проходил мимо неё одним кликом (24.08.2026).

    Звать ДО смены статуса. Новая дверь к утверждению — новый вызов этой функции."""
    if force:
        return
    t = set_totals(conn, set_id)
    if t["price"] <= 0:
        raise HTTPException(
            status_code=409,
            detail="В смете нет продажных цен — после утверждения цена заказа станет 0 ₽. "
                   "Если так и надо, повтори с force=true.",
        )


def _approve_set(conn, set_id: str) -> dict:
    """Довести утверждение сметы до конца: supersede прочих сетов, синк плана заказа,
    обязательства. Ожидает, что status='approved' уже проставлен и что вызывающий
    прошёл _check_sellable. Единственная точка
    «сделать смету актуальной» — её зовут и PUT /sets/{id} (редактор), и
    POST /sets/{id}/approve (массовое ревью, финагент). Идемпотентна.

    Возвращает diff для ревью: цены заказа до/после, сколько обязательств создано."""
    es = conn.execute("SELECT * FROM estimate_sets WHERE id = ?", (set_id,)).fetchone()
    before = conn.execute(
        "SELECT price_plan, cost_plan FROM orders WHERE id = ?", (es["order_id"],)
    ).fetchone()
    # superseded_by — след «погашено ЭТИМ утверждением»: без него рассогласование
    # не отличит эти сметы от погашенных прошлыми утверждениями (см. unapprove_set).
    superseded = conn.execute(
        "UPDATE estimate_sets SET status = 'superseded', superseded_by = ?, updated_at = ? "
        "WHERE order_id = ? AND id != ? AND status != 'superseded'",
        (set_id, _now(), es["order_id"], set_id)
    ).rowcount
    # Утверждённая становится и основной: выбор заказчика зафиксирован в данных,
    # а не выведен из даты (см. _active_set).
    conn.execute("UPDATE estimate_sets SET is_primary = 0 WHERE order_id = ?", (es["order_id"],))
    conn.execute("UPDATE estimate_sets SET is_primary = 1 WHERE id = ?", (set_id,))
    _sync_order_from_set(conn, set_id)
    # Обязательства предыдущей версии — перенести на совпавшие строки этой
    # (ТЗ 03.09.2026, п.8): иначе заказ получал второй комплект, а оплаченная
    # часть начислялась в лицевом счёте дважды. Несовпавшие — закрыть.
    repointed = repoint_obligations(conn, es)
    # Обязательства по строкам — чтобы разноска сразу могла привязывать оплату
    # к плановым позициям. Идемпотентно (дедуп по estimate_line_id).
    obligations = _gen_obligations(conn, es)
    # Обучение себестоимости: approve = «Юра подтвердил цифры» — лучший момент
    # зафиксировать знания. Материал без кода с ценой → price_book (цены вне
    # прайсов: фанера/ткань/крепёж) — материалы стабильны, их запоминать полезно.
    #
    # Ставки РАБОТ здесь больше не учим: мастера называют цену каждый раз новую
    # (сварка в сметах Юры: 1 700…30 000 ₽), и заучивание превращало разовую цену
    # в постоянную ставку — так в справочнике появились «Сварка 30 000 ₽/шт» и
    # «Покраска 40 000 ₽/шт», которые подставились бы в новую смету. Вместо ставки
    # costing показывает историю цен по этой работе и спрашивает сумму.
    learned = {"prices": 0, "rates": 0}
    for ln in conn.execute(
        """SELECT el.* FROM estimate_lines el JOIN estimate_items ei ON ei.id = el.item_id
           WHERE ei.set_id = ?""", (set_id,)
    ).fetchall():
        if (ln["type"] == "material" and not ln["material_code"]
                and (ln["unit_price"] or 0) > 0 and (ln["title"] or "").strip()):
            if upsert_price_book(conn, ln["title"].strip(), ln["unit_price"], ln["unit"],
                                 "exact", "learned", note="из утверждённой сметы",
                                 overwrite=False) == "created":
                learned["prices"] += 1
    after = conn.execute(
        "SELECT price_plan, cost_plan FROM orders WHERE id = ?", (es["order_id"],)
    ).fetchone()
    audit(conn, "estimate", set_id, "approve",
          f"Утверждена смета «{es['title'] or es['number'] or set_id}»: "
          f"план заказа {(before['price_plan'] or 0) if before else 0:g} → {(after['price_plan'] or 0) if after else 0:g} ₽")
    return {
        "set_id": set_id,
        "order_id": es["order_id"],
        "price_before": (before["price_plan"] or 0) if before else 0,
        "price_after": (after["price_plan"] or 0) if after else 0,
        "cost_before": (before["cost_plan"] or 0) if before else 0,
        "cost_after": (after["cost_plan"] or 0) if after else 0,
        "obligations": obligations,
        # Исполнители строк, которых нет в картотеке: обязательства созданы по имени,
        # в лицевой счёт не попадут, пока мастера не заведут и строку не привяжут.
        "unmatched_contractors": obligations.get("unmatched_contractors", []),
        "repointed": repointed,
        "superseded": superseded,
        "learned": learned,
    }


def _assert_set_editable(conn, set_id: str):
    """Утверждённая смета заморожена: клиент её согласовал, правки — только новой версией."""
    row = conn.execute("SELECT status FROM estimate_sets WHERE id = ?", (set_id,)).fetchone()
    if row and row["status"] == "approved":
        raise HTTPException(
            status_code=409,
            detail="Смета утверждена и заморожена. Создай новую версию (POST /sets/{id}/new-version).",
        )


def _assert_item_editable(conn, item_id: str):
    row = conn.execute("SELECT set_id FROM estimate_items WHERE id = ?", (item_id,)).fetchone()
    if row:
        _assert_set_editable(conn, row["set_id"])


# ─── Models ─────────────────────────────────────────────────────────────────

# Тип расчёта — закрытый список. Раньше поле было свободной строкой, и опечатка
# молча означала «не безнал»: сумма считалась бы как за наличку.
#   cash    — цены за наличный расчёт
#   bank    — 13% удерживаются ИЗ суммы счёта (счёт = цена ÷ 0,87, см. money.py)
#   transit — деньги клиента проходят через р/с, себестоимость = выплата контрагенту,
#             сумма счёта НЕ пересчитывается
PAYMENT_TYPES = ("cash", "bank", "transit")


class SetCreate(BaseModel):
    order_id: str
    title: Optional[str] = None
    payment_type: Literal["cash", "bank", "transit"] = "cash"
    bank_pct: float = 13.0
    notes: Optional[str] = None


class SetUpdate(BaseModel):
    # order_id здесь = перенос сметы в другой заказ (тот же код, что и POST /sets/{id}/move,
    # но без confirm: конфликт утверждённых смет вернёт 409 и потребует move).
    order_id: Optional[str] = None
    title: Optional[str] = None
    payment_type: Optional[Literal["cash", "bank", "transit"]] = None
    bank_pct: Optional[float] = None
    status: Optional[str] = None
    notes: Optional[str] = None
    # Не колонка: подтверждение «да, утверждаю смету без продажных цен» (_check_sellable).
    # Обязателен pop из fields перед UPDATE — иначе уедет в SET-выражение.
    force: bool = False


def _apply_unit_fields(fields: dict, *, quantity: int, payment_type: str, bank_pct) -> None:
    """Перевести ввод «за штуку» в хранимые тоталы (запрос Юры/Елены 03.08.2026:
    «приходится рассчитывать от общей себестоимости за штуку»).

    cost_unit   → cost_total = unit × qty
    sale_unit   → sale_price = unit × qty            (цена «за нал» за штуку)
    client_unit → sale_price = cash_from_client(unit × qty)   (к оплате за штуку)

    Одновременно unit и его total — 400: тихий выбор одного из двух чисел
    молча исказил бы смету. Поля-униты вычищаются: это не колонки.

    Конфликт проверяется по НАЛИЧИЮ ключа (fields приходит из exclude_unset),
    а не по `is not None`: присланный явно null — это «очисти поле», и вместе
    с ценой за штуку он такое же противоречие, как и число."""
    qty = quantity or 1
    if "cost_unit" in fields and "cost_total" in fields:
        raise HTTPException(status_code=400, detail="Либо cost_unit, либо cost_total — не оба сразу")
    if ("sale_unit" in fields or "client_unit" in fields) and "sale_price" in fields:
        raise HTTPException(status_code=400, detail="Либо цена за штуку, либо sale_price — не оба сразу")
    if "sale_unit" in fields and "client_unit" in fields:
        raise HTTPException(status_code=400, detail="Либо sale_unit, либо client_unit — не оба сразу")

    cu = fields.pop("cost_unit", None)
    su = fields.pop("sale_unit", None)
    klu = fields.pop("client_unit", None)
    if cu is not None:
        fields["cost_total"] = round(cu * qty, 2)
    if su is not None:
        fields["sale_price"] = round(su * qty, 2)
    if klu is not None:
        fields["sale_price"] = round(cash_from_client(klu * qty, payment_type, bank_pct), 2)


class ItemCreate(BaseModel):
    title: str = ""
    category: Optional[str] = None
    markup: float = 2.0
    quantity: int = 1
    bank_pct: Optional[float] = None
    sort_order: int = 0
    cost_total: Optional[float] = None
    sale_price: Optional[float] = None
    # Ввод «за штуку» — те же поля и те же правила, что в ItemUpdate
    # (запрос фин-агента 05.08.2026: заводить позицию сразу с ценами, чтобы
    # его CLI не держал собственную копию формулы безнала).
    cost_unit: Optional[float] = None
    sale_unit: Optional[float] = None
    client_unit: Optional[float] = None


class SetFullCreate(SetCreate):
    """Смета одним запросом: шапка + позиции (см. POST /sets/full)."""
    items: List[ItemCreate] = []


class ItemUpdate(BaseModel):
    title: Optional[str] = None
    category: Optional[str] = None
    brand: Optional[str] = None
    markup: Optional[float] = None
    quantity: Optional[int] = None
    sort_order: Optional[int] = None
    cost_total: Optional[float] = None
    sale_price: Optional[float] = None
    bank_pct: Optional[float] = None
    # Ввод «за штуку» (виртуальные, в колонки не пишутся — см. _apply_unit_fields)
    cost_unit: Optional[float] = None
    sale_unit: Optional[float] = None
    client_unit: Optional[float] = None


class LineCreate(BaseModel):
    type: str = "material"
    title: str = ""
    qty: float = 1.0
    unit: str = "шт"
    unit_price: float = 0.0
    sort_order: int = 0
    master_id: Optional[str] = None
    contractor_name: Optional[str] = None
    work_type_id: Optional[str] = None
    material_code: Optional[str] = None
    price_supplier: Optional[str] = None
    price_date: Optional[str] = None
    internal: bool = False        # резерв/наценка: в себестоимость да, в обязательства нет


class LineUpdate(BaseModel):
    type: Optional[str] = None
    title: Optional[str] = None
    qty: Optional[float] = None
    unit: Optional[str] = None
    unit_price: Optional[float] = None
    sort_order: Optional[int] = None
    master_id: Optional[str] = None
    contractor_name: Optional[str] = None
    work_type_id: Optional[str] = None
    material_code: Optional[str] = None
    price_supplier: Optional[str] = None
    price_date: Optional[str] = None
    internal: Optional[bool] = None
    no_learn: Optional[bool] = None   # true → не писать learned-ставку (цена «только в эту смету»)


class FromCatalog(BaseModel):
    set_id: str
    catalog_item_id: str


# ─── estimate_sets ───────────────────────────────────────────────────────────

@router.post("/sets")
def create_set(body: SetCreate):
    conn = get_production()
    try:
        set_id = str(uuid.uuid4())
        now = _now()
        # A10: новая смета — всегда новый контур себестоимости (legacy только у
        # созданных до запуска costing-движка 22.07.2026, их метит миграция).
        conn.execute(
            """INSERT INTO estimate_sets (id, order_id, title, status, payment_type, bank_pct, notes, costing_version, created_at, updated_at)
               VALUES (?, ?, ?, 'draft', ?, ?, ?, 'catalog_v1', ?, ?)""",
            (set_id, body.order_id, body.title, body.payment_type, body.bank_pct, body.notes, now, now)
        )
        audit(conn, "estimate", set_id, "create", f"Создана смета «{body.title or '—'}»")
        conn.commit()
        row = conn.execute("SELECT * FROM estimate_sets WHERE id = ?", (set_id,)).fetchone()
        return dict(row)
    finally:
        conn.close()


@router.post("/sets/full")
def create_set_full(body: SetFullCreate):
    """Смета целиком одним запросом: сет + позиции с ценами (в т.ч. «за штуку»).

    Ради этого эндпоинта фин-агент отказался от прямой записи в SQLite — там
    жила своя копия формулы безнала, которая уже разъезжалась с money.py
    (счёт 280 800 ₽ по ART ГАММА превратился в 285 700 ₽). Единственный
    источник расчёта — client_price/cash_from_client, здесь и нигде больше."""
    conn = get_production()
    try:
        if not conn.execute("SELECT 1 FROM orders WHERE id = ?", (body.order_id,)).fetchone():
            raise HTTPException(status_code=404, detail="Order not found")
        set_id = str(uuid.uuid4())
        now = _now()
        conn.execute(
            """INSERT INTO estimate_sets (id, order_id, title, status, payment_type, bank_pct, notes, costing_version, created_at, updated_at)
               VALUES (?, ?, ?, 'draft', ?, ?, ?, 'catalog_v1', ?, ?)""",
            (set_id, body.order_id, body.title, body.payment_type, body.bank_pct, body.notes, now, now)
        )
        for it in body.items:
            _insert_item(conn, set_id, it, body.payment_type, body.bank_pct)
        audit(conn, "estimate", set_id, "create",
              f"Создана смета «{body.title or '—'}» ({len(body.items)} поз.)")
        totals = set_totals(conn, set_id)
        conn.commit()
        items = [dict(r) for r in conn.execute(
            "SELECT * FROM estimate_items WHERE set_id = ? ORDER BY sort_order", (set_id,)
        ).fetchall()]
        return {
            "set_id": set_id,
            "set": dict(conn.execute("SELECT * FROM estimate_sets WHERE id = ?", (set_id,)).fetchone()),
            "items": items,
            "cost": totals["cost"],
            "price": totals["price"],
        }
    finally:
        conn.close()


@router.put("/sets/{set_id}")
def update_set(set_id: str, body: SetUpdate):
    conn = get_production()
    try:
        row = conn.execute("SELECT * FROM estimate_sets WHERE id = ?", (set_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Not found")
        fields = body.model_dump(exclude_unset=True)   # присланный null очищает поле
        move_to = fields.pop("order_id", None)
        fields.pop("force", None)                      # флаг гейта, а не колонка
        if not fields:
            if move_to:
                _move_set(conn, set_id, move_to)
                conn.commit()
                return dict(conn.execute("SELECT * FROM estimate_sets WHERE id = ?", (set_id,)).fetchone())
            return dict(row)
        # Вторая дверь к утверждению — тот же гейт, что у POST /approve. Без него
        # редактор смет обнулял цену заказа одним кликом (см. _check_sellable).
        if fields.get("status") == "approved" and row["status"] != "approved":
            _check_sellable(conn, set_id, bool(body.force))
        # У утверждённой сметы суммы согласованы с клиентом: менять payment_type/bank_pct нельзя.
        if row["status"] == "approved" and ("payment_type" in fields or "bank_pct" in fields):
            raise HTTPException(status_code=409, detail="Смета утверждена — тип оплаты и банковский % заморожены. Создай новую версию.")
        fields["updated_at"] = _now()
        set_clause = ", ".join(f"{k} = ?" for k in fields)
        conn.execute(
            f"UPDATE estimate_sets SET {set_clause} WHERE id = ?",
            list(fields.values()) + [set_id]
        )
        if body.bank_pct is not None:
            conn.execute(
                "UPDATE estimate_items SET bank_pct = ? WHERE set_id = ?",
                (body.bank_pct, set_id)
            )
        # Коммит ОДИН и в самом конце: если сюда пришёл status='approved', то
        # supersede прочих смет, is_primary, синк заказа и обязательства должны
        # зафиксироваться вместе со сменой статуса. Ранний commit оставлял после
        # падения _approve_set заказ с двумя активными сметами и старым планом.
        # Перенос — до approve-ветки: иначе смета успела бы утвердиться на заказе-доноре
        # (supersede его смет, синк его плана) и только потом уехать.
        moved = _move_set(conn, set_id, move_to) if move_to else None
        updated = conn.execute("SELECT * FROM estimate_sets WHERE id = ?", (set_id,)).fetchone()
        if updated["status"] == "approved":
            # Одна активная смета на заказ: supersede прочих + синк заказа + обязательства.
            # Перенос утверждённой сметы уже провёл всё это внутри _move_set —
            # второй вызов гнал supersede/синк/генерацию по кругу и писал в журнал
            # две записи об одном утверждении.
            if not (moved or {}).get("approved"):
                _approve_set(conn, set_id)
        else:
            audit(conn, "estimate", set_id, "update",
                  f"Правка сметы: {', '.join(k for k in fields if k != 'updated_at')}",
                  before_row=row)
        conn.commit()
        return dict(conn.execute("SELECT * FROM estimate_sets WHERE id = ?", (set_id,)).fetchone())
    finally:
        conn.close()


class MoveIn(BaseModel):
    order_id: str
    confirm: bool = False


@router.post("/sets/{set_id}/move")
def move_set(set_id: str, body: MoveIn):
    """Перенести смету в другой заказ вместе с обязательствами; планы обоих
    заказов пересчитываются. Заказ-донор без смет остаётся как есть — в ответе
    `donor_empty: true`, что с ним делать, решает Юра."""
    conn = get_production()
    try:
        res = _move_set(conn, set_id, body.order_id, confirm=body.confirm)
        conn.commit()
        return res
    finally:
        conn.close()


class ApproveIn(BaseModel):
    force: bool = False


@router.post("/sets/{set_id}/approve")
def approve_set(set_id: str, body: Optional[ApproveIn] = None):
    """Пометить смету актуальной. Для уже утверждённой — идемпотентно
    (догенерит недостающие обязательства, вернёт no-op diff)."""
    force = bool(body and body.force)
    conn = get_production()
    try:
        es = conn.execute("SELECT * FROM estimate_sets WHERE id = ?", (set_id,)).fetchone()
        if not es:
            raise HTTPException(status_code=404, detail="Set not found")
        already = es["status"] == "approved"
        if not already:
            _check_sellable(conn, set_id, force)
            conn.execute(
                "UPDATE estimate_sets SET status = 'approved', updated_at = ? WHERE id = ?",
                (_now(), set_id)
            )
        diff = _approve_set(conn, set_id)
        conn.commit()
        diff["already_approved"] = already
        return diff
    finally:
        conn.close()


class UnapproveIn(BaseModel):
    confirm: bool = False


@router.post("/sets/{set_id}/unapprove")
def unapprove_set(set_id: str, body: Optional[UnapproveIn] = None):
    """Рассогласовать смету — честно откатив всё, что сделало утверждение.

    До 24.08.2026 кнопка «Снять согласование» слала PUT {status:'draft'} и меняла
    ровно одну надпись: прочие сметы оставались superseded, is_primary — на этой,
    план заказа — пересчитанным, обязательства — созданными. Подпись обещала
    обратимость, которой не было.

    Откатываем: статус → draft, снимаем is_primary, поднимаем обратно сметы с
    superseded_by = этот сет, пересчитываем план заказа от новой активной сметы
    (_resync_order_plan — та же функция, что у переноса).

    Обязательства: те, по которым уже прошли деньги, НЕ удаляются никогда — иначе
    факт заказа потеряет источник. Без confirm возвращаем 409 со списком и ждём
    решения (форма ответа как у orders._apply_status → obligations_unpaid)."""
    confirm = bool(body and body.confirm)
    conn = get_production()
    try:
        es = conn.execute("SELECT * FROM estimate_sets WHERE id = ?", (set_id,)).fetchone()
        if not es:
            raise HTTPException(status_code=404, detail="Set not found")
        if es["status"] != "approved":
            raise HTTPException(status_code=409, detail="Смета не утверждена — отменять нечего")
        oid = es["order_id"]

        # Сначала вернуть то, что утверждение ЭТОЙ сметы перенесло с предшественниц
        # (repoint_obligations): строка едет на prev_*, план — от старой строки;
        # закрытые как superseded_estimate — переоткрыть. Только потом решать
        # судьбу обязательств, оставшихся у этой сметы.
        restoring = [r["id"] for r in conn.execute(
            "SELECT id FROM estimate_sets WHERE superseded_by = ?", (set_id,)).fetchall()]
        restored_obl = reopened_obl = 0
        if restoring:
            rh = ",".join("?" * len(restoring))
            # name/description repoint переписал именем строки НОВОЙ версии — вернуть
            # их обязан и откат, иначе обязательство навсегда носит название из
            # отменённой сметы. Восстанавливаем не из снимка, а той же формулой,
            # что их когда-то и породила (_creditor_name_for_line).
            for c in conn.execute(f"""
                SELECT c.id, c.name, c.prev_estimate_item_id, c.prev_estimate_line_id,
                       COALESCE(ROUND(el.line_total * COALESCE(ei.quantity, 1), 2), ei.cost_total) AS prev_total,
                       ei.title AS prev_item_title,
                       el.type AS prev_line_type, el.title AS prev_line_title,
                       el.master_id AS prev_line_master, el.contractor_name AS prev_line_contractor,
                       es.title AS prev_set_title, es.id AS prev_set_id
                  FROM creditors c
                  LEFT JOIN estimate_lines el ON el.id = c.prev_estimate_line_id
                  JOIN estimate_items ei ON ei.id = c.prev_estimate_item_id
                  JOIN estimate_sets  es ON es.id = ei.set_id
                 WHERE ei.set_id IN ({rh})""", restoring).fetchall():
                if c["prev_estimate_line_id"]:
                    name, description, _mid = _creditor_name_for_line(
                        conn, {"title": c["prev_item_title"]},
                        {"type": c["prev_line_type"], "title": c["prev_line_title"],
                         "master_id": c["prev_line_master"], "contractor_name": c["prev_line_contractor"]})
                else:
                    # Строка уровня позиции: имя repoint не трогал, подпись — смета
                    name, description = c["name"], f"Смета: {c['prev_set_title'] or c['prev_set_id']}"
                conn.execute(
                    """UPDATE creditors SET estimate_item_id = ?, estimate_line_id = ?,
                              total = COALESCE(?, total), amount_plan = COALESCE(?, amount_plan),
                              name = ?, description = ?,
                              prev_estimate_item_id = NULL, prev_estimate_line_id = NULL
                        WHERE id = ?""",
                    (c["prev_estimate_item_id"], c["prev_estimate_line_id"], c["prev_total"], c["prev_total"],
                     name, description, c["id"]))
                restored_obl += 1
            reopened_obl = conn.execute(f"""
                UPDATE creditors SET status = 'open', closed_at = NULL, closed_reason = NULL
                 WHERE status = 'closed' AND closed_reason = 'superseded_estimate'
                   AND id IN (SELECT c.id FROM creditors c
                                LEFT JOIN estimate_lines el ON el.id = c.estimate_line_id
                                JOIN estimate_items ei ON ei.id = COALESCE(el.item_id, c.estimate_item_id)
                               WHERE ei.set_id IN ({rh}))""", restoring).rowcount

        # Что стало с обязательствами этой сметы. Признак «трогали деньгами» — тот же,
        # что в обязательствах вообще: paid или покрытие расходом (obligations.coverage).
        from obligations import coverage as _coverage
        cov = _coverage(conn, [oid]) if oid else {}
        # Строки уровня позиции (без состава) привязаны только estimate_item_id —
        # LEFT JOIN, иначе их ни показать, ни удалить.
        creds = [dict(r) for r in conn.execute(
            """SELECT c.id, c.name, c.description, c.total, c.paid, c.status, c.closed_reason,
                      EXISTS(SELECT 1 FROM master_ledger m WHERE m.creditor_id = c.id) AS has_ledger
                 FROM creditors c
                 LEFT JOIN estimate_lines el ON el.id = c.estimate_line_id
                 JOIN estimate_items ei ON ei.id = COALESCE(el.item_id, c.estimate_item_id)
                WHERE ei.set_id = ?""", (set_id,)).fetchall()]
        keep, drop = [], []
        for c in creds:
            covered = (cov.get(c["id"]) or {}).get("covered", 0.0)
            # Признанный долг и строка с проводкой лицевого счёта — тоже «деньги»:
            # удалить такую строку значит осиротить проводку и уронить сальдо.
            touched = ((c["paid"] or 0) > 0 or covered > 0 or bool(c["has_ledger"])
                       or c["closed_reason"] == "recognized")
            item = {"id": c["id"], "name": c["description"] or c["name"],
                    "plan": round(c["total"] or 0, 2), "paid": round(c["paid"] or 0, 2),
                    "covered": round(covered, 2)}
            (keep if touched else drop).append(item)

        will_restore = conn.execute(
            "SELECT COUNT(*) FROM estimate_sets WHERE superseded_by = ?", (set_id,)).fetchone()[0]

        if not confirm and (drop or keep or will_restore):
            raise HTTPException(status_code=409, detail={
                "code": "unapprove_confirm",
                "message": "Рассогласование откатит утверждение — подтверди последствия",
                "restore_sets": will_restore,
                "obligations_delete": drop,
                "obligations_keep": keep,
            })

        for c in drop:
            conn.execute("DELETE FROM creditors WHERE id = ?", (c["id"],))
        conn.execute(
            "UPDATE estimate_sets SET status = 'draft', is_primary = 0, updated_at = ? WHERE id = ?",
            (_now(), set_id))
        restored = conn.execute(
            "UPDATE estimate_sets SET status = 'draft', superseded_by = NULL, updated_at = ? "
            "WHERE superseded_by = ?", (_now(), set_id)).rowcount
        plan = _resync_order_plan(conn, oid) if oid else {}
        audit(conn, "estimate", set_id, "update",
              f"Рассогласование: смет поднято {restored}, обязательств удалено {len(drop)}, "
              f"оставлено с фактом {len(keep)}, возвращено на прежние строки {restored_obl}, "
              f"переоткрыто {reopened_obl}", before_row=es)
        conn.commit()
        return {"ok": True, "restored_sets": restored,
                "obligations_deleted": len(drop), "obligations_kept": keep,
                "obligations_restored": restored_obl, "obligations_reopened": reopened_obl,
                "plan": plan}
    finally:
        conn.close()


@router.get("/review-queue")
def review_queue():
    """Очередь смет к утверждению: draft-сеты живых заказов, у которых нет более
    свежего approved. Для ревью — дельта «план заказа сейчас → станет после approve»
    и признаки рисков: без строк (обязательства лягут крупно, по позициям),
    без продажных цен (approve обнулит цену заказа)."""
    conn = get_production()
    try:
        rows = conn.execute(
            """SELECT es.id, es.title, es.created_at, es.payment_type, es.bank_pct,
                      es.order_id, o.number AS order_number, o.title AS order_title,
                      o.status AS order_status, o.price_plan AS order_price_plan,
                      o.cost_plan AS order_cost_plan, c.name AS customer_name
               FROM estimate_sets es
               JOIN orders o ON o.id = es.order_id
               LEFT JOIN customers c ON c.id = o.customer_id
               WHERE es.status = 'draft' AND o.archived = 0 AND o.status != 'cancelled'
                 AND NOT EXISTS (
                   SELECT 1 FROM estimate_sets a
                   WHERE a.order_id = es.order_id AND a.status = 'approved'
                     AND a.created_at > es.created_at)
               ORDER BY o.created_at DESC, es.created_at DESC"""
        ).fetchall()

        # Пачкой вместо 2N+1: все позиции и счётчики строк для сетов очереди — двумя
        # запросами, дальше только раскладка в Python (читающий эндпоинт в БД не пишет).
        set_ids = [r["id"] for r in rows]
        items_by_set: dict = {sid: [] for sid in set_ids}
        counts_by_set: dict = {sid: {"items": 0, "lines": 0, "lines_no_price": 0} for sid in set_ids}
        if set_ids:
            ph = ",".join("?" * len(set_ids))
            for it in conn.execute(
                f"SELECT set_id, cost_total, sale_price, bank_pct FROM estimate_items WHERE set_id IN ({ph})",
                set_ids,
            ):
                items_by_set[it["set_id"]].append(it)
            for c in conn.execute(
                f"""SELECT ei.set_id AS set_id,
                           COUNT(DISTINCT ei.id) AS items, COUNT(el.id) AS lines,
                           SUM(CASE WHEN el.id IS NOT NULL AND IFNULL(el.unit_price, 0) <= 0 THEN 1 ELSE 0 END) AS lines_no_price
                    FROM estimate_items ei LEFT JOIN estimate_lines el ON el.item_id = ei.id
                    WHERE ei.set_id IN ({ph}) GROUP BY ei.set_id""",
                set_ids,
            ):
                counts_by_set[c["set_id"]] = {"items": c["items"], "lines": c["lines"], "lines_no_price": c["lines_no_price"]}

        out = []
        for r in rows:
            t = totals_from_items(items_by_set[r["id"]], r["payment_type"], r["bank_pct"])
            counts = counts_by_set[r["id"]]
            out.append({
                "set_id": r["id"],
                "set_title": r["title"],
                "set_created_at": r["created_at"],
                "payment_type": r["payment_type"],
                "bank_pct": r["bank_pct"],
                "order_id": r["order_id"],
                "order_number": r["order_number"],
                "order_title": r["order_title"],
                "order_status": r["order_status"],
                "customer_name": r["customer_name"],
                "items_count": counts["items"] or 0,
                "lines_count": counts["lines"] or 0,
                "lines_no_price": counts["lines_no_price"] or 0,
                "set_cost": t["cost"],
                "set_price": t["price"],
                "price_plan_now": r["order_price_plan"] or 0,
                "cost_plan_now": r["order_cost_plan"] or 0,
                "price_delta": round(t["price"] - (r["order_price_plan"] or 0), 2),
                "cost_delta": round(t["cost"] - (r["order_cost_plan"] or 0), 2),
            })
        return {"sets": out}
    finally:
        conn.close()


@router.delete("/sets/{set_id}")
def delete_set(set_id: str):
    conn = get_production()
    try:
        row = conn.execute("SELECT id, status FROM estimate_sets WHERE id = ?", (set_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Not found")
        if row["status"] == "approved":
            raise HTTPException(status_code=409, detail="Утверждённую смету нельзя удалить (по ней выставлен счёт). Сначала переведи в superseded.")
        # cascade manually (SQLite foreign keys may not be enforced)
        items = conn.execute("SELECT id FROM estimate_items WHERE set_id = ?", (set_id,)).fetchall()
        # Картинки позиций каскад снимет сам, а файлы на диске — нет: пути
        # собираем до удаления, сносим после коммита (media.media_files_of).
        from routers.media import media_files_of, unlink_files
        files = media_files_of(conn, estimate_item_ids=[i["id"] for i in items])
        for item in items:
            conn.execute("DELETE FROM estimate_lines WHERE item_id = ?", (item["id"],))
        conn.execute("DELETE FROM estimate_items WHERE set_id = ?", (set_id,))
        conn.execute("DELETE FROM estimate_sets WHERE id = ?", (set_id,))
        conn.commit()
        unlink_files(files)
        return {"ok": True}
    finally:
        conn.close()


class VoidExpected(BaseModel):
    order_id: str
    status: Literal["draft"] = "draft"
    updated_at: Optional[str] = None


class VoidIn(BaseModel):
    expected: VoidExpected
    reason: Optional[str] = None


@router.post("/sets/{set_id}/void")
def void_draft_set(set_id: str, body: VoidIn):
    """Аннулировать ошибочный ЧЕРНОВИК сметы целиком (ТЗ Баффета 11.12.2026, ORD-107).

    В отличие от голого DELETE: сверяет expected (заказ, статус, updated_at — гонка),
    отказывает, если на смете есть обязательства, или если это последняя смета заказа,
    а по заказу уже шли деньги (платежи/расходы) — план обнулится под живыми деньгами.
    Пересчитывает план заказа (`_resync_order_plan`: смет не осталось → цена/себестоимость 0)
    и пишет снимок сметы в audit_log (сущность estimate, action delete → история заказа)."""
    conn = get_production()
    try:
        s = conn.execute("SELECT * FROM estimate_sets WHERE id = ?", (set_id,)).fetchone()
        if not s:
            raise HTTPException(status_code=404, detail="Not found")
        exp = body.expected
        # Не-черновик — окончательный отказ, а не гонка: expected.status бывает только 'draft',
        # и «повтори с актуальными expected» зациклило бы агента. Поэтому эта проверка первой.
        if s["status"] != "draft":
            raise HTTPException(status_code=409, detail={
                "code": "estimate_not_draft", "current": {"status": s["status"]},
                "message": "Аннулировать можно только черновик. Утверждённую — сначала unapprove"})
        if s["order_id"] != exp.order_id \
                or (exp.updated_at is not None and s["updated_at"] != exp.updated_at):
            raise HTTPException(status_code=409, detail={
                "code": "estimate_changed",
                "current": {"order_id": s["order_id"], "status": s["status"], "updated_at": s["updated_at"]},
                "message": "Смета уже не та, что ожидалась. Перечитай заказ и повтори с актуальными expected"})
        creds = conn.execute(
            """SELECT id, name, total, paid, status FROM creditors
               WHERE estimate_item_id IN (SELECT id FROM estimate_items WHERE set_id = ?)
                  OR estimate_line_id IN (SELECT el.id FROM estimate_lines el
                                          JOIN estimate_items ei ON ei.id = el.item_id
                                          WHERE ei.set_id = ?)""", (set_id, set_id)).fetchall()
        if creds:
            raise HTTPException(status_code=409, detail={
                "code": "estimate_has_obligations", "obligations": [dict(c) for c in creds],
                "message": "По смете созданы обязательства — сначала разберись с ними (закрыть/удалить)"})
        others = conn.execute("SELECT COUNT(*) FROM estimate_sets WHERE order_id = ? AND id != ?",
                              (s["order_id"], set_id)).fetchone()[0]
        if not others:
            pay = conn.execute("SELECT COUNT(*), COALESCE(SUM(amount),0) FROM payments WHERE order_id = ?",
                               (s["order_id"],)).fetchone()
            exp_ = conn.execute("SELECT COUNT(*), COALESCE(SUM(amount),0) FROM expenses WHERE order_id = ?",
                                (s["order_id"],)).fetchone()
            if pay[0] or exp_[0]:
                raise HTTPException(status_code=409, detail={
                    "code": "order_has_money",
                    "payments": {"count": pay[0], "sum": pay[1]}, "expenses": {"count": exp_[0], "sum": exp_[1]},
                    "message": "Это последняя смета заказа, а по нему уже есть платежи/расходы — "
                               "план обнулится под живыми деньгами. Решение — за Юрой"})
        items = conn.execute("SELECT id FROM estimate_items WHERE set_id = ?", (set_id,)).fetchall()
        n_lines = conn.execute(
            "SELECT COUNT(*) FROM estimate_lines WHERE item_id IN (SELECT id FROM estimate_items WHERE set_id = ?)",
            (set_id,)).fetchone()[0]
        from routers.media import media_files_of, unlink_files
        files = media_files_of(conn, estimate_item_ids=[i["id"] for i in items])
        conn.execute("DELETE FROM estimate_lines WHERE item_id IN (SELECT id FROM estimate_items WHERE set_id = ?)",
                     (set_id,))
        conn.execute("DELETE FROM estimate_items WHERE set_id = ?", (set_id,))
        conn.execute("DELETE FROM estimate_sets WHERE id = ?", (set_id,))
        plan = _resync_order_plan(conn, s["order_id"])
        audit(conn, "estimate", set_id, "delete",
              f"Аннулирован черновик сметы «{s['title'] or '—'}» ({len(items)} поз., {n_lines} стр.)"
              + (f": {body.reason}" if body.reason else "")
              + f"; план заказа {plan['price_before']:g}/{plan['cost_before']:g} → "
                f"{plan['price_after']:g}/{plan['cost_after']:g}",
              before_row=s)
        conn.commit()
        unlink_files(files)
        from routers.orders import _order_card
        return {"ok": True, "voided": set_id, "items": len(items), "lines": n_lines,
                "plan": plan, "order": _order_card(conn, s["order_id"])}
    finally:
        conn.close()


@router.post("/sets/{set_id}/new-version")
def new_set_version(set_id: str):
    """Новая редактируемая версия сметы: полная копия (позиции + строки) в статусе draft.

    Утверждённая смета заморожена (клиент согласовал) — правки идут в новой версии;
    при её утверждении старая автоматически уйдёт в superseded."""
    conn = get_production()
    try:
        src = conn.execute("SELECT * FROM estimate_sets WHERE id = ?", (set_id,)).fetchone()
        if not src:
            raise HTTPException(status_code=404, detail="Not found")
        now = _now()
        new_id = str(uuid.uuid4())
        base_title = (src["title"] or "Смета").split(" · v")[0]
        version = conn.execute(
            "SELECT COUNT(*) FROM estimate_sets WHERE order_id = ?", (src["order_id"],)
        ).fetchone()[0] + 1
        conn.execute(
            """INSERT INTO estimate_sets (id, order_id, title, status, payment_type, bank_pct, notes, created_at, updated_at)
               VALUES (?, ?, ?, 'draft', ?, ?, ?, ?, ?)""",
            (new_id, src["order_id"], f"{base_title} · v{version}", src["payment_type"], src["bank_pct"], src["notes"], now, now)
        )
        items = conn.execute(
            "SELECT * FROM estimate_items WHERE set_id = ? ORDER BY sort_order", (set_id,)
        ).fetchall()
        for it in items:
            new_item_id = str(uuid.uuid4())
            conn.execute(
                """INSERT INTO estimate_items (id, set_id, title, category, brand, markup, quantity, overhead_pct,
                                               tax_pct, cost_total, sale_price, bank_pct, sort_order, catalog_item_id, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (new_item_id, new_id, it["title"], it["category"], it["brand"], it["markup"], it["quantity"],
                 it["overhead_pct"], it["tax_pct"], it["cost_total"], it["sale_price"], it["bank_pct"],
                 it["sort_order"], it["catalog_item_id"], now)
            )
            for ln in conn.execute("SELECT * FROM estimate_lines WHERE item_id = ? ORDER BY sort_order", (it["id"],)):
                conn.execute(
                    """INSERT INTO estimate_lines (id, item_id, type, title, qty, unit, unit_price, line_total,
                                                   material_id, sort_order, master_id, contractor_name, work_type_id,
                                                   material_code, price_supplier, price_date, internal, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (str(uuid.uuid4()), new_item_id, ln["type"], ln["title"], ln["qty"], ln["unit"],
                     ln["unit_price"], ln["line_total"], ln["material_id"], ln["sort_order"],
                     ln["master_id"], ln["contractor_name"], ln["work_type_id"],
                     ln["material_code"], ln["price_supplier"], ln["price_date"],
                     ln["internal"] if "internal" in ln.keys() else 0, now)
                )
        conn.commit()
        return dict(conn.execute("SELECT * FROM estimate_sets WHERE id = ?", (new_id,)).fetchone())
    finally:
        conn.close()


@router.get("/sets/{set_id}/price-check")
def price_check(set_id: str):
    """Проверка протухшей сметы: возраст >14 дней или подорожание металла >5%.

    Сравнивает замороженную цену привязанных материалов с текущей дешёвой из прайса.
    Возвращает алерты для баннера «пересчитать перед выставлением счёта».

    off_list — строки, чья цена не из действующего прайса (решение Юры 23.12.2026): позиции
    нет в прайсах ни у кого либо она пропала у поставщика, чья цена заморожена в строке."""
    STALE_DAYS = 14
    RISE_PCT = 5.0
    conn = get_production()
    try:
        s = conn.execute("SELECT id, created_at, updated_at FROM estimate_sets WHERE id = ?", (set_id,)).fetchone()
        if not s:
            raise HTTPException(status_code=404, detail="Not found")
        # Возраст сметы — по последнему изменению
        age_days = None
        ref = s["updated_at"] or s["created_at"]
        if ref:
            try:
                dt = datetime.fromisoformat(ref.replace("Z", ""))
                age_days = (datetime.utcnow() - dt).days
            except Exception:
                age_days = None

        mat_lines = conn.execute(
            """SELECT el.id, el.title, el.unit_price, el.material_code, el.price_supplier, el.price_date
               FROM estimate_lines el JOIN estimate_items ei ON ei.id = el.item_id
               WHERE ei.set_id = ? AND el.material_code IS NOT NULL AND el.material_code != ''""",
            (set_id,)
        ).fetchall()

        mconn = get_materials()
        risen = []
        off_list = []
        linked = 0
        try:
            loads = load_dates(mconn) if mat_lines else {}
            for ln in mat_lines:
                linked += 1
                offers = _supplier_prices(mconn, ln["material_code"], loads)
                best = offers[0] if offers else None
                sup = SUPPLIER_ALIASES.get((ln["price_supplier"] or "").strip().lower())
                own = [o for o in offers if o["supplier"] == sup]
                gone = best if best and best["price_stale"] else (
                    own[0] if own and own[0]["price_stale"] else None)
                if gone:
                    live = None if best["price_stale"] else best
                    off_list.append({
                        "line_id": ln["id"],
                        "title": ln["title"],
                        "frozen_price": ln["unit_price"],
                        "last_price": gone["price"],
                        "last_price_date": gone["price_date"],
                        "supplier": gone["supplier_label"],
                        **price_marks(gone),
                        "current_price": live["price"] if live else None,
                        "current_supplier": live["supplier_label"] if live else None,
                    })
                if not best or not ln["unit_price"] or ln["unit_price"] <= 0:
                    continue
                cur = best["price"]
                frozen = ln["unit_price"]
                pct = round((cur - frozen) / frozen * 100, 1)
                if pct > RISE_PCT:
                    risen.append({
                        "line_id": ln["id"],
                        "title": ln["title"],
                        "frozen_price": frozen,
                        "current_price": cur,
                        "supplier": best.get("supplier_label") or best.get("supplier"),
                        "pct": pct,
                        **price_marks(best),   # price_stale: current_price — последняя известная, не действующая
                    })
        finally:
            mconn.close()

        stale_age = age_days is not None and age_days > STALE_DAYS
        return {
            "age_days": age_days,
            "stale_age": stale_age,
            "linked_materials": linked,
            "risen": risen,
            "any_risen": len(risen) > 0,
            "off_list": off_list,
            "stale": bool(stale_age or risen),
        }
    finally:
        conn.close()


# ─── estimate_items ──────────────────────────────────────────────────────────

def _insert_item(conn, set_id: str, body: ItemCreate, payment_type: str, set_bank_pct) -> str:
    """Вставка позиции сметы с ценами (в т.ч. «за штуку»). Без commit — вызывающий
    решает, чем закрыть транзакцию. Общая точка для add_item и create_set_full."""
    item_id = str(uuid.uuid4())
    bank_pct = body.bank_pct if body.bank_pct is not None else (set_bank_pct or DEFAULT_BANK_PCT)
    sort_order = body.sort_order
    if not sort_order:
        sort_order = conn.execute(
            "SELECT COALESCE(MAX(sort_order), 0) + 1 FROM estimate_items WHERE set_id = ?", (set_id,)
        ).fetchone()[0]
    fields = body.model_dump(exclude_unset=True)
    # bank_pct берём эффективный (переданный в позиции важнее сетового): цена
    # «к оплате» за штуку должна разворачиваться тем же процентом, что и хранится.
    _apply_unit_fields(
        fields,
        quantity=body.quantity or 1,
        payment_type=payment_type or "cash",
        bank_pct=bank_pct,
    )
    conn.execute(
        """INSERT INTO estimate_items (id, set_id, title, category, markup, quantity, overhead_pct, tax_pct, cost_total, sale_price, bank_pct, sort_order, created_at)
           VALUES (?, ?, ?, ?, ?, ?, 0, 0, ?, ?, ?, ?, ?)""",
        (item_id, set_id, body.title, body.category, body.markup, body.quantity,
         fields.get("cost_total") or 0, fields.get("sale_price") or 0,
         bank_pct, sort_order, _now())
    )
    return item_id


@router.post("/sets/{set_id}/items")
def add_item(set_id: str, body: ItemCreate):
    conn = get_production()
    try:
        set_row = conn.execute(
            "SELECT id, payment_type, bank_pct FROM estimate_sets WHERE id = ?", (set_id,)
        ).fetchone()
        if not set_row:
            raise HTTPException(status_code=404, detail="Set not found")
        _assert_set_editable(conn, set_id)
        item_id = _insert_item(conn, set_id, body, set_row["payment_type"], set_row["bank_pct"])
        conn.commit()
        set_status = conn.execute("SELECT status FROM estimate_sets WHERE id = ?", (set_id,)).fetchone()
        if set_status and set_status["status"] == "approved":
            _sync_order_from_set(conn, set_id)
            conn.commit()
        return dict(conn.execute("SELECT * FROM estimate_items WHERE id = ?", (item_id,)).fetchone())
    finally:
        conn.close()


@router.put("/items/{item_id}")
def update_item(item_id: str, body: ItemUpdate):
    conn = get_production()
    try:
        row = conn.execute("SELECT * FROM estimate_items WHERE id = ?", (item_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Not found")
        _assert_item_editable(conn, item_id)
        fields = body.model_dump(exclude_unset=True)   # присланный null очищает поле
        es = conn.execute(
            """SELECT es.payment_type, es.bank_pct FROM estimate_sets es
               JOIN estimate_items ei ON ei.set_id = es.id WHERE ei.id = ?""",
            (item_id,)).fetchone()
        _apply_unit_fields(
            fields,
            quantity=fields.get("quantity") or row["quantity"] or 1,
            payment_type=(es["payment_type"] if es else "cash") or "cash",
            bank_pct=es["bank_pct"] if es else None,
        )
        if fields:
            set_clause = ", ".join(f"{k} = ?" for k in fields)
            conn.execute(
                f"UPDATE estimate_items SET {set_clause} WHERE id = ?",
                list(fields.values()) + [item_id]
            )
            # Журнал — только денежные правки позиции, не каждое переименование
            if fields.keys() & {"cost_total", "sale_price", "markup", "quantity", "bank_pct"}:
                audit(conn, "estimate_item", item_id, "update",
                      f"Позиция «{row['title']}»: {', '.join(sorted(fields))}", before_row=row)
        if "quantity" in fields:
            _recalc_item(conn, item_id)
        _touch_set(conn, item_id)
        _sync_order_if_approved(conn, item_id)
        conn.commit()
        return dict(conn.execute("SELECT * FROM estimate_items WHERE id = ?", (item_id,)).fetchone())
    finally:
        conn.close()


@router.delete("/items/{item_id}")
def delete_item(item_id: str):
    conn = get_production()
    try:
        item_row = conn.execute(
            "SELECT set_id FROM estimate_items WHERE id = ?", (item_id,)
        ).fetchone()
        if not item_row:
            raise HTTPException(status_code=404, detail="Not found")
        set_id = item_row["set_id"]
        _assert_set_editable(conn, set_id)
        _touch_set(conn, item_id)
        before = conn.execute("SELECT * FROM estimate_items WHERE id = ?", (item_id,)).fetchone()
        from routers.media import media_files_of, unlink_files
        files = media_files_of(conn, estimate_item_ids=[item_id])
        conn.execute("DELETE FROM estimate_lines WHERE item_id = ?", (item_id,))
        conn.execute("DELETE FROM estimate_items WHERE id = ?", (item_id,))
        audit(conn, "estimate_item", item_id, "delete",
              f"Удалена позиция «{before['title']}» ({before['sale_price'] or 0:g} ₽)", before_row=before)
        conn.commit()
        unlink_files(files)   # каскад унёс строки media, файлы сносим сами
        # Sync after deletion so totals exclude the removed item
        set_row = conn.execute("SELECT status FROM estimate_sets WHERE id = ?", (set_id,)).fetchone()
        if set_row and set_row["status"] == "approved":
            _sync_order_from_set(conn, set_id)
            conn.commit()
        return {"ok": True}
    finally:
        conn.close()


@router.post("/items/{item_id}/to-catalog")
def sync_item_to_catalog(item_id: str):
    conn = get_production()
    try:
        item = conn.execute("SELECT * FROM estimate_items WHERE id = ?", (item_id,)).fetchone()
        if not item:
            raise HTTPException(status_code=404, detail="Not found")
        item = dict(item)
        now = _now()
        catalog_id = item.get("catalog_item_id")

        if catalog_id and conn.execute("SELECT id FROM catalog_items WHERE id = ?", (catalog_id,)).fetchone():
            conn.execute(
                "UPDATE catalog_items SET title=?, brand=?, cost_total=?, sale_price=?, updated_at=? WHERE id=?",
                (item["title"] or "Без названия", item.get("brand"), item["cost_total"], item["sale_price"], now, catalog_id)
            )
            conn.execute("DELETE FROM catalog_item_lines WHERE item_id = ?", (catalog_id,))
        else:
            catalog_id = str(uuid.uuid4())
            markup_pct = round((item.get("markup") or 2.0) * 100 - 100, 1)
            conn.execute(
                """INSERT INTO catalog_items (id, title, brand, category, markup_pct, cost_total, sale_price, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (catalog_id, item["title"] or "Без названия", item.get("brand"), item.get("category"),
                 markup_pct, item["cost_total"], item["sale_price"], now, now)
            )
            conn.execute("UPDATE estimate_items SET catalog_item_id=? WHERE id=?", (catalog_id, item_id))

        lines = conn.execute(
            "SELECT * FROM estimate_lines WHERE item_id = ? ORDER BY sort_order", (item_id,)
        ).fetchall()
        for i, line in enumerate(lines):
            # Привязки (номенклатура/вид работ/исполнитель) едут в каталог —
            # чтобы разворот обратно в смету тянул живые цены и ставки.
            conn.execute(
                """INSERT INTO catalog_item_lines (id, item_id, type, title, qty, unit, unit_price, line_total,
                                                   sort_order, material_code, work_type_id, master_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (str(uuid.uuid4()), catalog_id, line["type"], line["title"],
                 line["qty"], line["unit"], line["unit_price"], line["line_total"], i,
                 line["material_code"], line["work_type_id"], line["master_id"])
            )
        conn.commit()
        return {"catalog_item_id": catalog_id}
    finally:
        conn.close()


# ─── estimate_lines ──────────────────────────────────────────────────────────

@router.post("/items/{item_id}/lines")
def add_line(item_id: str, body: LineCreate):
    conn = get_production()
    try:
        if not conn.execute("SELECT id FROM estimate_items WHERE id = ?", (item_id,)).fetchone():
            raise HTTPException(status_code=404, detail="Item not found")
        _assert_item_editable(conn, item_id)
        line_id = str(uuid.uuid4())
        unit_price = body.unit_price
        price_supplier = body.price_supplier
        price_date = body.price_date
        marks = {}   # цену поставил сервер → ответ говорит, действующая ли она
        # Привязка к номенклатуре: замораживаем самую дешёвую актуальную цену + дату прайса.
        if body.material_code and (unit_price == 0 or not price_date):
            best = _lookup_cheapest(body.material_code)
            if best:
                if unit_price == 0:
                    unit_price = best["price"]
                    marks = price_marks(best)
                price_supplier = price_supplier or best["supplier"]
                price_date = price_date or best["price_date"]
        line_total = round(body.qty * unit_price, 2)
        title = body.title
        # If work_type chosen, sync title to its name
        if body.work_type_id:
            wt = conn.execute("SELECT name FROM work_types WHERE id = ?", (body.work_type_id,)).fetchone()
            if wt:
                title = wt["name"]
        # Исполнитель текстом (агенты шлют только contractor_name) → id из картотеки
        # сразу, а не на approve: лицевой счёт и покрытие ищут по master_id.
        master_id = body.master_id or _find_master(conn, body.contractor_name or "")
        conn.execute(
            """INSERT INTO estimate_lines (id, item_id, type, title, qty, unit, unit_price, line_total, sort_order, master_id, contractor_name, work_type_id, material_code, price_supplier, price_date, internal, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (line_id, item_id, body.type, title, body.qty, body.unit, unit_price, line_total,
             body.sort_order, master_id, body.contractor_name, body.work_type_id,
             body.material_code, price_supplier, price_date, int(bool(body.internal)), _now())
        )
        _recalc_item(conn, item_id)
        _touch_set(conn, item_id)
        _sync_order_if_approved(conn, item_id)
        conn.commit()
        return {**dict(conn.execute("SELECT * FROM estimate_lines WHERE id = ?", (line_id,)).fetchone()), **marks}
    finally:
        conn.close()


@router.put("/lines/{line_id}")
def update_line(line_id: str, body: LineUpdate):
    conn = get_production()
    try:
        row = conn.execute("SELECT * FROM estimate_lines WHERE id = ?", (line_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Not found")
        _assert_item_editable(conn, row["item_id"])
        # exclude_unset: обновляются только присланные поля, присланный null пишется
        # как NULL — можно ОТВЯЗАТЬ мастера/вид работ/материал, а не только заменить.
        fields = body.model_dump(exclude_unset=True)
        no_learn = bool(fields.pop("no_learn", False) or False)   # не колонка — только флаг поведения
        if "internal" in fields:
            fields["internal"] = int(bool(fields["internal"]))
        # If work_type chosen, sync title to its name
        if fields.get("work_type_id"):
            wt = conn.execute("SELECT name FROM work_types WHERE id = ?", (fields["work_type_id"],)).fetchone()
            if wt:
                fields["title"] = wt["name"]
        marks = {}   # цену поставил сервер → ответ говорит, действующая ли она
        # Привязка к номенклатуре: если пришёл material_code без явной цены/даты — заморозить дешёвую.
        if fields.get("material_code") and ("unit_price" not in fields or "price_date" not in fields):
            best = _lookup_cheapest(fields["material_code"])
            if best:
                if "unit_price" not in fields:
                    marks = price_marks(best)
                fields.setdefault("unit_price", best["price"])
                fields.setdefault("price_supplier", best["supplier"])
                fields.setdefault("price_date", best["price_date"])
        # Сменили исполнителя текстом, id не прислали → найти в картотеке (или снять
        # старую привязку, если имя больше ни к кому не подходит).
        if "contractor_name" in fields and "master_id" not in fields:
            fields["master_id"] = _find_master(conn, fields["contractor_name"] or "")
        # recalc line_total
        qty = fields.get("qty", row["qty"]) or 0
        unit_price = fields.get("unit_price", row["unit_price"]) or 0
        fields["line_total"] = round(qty * unit_price, 2)
        set_clause = ", ".join(f"{k} = ?" for k in fields)
        conn.execute(
            f"UPDATE estimate_lines SET {set_clause} WHERE id = ?",
            list(fields.values()) + [line_id]
        )
        # Auto-link master ↔ work_type
        final = conn.execute("SELECT * FROM estimate_lines WHERE id = ?", (line_id,)).fetchone()
        if final["master_id"] and final["work_type_id"]:
            conn.execute(
                "INSERT OR IGNORE INTO master_work_types (master_id, work_type_id) VALUES (?, ?)",
                (final["master_id"], final["work_type_id"])
            )
        # Ставку работы из строки НЕ запоминаем: цена работы у Юры разовая (мастер
        # называет её заново каждый раз), а разовая цена в справочнике потом молча
        # подставилась бы в другую смету. Историю цен costing собирает из самих строк.
        if fields.keys() & {"unit_price", "qty", "line_total"}:
            audit(conn, "estimate_line", line_id, "update",
                  f"Строка «{row['title']}»: {row['unit_price'] or 0:g} → {final['unit_price'] or 0:g} ₽/{final['unit'] or 'ед'}",
                  before_row=row)
        _recalc_item(conn, row["item_id"])
        _touch_set(conn, row["item_id"])
        _sync_order_if_approved(conn, row["item_id"])
        conn.commit()
        return {**dict(conn.execute("SELECT * FROM estimate_lines WHERE id = ?", (line_id,)).fetchone()), **marks}
    finally:
        conn.close()


@router.delete("/lines/{line_id}")
def delete_line(line_id: str):
    conn = get_production()
    try:
        row = conn.execute("SELECT item_id FROM estimate_lines WHERE id = ?", (line_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Not found")
        item_id = row["item_id"]
        _assert_item_editable(conn, item_id)
        conn.execute("DELETE FROM estimate_lines WHERE id = ?", (line_id,))
        _recalc_item(conn, item_id)
        _touch_set(conn, item_id)
        _sync_order_if_approved(conn, item_id)
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


# ─── Import from catalog ─────────────────────────────────────────────────────

@router.post("/items/from-catalog")
def from_catalog(body: FromCatalog):
    conn = get_production()
    try:
        if not conn.execute("SELECT id FROM estimate_sets WHERE id = ?", (body.set_id,)).fetchone():
            raise HTTPException(status_code=404, detail="Set not found")
        _assert_set_editable(conn, body.set_id)
        cat = conn.execute("SELECT * FROM catalog_items WHERE id = ?", (body.catalog_item_id,)).fetchone()
        if not cat:
            raise HTTPException(status_code=404, detail="Catalog item not found")
        cat = dict(cat)
        cat_lines = conn.execute(
            "SELECT * FROM catalog_item_lines WHERE item_id = ? ORDER BY sort_order",
            (body.catalog_item_id,)
        ).fetchall()

        markup = 1 + (cat["markup_pct"] or 30) / 100
        item_id = str(uuid.uuid4())
        sort_order = conn.execute(
            "SELECT COALESCE(MAX(sort_order), 0) + 1 FROM estimate_items WHERE set_id = ?",
            (body.set_id,)
        ).fetchone()[0]
        set_bank_pct_row = conn.execute(
            "SELECT bank_pct FROM estimate_sets WHERE id = ?", (body.set_id,)
        ).fetchone()
        set_bank_pct = (set_bank_pct_row["bank_pct"] if set_bank_pct_row else None) or 13
        conn.execute(
            """INSERT INTO estimate_items (id, set_id, title, category, markup, overhead_pct, tax_pct, cost_total, sale_price, bank_pct, sort_order, catalog_item_id, created_at)
               VALUES (?, ?, ?, ?, ?, 0, 0, 0, 0, ?, ?, ?, ?)""",
            (item_id, body.set_id, cat["title"], cat["category"], round(markup, 4), set_bank_pct, sort_order, body.catalog_item_id, _now())
        )
        for i, cl in enumerate(cat_lines):
            line_id = str(uuid.uuid4())
            # Живые цены вместо статичных из каталога: материал — по коду из прайса
            # (с заморозкой поставщика/даты), работа — по ставке вид×исполнитель.
            # percent-ставки здесь не считаем (продажная цена позиции ещё 0) —
            # их доводит cost-fill. Статичная unit_price каталога — фолбэк.
            unit_price = cl["unit_price"] or 0
            price_supplier = price_date = None
            applied_rate = rate_scheme = rate_date = None
            if cl["material_code"]:
                best = _lookup_cheapest(cl["material_code"])
                if best and best.get("price"):
                    unit_price, price_supplier, price_date = best["price"], best["supplier"], best["price_date"]
            if cl["type"] in ("labor", "service") and cl["work_type_id"]:
                rate = find_work_rate(conn, cl["work_type_id"], cl["master_id"])
                if rate and rate["scheme"] != "percent":
                    # Ступень по объёму: позиция из каталога создаётся количеством 1,
                    # партия = qty строки (пересчёт по количеству делает cost-fill)
                    value = effective_rate(conn, rate, batch_qty(rate["scheme"], cl["qty"], 1))
                    unit_price = round(value, 2)
                    # A9: снимок применённой ставки (симметрия price_supplier/price_date)
                    applied_rate, rate_scheme = value, rate["scheme"]
                    rate_date = _now()[:10]
            line_total = round((cl["qty"] or 0) * unit_price, 2)
            conn.execute(
                """INSERT INTO estimate_lines (id, item_id, type, title, qty, unit, unit_price, line_total,
                                               sort_order, material_code, price_supplier, price_date,
                                               work_type_id, master_id, applied_rate, rate_scheme, rate_date, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (line_id, item_id, cl["type"], cl["title"], cl["qty"], cl["unit"], unit_price, line_total, i,
                 cl["material_code"], price_supplier, price_date, cl["work_type_id"], cl["master_id"],
                 applied_rate, rate_scheme, rate_date, _now())
            )
        _recalc_item(conn, item_id)
        # New item from catalog: set initial sale_price = cost × markup
        fresh = conn.execute("SELECT cost_total, markup FROM estimate_items WHERE id = ?", (item_id,)).fetchone()
        conn.execute(
            "UPDATE estimate_items SET sale_price = ? WHERE id = ?",
            (round((fresh["cost_total"] or 0) * (fresh["markup"] or 1.0), 2), item_id)
        )
        conn.commit()

        item = dict(conn.execute("SELECT * FROM estimate_items WHERE id = ?", (item_id,)).fetchone())
        lines = [dict(l) for l in conn.execute(
            "SELECT * FROM estimate_lines WHERE item_id = ? ORDER BY sort_order", (item_id,)
        ).fetchall()]
        item["lines"] = lines
        return item
    finally:
        conn.close()


# ─── Create obligations from approved estimate ───────────────────────────────

_LINE_TYPE_RU = {"material": "Материал", "labor": "Работа", "service": "Услуга", "delivery": "Доставка", "other": "Прочее"}


def _row_get(row, key):
    """Ключ из sqlite3.Row или dict (repoint даёт Row, unapprove — dict без id)."""
    try:
        return row[key]
    except (KeyError, IndexError):
        return None


def _creditor_name_for_line(conn, item, line) -> tuple:
    """(name, description, master_id) обязательства по строке сметы — одна формула на
    генерацию, перенос между версиями (repoint_obligations) и откат (unapprove).

    Исполнитель ищется по `contractor_name` в картотеке (`_find_master`), и найденный
    id ПИШЕТСЯ в `estimate_lines.master_id` (11.09.2026): до этого результат поиска
    выбрасывался, из 493 строк id имела одна, и все обязательства цеплялись к мастеру
    только по точному совпадению имени (`ledger._entries_bulk`, `obligations.coverage`).
    Имя обязательства — каноническое из картотеки, а не вариант из строки
    («Малафеев Эдуард Леонидович» → «Эдуард Малафеев»). Не нашли — имя строки как есть,
    master_id None; approve отдаёт таких в `unmatched_contractors`."""
    master_id = _row_get(line, "master_id") or None
    contractor = _row_get(line, "contractor_name") or ""
    if not master_id and contractor:
        master_id = _find_master(conn, contractor)
        line_id = _row_get(line, "id")
        if master_id and line_id:
            conn.execute("UPDATE estimate_lines SET master_id = ? WHERE id = ? AND master_id IS NULL",
                         (master_id, line_id))
    if master_id:
        m = conn.execute("SELECT name FROM masters WHERE id = ?", (master_id,)).fetchone()
        if m:
            contractor = m["name"]
    type_label = _LINE_TYPE_RU.get(_row_get(line, "type") or "other", "Прочее")
    name = contractor or f"{type_label}: {_row_get(line, 'title') or 'Без названия'}"
    description = f"{_row_get(item, 'title') or ''} — {_row_get(line, 'title') or type_label}".strip(" —")
    return name, description, master_id


def _norm_title(s) -> str:
    return " ".join((s or "").lower().split())


def repoint_obligations(conn, es) -> dict:
    """Перенести обязательства сметы-предшественницы на новую версию (ТЗ 03.09.2026, п.8).

    new-version даёт строкам новые id, дедуп _gen_obligations по estimate_line_id
    не срабатывает, и заказ получал ВТОРОЙ комплект обязательств; при этом
    оплаченная часть старой строки (paid, расход с creditor_id) начислялась в
    лицевом счёте дважды. Просто закрыть старые нельзя по той же причине.

    Совпадение: (позиция, тип строки, название) жадно по порядку, фолбэк —
    (позиция, тип, сумма). Совпало → та же строка creditors едет на новые id
    (total/amount_plan/name/description — от новой строки; paid, tx, связи
    расходов — как были; prev_* помнит, откуда). Не совпало → закрыть
    superseded_estimate. Строки без получателя (has_payee) целями не бывают."""
    from obligations import has_payee, is_placeholder, _close_rows
    sid, oid = es["id"], es["order_id"]
    prev = [r["id"] for r in conn.execute(
        "SELECT id FROM estimate_sets WHERE superseded_by = ? AND order_id = ?", (sid, oid)).fetchall()]
    if not prev:
        return {"moved": 0, "closed": 0}
    holes = ",".join("?" * len(prev))
    old = [dict(r) for r in conn.execute(f"""
        SELECT c.*, ei.title AS item_title, el.type AS line_type, el.title AS line_title,
               el.line_total AS old_line_total
          FROM creditors c
          LEFT JOIN estimate_lines el ON el.id = c.estimate_line_id
          JOIN estimate_items ei ON ei.id = COALESCE(el.item_id, c.estimate_item_id)
         WHERE ei.set_id IN ({holes}) AND c.status IN ('open', 'partial')
           AND (c.kind IS NULL OR c.kind != 'fixed')
         ORDER BY ei.sort_order, el.sort_order""", prev).fetchall()]
    if not old:
        return {"moved": 0, "closed": 0}
    taken = {r["estimate_line_id"] for r in conn.execute(
        "SELECT estimate_line_id FROM creditors WHERE estimate_line_id IS NOT NULL").fetchall()}
    taken_items = {r["estimate_item_id"] for r in conn.execute(
        "SELECT estimate_item_id FROM creditors WHERE estimate_line_id IS NULL AND estimate_item_id IS NOT NULL").fetchall()}
    by_title: dict = {}
    by_sum: dict = {}
    by_item: dict = {}
    for item in conn.execute("SELECT * FROM estimate_items WHERE set_id = ? ORDER BY sort_order", (sid,)).fetchall():
        lines = conn.execute("SELECT * FROM estimate_lines WHERE item_id = ? ORDER BY sort_order", (item["id"],)).fetchall()
        if not lines:
            if item["id"] not in taken_items and not is_placeholder(item["title"]):
                by_item.setdefault(_norm_title(item["title"]), []).append(item)
            continue
        for ln in lines:
            if ln["id"] in taken or not has_payee(ln):
                continue
            t = _norm_title(item["title"])
            by_title.setdefault((t, ln["type"], _norm_title(ln["title"])), []).append((item, ln))
            by_sum.setdefault((t, ln["type"], round(ln["line_total"] or 0, 2)), []).append((item, ln))
    used = set()

    def pop(bucket, key):
        for cand in bucket.get(key, []):
            lid = cand[1]["id"] if isinstance(cand, tuple) else cand["id"]
            if lid not in used:
                used.add(lid)
                return cand
        return None

    moved, closed = 0, 0
    for c in old:
        t = _norm_title(c["item_title"])
        hit = None
        if c["estimate_line_id"]:
            hit = pop(by_title, (t, c["line_type"], _norm_title(c["line_title"]))) \
                or pop(by_sum, (t, c["line_type"], round(c["old_line_total"] or 0, 2)))
            if hit:
                item, ln = hit
                total = _line_obligation_total(item, ln)
                name, description, _mid = _creditor_name_for_line(conn, item, ln)
                new_item, new_line = item["id"], ln["id"]
        else:
            item = pop(by_item, t)
            hit = item
            if hit:
                total = round(item["cost_total"] or 0, 2)
                name, description = c["name"], f"Смета: {es['title'] or es['id']}"
                new_item, new_line = item["id"], None
        if hit:
            conn.execute(
                """UPDATE creditors SET estimate_item_id = ?, estimate_line_id = ?, total = ?, amount_plan = ?,
                          name = ?, description = ?,
                          prev_estimate_item_id = ?, prev_estimate_line_id = ?
                    WHERE id = ?""",
                (new_item, new_line, total, total, name, description,
                 c["estimate_item_id"], c["estimate_line_id"], c["id"]))
            conn.execute("""UPDATE creditors SET status = 'closed', closed_at = datetime('now'),
                                   closed_reason = COALESCE(closed_reason, 'paid_in_full')
                             WHERE id = ? AND COALESCE(total, 0) > 0 AND COALESCE(paid, 0) >= COALESCE(total, 0) - 0.01""",
                         (c["id"],))
            audit(conn, "creditor", c["id"], "update",
                  f"Перенесено на новую версию сметы «{es['title'] or es['id']}»: «{name}» план {(c['total'] or 0):g} → {total:g} ₽",
                  before_row=c)
            moved += 1
        else:
            before = _close_rows(conn, [c["id"]], "superseded_estimate")
            audit(conn, "creditor", c["id"], "close",
                  f"Закрыто: строки нет в новой версии сметы «{es['title'] or es['id']}» — «{c['name']}» {(c['total'] or 0):g} ₽",
                  before_row=before.get(c["id"]))
            closed += 1
    return {"moved": moved, "closed": closed}


def _line_obligation_total(item, line) -> float:
    """Обязательство по строке = сумма строки × количество изделий позиции.
    `line_total` — на одно изделие (себестоимость позиции = Σ строк × quantity,
    см. пересчёт `cost_total`); без множителя Temple (ORD-047, подстолья × 8)
    получил обязательство Малафееву 2 120,97 вместо 16 967,76 (28.09.2026)."""
    return round((line["line_total"] or 0) * (item["quantity"] or 1), 2)


def _find_master(conn, name: str) -> Optional[str]:
    """Мастер по имени: точное совпадение, иначе нормализованное (`_norm_name` —
    регистр, ё, кавычки, пунктуация). Нового мастера НЕ создаёт (11.09.2026): раньше
    approve заводил карточку на любую опечатку в contractor_name — так в вики
    фин-агента появился «Кто-то» с мёртвой привязкой."""
    name = (name or "").strip()
    if not name:
        return None
    row = conn.execute("SELECT id FROM masters WHERE name = ? COLLATE NOCASE", (name,)).fetchone()
    if row:
        return row["id"]
    want = _norm_name(name)
    if not want:
        return None
    hits = [r["id"] for r in conn.execute("SELECT id, name FROM masters").fetchall()
            if _norm_name(r["name"]) == want]
    return hits[0] if len(hits) == 1 else None


def _gen_obligations(conn, es) -> dict:
    """Сгенерировать обязательства по строкам утверждённой сметы. Идемпотентно
    (дедуп по estimate_line_id / estimate_item_id). Переиспользуется автогенерацией
    при approve и ручным эндпоинтом."""
    order_id = es["order_id"]
    # Транзит обязательств по позициям не рождает (решение 05.08.2026, ТЗ фин-агента).
    # Себестоимость транзитного заказа = выплата контрагенту и ведётся расходами
    # (expenses) / привязками zm_links, а позиции сметы там — месяцы обслуживания,
    # а не работы подрядчиков. Оплаченное обязательство становилось ВТОРЫМ источником
    # в _transit_facts, и инвариант «одна оплата = один факт» его не гасил: расходы
    # заведены агрегированно (80 000 за январь+февраль), обязательства помесячно —
    # ни tx_id, ни сумма не совпадают. Так себестоимость ORD-036 стала 430 200
    # вместо 230 200, а чистая ушла в −181 335.
    if (es["payment_type"] or "") == "transit":
        return {"created": 0, "skipped": 0, "reason": "transit"}
    from obligations import has_payee, is_placeholder
    items = conn.execute(
        "SELECT * FROM estimate_items WHERE set_id = ? ORDER BY sort_order", (es["id"],)
    ).fetchall()
    created = 0
    skipped = 0
    skipped_internal = 0   # строки без получателя денег: резерв, наценка (ТЗ 03.09.2026, п.3)
    unmatched = set()      # contractor_name, которого нет в картотеке: обязательство по имени
    for item in items:
        lines = conn.execute(
            "SELECT * FROM estimate_lines WHERE item_id = ? ORDER BY sort_order", (item["id"],)
        ).fetchall()

        if lines:
            for line in lines:
                existing = conn.execute(
                    "SELECT id FROM creditors WHERE estimate_line_id = ?", (line["id"],)
                ).fetchone()
                if existing:
                    skipped += 1
                    continue
                if not has_payee(line):
                    skipped_internal += 1
                    continue
                name, description, master_id = _creditor_name_for_line(conn, item, line)
                if (line["contractor_name"] or "").strip() and not master_id:
                    unmatched.add(line["contractor_name"].strip())
                amount = _line_obligation_total(item, line)
                cid = str(uuid.uuid4())
                conn.execute(
                    """INSERT INTO creditors
                       (id, name, total, paid, description, order_id,
                        estimate_item_id, estimate_line_id, amount_plan, status)
                       VALUES (?, ?, ?, 0, ?, ?, ?, ?, ?, 'open')""",
                    (cid, name, amount, description, order_id, item["id"], line["id"], amount),
                )
                created += 1
        else:
            existing = conn.execute(
                "SELECT id FROM creditors WHERE estimate_item_id = ? AND estimate_line_id IS NULL",
                (item["id"],)
            ).fetchone()
            if existing:
                skipped += 1
                continue
            if is_placeholder(item["title"]):
                # «Позиция 2», «Прочее» — имя-заглушка, а не контрагент (п.9)
                skipped_internal += 1
                continue
            amount = round(item["cost_total"] or 0, 2)
            cid = str(uuid.uuid4())
            conn.execute(
                """INSERT INTO creditors
                   (id, name, total, paid, description, order_id,
                    estimate_item_id, amount_plan, status)
                   VALUES (?, ?, ?, 0, ?, ?, ?, ?, 'open')""",
                (cid, item["title"], amount,
                 f"Смета: {es['title'] or es['id']}", order_id, item["id"], amount),
            )
            created += 1
    return {"created": created, "skipped": skipped, "skipped_internal": skipped_internal,
            "unmatched_contractors": sorted(unmatched)}


@router.post("/sets/{set_id}/create-obligations")
def create_obligations(set_id: str):
    conn = get_production()
    try:
        es = conn.execute("SELECT * FROM estimate_sets WHERE id = ?", (set_id,)).fetchone()
        if not es:
            raise HTTPException(status_code=404, detail="Set not found")
        if es["status"] != "approved":
            raise HTTPException(status_code=400, detail="Set must be approved")
        res = _gen_obligations(conn, es)
        conn.commit()
        return res
    finally:
        conn.close()


@router.delete("/sets/{set_id}/obligations")
def delete_obligations(set_id: str):
    """Снести обязательства сметы. Строка, по которой прошли деньги (paid, покрытие
    расходом или проводкой, ручное начисление), не удаляется никогда — на ней
    держится факт себестоимости и сальдо мастера (тот же 409, что у
    DELETE /creditors/{id}). Закрытые строки не трогаем: они — история."""
    from obligations import coverage, ledger_accruals
    conn = get_production()
    try:
        es = conn.execute("SELECT order_id FROM estimate_sets WHERE id = ?", (set_id,)).fetchone()
        rows = [dict(r) for r in conn.execute(
            """SELECT c.* FROM creditors c
                 JOIN estimate_items ei ON ei.id = c.estimate_item_id
                WHERE ei.set_id = ? AND c.status IN ('open','partial')""", (set_id,)).fetchall()]
        if not rows:
            return {"deleted": 0}
        cov = coverage(conn, [es["order_id"]]) if es and es["order_id"] else {}
        accrued = ledger_accruals(conn, [r["id"] for r in rows])
        money = [r for r in rows if (r["paid"] or 0) > 0.01
                 or cov.get(r["id"], {}).get("covered", 0.0) > 0.01 or r["id"] in accrued]
        if money:
            raise HTTPException(status_code=409, detail={
                "code": "creditor_has_money",
                "items": [{"id": r["id"], "name": r["name"], "paid": round(r["paid"] or 0, 2),
                           "covered": round(cov.get(r["id"], {}).get("covered", 0.0), 2)} for r in money],
                "message": "По части обязательств прошли деньги — закрой их, а не удаляй; ничего не удалено"})
        for r in rows:
            conn.execute("DELETE FROM creditors WHERE id = ?", (r["id"],))
            audit(conn, "creditor", r["id"], "delete",
                  f"Удалено обязательство сметы «{r['name']}» ({(r['total'] or 0):g} ₽)", before_row=r)
        conn.commit()
        return {"deleted": len(rows)}
    finally:
        conn.close()


# ─── Invoice generation ──────────────────────────────────────────────────────

INVOICES_DIR = "/opt/firma/data/invoices"
KP_DIR = "/opt/firma/data/kp"


def _extract_pdf_path(stdout: str):
    """Путь готового PDF из вывода генератора — маркер [SEND_FILE:...].

    Инцидент 03.08.2026: вместо разбора stdout результат искался глобом по
    ахиву фин-агента (/opt/fin-agent/data/invoices) — кнопка каждый раз
    отдавала чужой счёт от 1 июня."""
    import re as _re
    m = _re.search(r"\[SEND_FILE:([^\]]+)\]", stdout or "")
    return m.group(1) if m else None


def _kp_args(set_row, items, *, brand, title, out_path) -> list:
    """Аргументы для генератора КП фин-агента (/opt/ai-os/tools/kp.py create).

    Формат --item: name:qty:ral:material:price — цена клиенту ЗА ШТУКУ
    (kp.py сам умножит), для безнала удержание уже в цене (client_price).
    Двоеточия в названии заменяются на «∶», иначе ломают формат.

    Сумма считается ТЕМ ЖЕ вызовом, что и в счёте (invoice.py::cmd_order):
    client_price с округлением вверх до 100 ₽. Ревью 04.08.2026: здесь стояло
    rounded=False, и КП по той же смете показывало клиенту сумму на десятки
    рублей меньше счёта — расхождение видно только клиенту."""
    if not items:
        raise HTTPException(status_code=400, detail="В смете нет позиций — КП собирать не из чего")
    args = ["create", "--subtitle", (title or "")[:120],
            "--logo", "mera" if (brand or "").lower() in ("mera", "мера") else "pbpb"]
    for it in items:
        qty = it["quantity"] or 1
        client_total = round(client_price(it["sale_price"] or 0,
                                          set_row["payment_type"] or "cash",
                                          set_row["bank_pct"]))
        unit = round(client_total / qty)
        name = (it["title"] or "Позиция").replace(":", "∶")
        args += ["--item", f"{name}:{qty}:::{unit}"]
    args += ["--output", out_path]
    return args


@router.post("/sets/{set_id}/invoice")
def generate_invoice(set_id: str):
    conn = get_production()
    try:
        es = conn.execute("SELECT * FROM estimate_sets WHERE id = ?", (set_id,)).fetchone()
        if not es:
            raise HTTPException(status_code=404, detail="Set not found")
        order = conn.execute("SELECT number FROM orders WHERE id = ?", (es["order_id"],)).fetchone()
        if not order:
            raise HTTPException(status_code=404, detail="Order not found")
        order_number = order["number"]
    finally:
        conn.close()

    try:
        result = subprocess.run(
            ["python3", "/opt/firma/backend/invoice.py", "order", order_number, "--set-id", set_id],
            capture_output=True, text=True, timeout=30
        )
        if result.returncode != 0:
            raise HTTPException(status_code=500, detail=result.stderr or "Invoice generation failed")
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=500, detail="Invoice generation timed out")

    # Путь результата — из stdout генератора (маркер [SEND_FILE:...]).
    # Фолбэк — glob по СВОЕМУ каталогу и ТОЛЬКО по этому заказу: глоб по всему
    # архиву отдавал чужой счёт (инцидент 03.08.2026).
    pdf = _extract_pdf_path(result.stdout)
    if not pdf or not os.path.exists(pdf):
        files = sorted(glob.glob(f"{INVOICES_DIR}/invoice_{order_number}_*.pdf"),
                       key=os.path.getmtime, reverse=True)
        pdf = files[0] if files else None
    if not pdf:
        raise HTTPException(status_code=500,
                            detail=f"PDF не найден после генерации: {(result.stderr or result.stdout or '')[:300]}")

    return FileResponse(
        pdf,
        media_type="application/pdf",
        filename=f"invoice-{order_number}.pdf",
    )


@router.post("/sets/{set_id}/kp")
def generate_kp(set_id: str):
    """КП по смете — генератором фин-агента (/opt/ai-os/tools/kp.py): шаблон
    один на систему, его правки у фин-агента подхватываются автоматически."""
    conn = get_production()
    try:
        es = conn.execute("SELECT * FROM estimate_sets WHERE id = ?", (set_id,)).fetchone()
        if not es:
            raise HTTPException(status_code=404, detail="Set not found")
        order = conn.execute("SELECT number, title, brand FROM orders WHERE id = ?", (es["order_id"],)).fetchone()
        if not order:
            raise HTTPException(status_code=404, detail="Order not found")
        items = conn.execute(
            "SELECT title, quantity, sale_price FROM estimate_items WHERE set_id = ? ORDER BY sort_order",
            (set_id,)).fetchall()
    finally:
        conn.close()

    os.makedirs(KP_DIR, exist_ok=True)
    out_path = f"{KP_DIR}/kp_{order['number']}_{set_id[:8]}.pdf"
    args = _kp_args(es, [dict(i) for i in items],
                    brand=order["brand"], title=order["title"], out_path=out_path)
    # Имя файла детерминированное: КП от прошлого запуска замаскирует провал
    # генератора (маркера пути, как у счёта, kp.py не печатает). Сносим ДО вызова —
    # тогда «файл есть» значит «его создал этот запуск».
    if os.path.exists(out_path):
        os.remove(out_path)
    try:
        result = subprocess.run(["python3", "/opt/ai-os/tools/kp.py"] + args,
                                capture_output=True, text=True, timeout=60)
        if result.returncode != 0:
            raise HTTPException(status_code=500,
                                detail=f"Генерация КП упала: {(result.stderr or result.stdout or '')[:300]}")
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=500, detail="Генерация КП: таймаут")
    if not os.path.exists(out_path):
        raise HTTPException(status_code=500,
                            detail=f"КП не найдено после генерации: {(result.stdout or '')[:300]}")
    return FileResponse(out_path, media_type="application/pdf",
                        filename=f"kp-{order['number']}.pdf")

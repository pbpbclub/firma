"""Подтверждённая фактическая сдача заказа или этапа — источник события для YOS (решение Юры 28.12.2026).

Таблицу handover_events читает `/opt/ai-os/tools/handover_watch.py` (mode=ro, раз в 5 минут) и шлёт Уоррену одно
поручение на пару заказ+этап. Контракт — письмо YOS f94ebf4a2126; менять поля только вместе с приёмником.

🔒 Событие рождает ТОЛЬКО POST с датой и подтверждением. Оплата, смена статуса заказа и settled_at сюда не пишут,
истории задним числом нет. Роутер пишет лишь в handover_events и audit_log: ни документов, ни денег."""
import re
import uuid
from datetime import date, datetime
from typing import Literal, Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from audit import audit, current_actor, current_on_behalf
from auth import get_current_user
from db import get_production
from routers.closing_docs import _actor
from routers.orders import _resolve_order

router = APIRouter(dependencies=[Depends(_actor)])

START = date(2026, 12, 28)      # раньше решения Юры не принимаем: приёмник YOS такие всё равно отклонит
WHOLE = "order"
SOURCES = {"signed_act": "подписанный акт", "customer_message": "сообщение клиента", "yura": "Юра",
           "accountant": "бухгалтер", "other": "другое"}


class HandoverIn(BaseModel):
    order_id: str                               # id или номер ORD-NNN
    handed_over_on: date
    confirm_source: Literal["signed_act", "customer_message", "yura", "accountant", "other"]
    confirm_ref: str                            # номер акта, ссылка, цитата
    stage_key: str = WHOLE                      # 'order' — заказ целиком
    stage_title: Optional[str] = None


class RevokeIn(BaseModel):
    reason: str


def _refuse(status, code, message, **extra):
    raise HTTPException(status, detail={"code": code, "message": message, **extra})


def _text(value, limit=500):
    return " ".join(str(value or "").split())[:limit]


def _norm(title):
    return re.sub(r"[^a-zа-я0-9]+", "", _text(title).lower().replace("ё", "е"))


def _event(conn, event_id):
    r = conn.execute("""SELECT e.*, o.number AS order_number, o.title AS order_title
                          FROM handover_events e LEFT JOIN orders o ON o.id = e.order_id WHERE e.id = ?""",
                     (event_id,)).fetchone()
    return dict(r) if r else None


def _writer(user: dict = Depends(get_current_user)):
    if user.get("role") in ("agent", "viewer"):
        _refuse(403, "not_allowed", "Этой учётке нельзя подтверждать сдачу заказа.")
    return user


@router.get("")
def list_handovers(order_id: Optional[str] = None, include_revoked: bool = False):
    conn = get_production()
    try:
        where, args = [], []
        if order_id:
            where.append("e.order_id = ?")
            args.append(_resolve_order(conn, order_id))
        if not include_revoked:
            where.append("e.revoked_at IS NULL")
        rows = conn.execute(f"""SELECT e.*, o.number AS order_number, o.title AS order_title
                                  FROM handover_events e LEFT JOIN orders o ON o.id = e.order_id
                                 {'WHERE ' + ' AND '.join(where) if where else ''}
                                 ORDER BY e.created_at DESC, e.id LIMIT 500""", args).fetchall()
        return {"items": [dict(r) for r in rows], "count": len(rows)}
    finally:
        conn.close()


@router.post("")
def confirm_handover(body: HandoverIn, user: dict = Depends(_writer)):
    """Записать подтверждённую сдачу. Повтор по тому же этапу возвращает прежнее событие (created=false)."""
    ref, title, key = _text(body.confirm_ref), _text(body.stage_title, 200) or None, body.stage_key.strip().lower()
    if len(re.findall(r"\w", ref)) < 3:
        _refuse(400, "confirmation_required", "Нужно подтверждение сдачи: номер акта, ссылка или цитата. "
                                              "Оплата и статус заказа сдачу не подтверждают.")
    if not re.fullmatch(r"[a-z0-9][a-z0-9_.:-]{0,63}", key):
        _refuse(400, "bad_stage_key", "stage_key — латиница, цифры и _ . : - (до 64 знаков); заказ целиком — order.")
    if key == WHOLE:
        title = None
    elif not title:
        _refuse(400, "stage_title_required", "Для этапа нужно название: что именно сдано.")
    if body.handed_over_on > datetime.now(ZoneInfo("Asia/Tbilisi")).date():
        _refuse(400, "date_in_future", "Дата сдачи в будущем: событие — это уже состоявшаяся сдача.")
    if body.handed_over_on < START:
        _refuse(400, "before_start", f"Сдачи раньше {START:%d.%m.%Y} сюда не вносятся: по истории запуска нет.")
    conn = get_production()
    try:
        conn.execute("BEGIN IMMEDIATE")
        oid = _resolve_order(conn, body.order_id)
        order = conn.execute("SELECT number, status FROM orders WHERE id = ?", (oid,)).fetchone()
        live = [dict(r) for r in conn.execute(
            "SELECT * FROM handover_events WHERE order_id = ? AND revoked_at IS NULL", (oid,))]
        same = next((e for e in live if e["stage_key"] == key), None)
        if same:
            new = {"handed_over_on": body.handed_over_on.isoformat(), "stage_title": title,
                   "confirm_source": body.confirm_source, "confirm_ref": ref}
            return {"created": False, "event": _event(conn, same["id"]),
                    "differs": [k for k, v in new.items() if v != same[k]]}
        if order["status"] == "cancelled":
            _refuse(409, "order_cancelled", "Заказ отменён: сдачи по нему быть не может.")
        whole = next((e for e in live if e["stage_key"] == WHOLE), None)
        if whole:
            _refuse(409, "order_already_handed_over", "Заказ уже сдан целиком, отдельный этап не добавляется.",
                    event_id=whole["id"])
        twin = next((e for e in live if title and _norm(e["stage_title"]) == _norm(title)), None)
        if twin:
            _refuse(409, "similar_stage", f"Этап с таким названием уже сдан под ключом {twin['stage_key']}.",
                    event_id=twin["id"], stage_key=twin["stage_key"])
        who = current_actor.get() or user["email"]
        if current_on_behalf.get():
            who += f" · по просьбе: {current_on_behalf.get()}"
        eid = str(uuid.uuid4())
        conn.execute("""INSERT INTO handover_events (id, order_id, stage_key, stage_title, handed_over_on,
                                                     confirm_source, confirm_ref, confirmed_by)
                        VALUES (?,?,?,?,?,?,?,?)""",
                     (eid, oid, key, title, body.handed_over_on.isoformat(), body.confirm_source, ref, who))
        audit(conn, "handover", eid, "create",
              f"Подтверждена сдача: {title or 'заказ целиком'}, {body.handed_over_on:%d.%m.%Y} "
              f"({SOURCES[body.confirm_source]}: {ref[:120]})")
        conn.commit()
        return {"created": True, "event": _event(conn, eid), "differs": []}
    finally:
        conn.close()


@router.post("/{event_id}/revoke")
def revoke_handover(event_id: str, body: RevokeIn, user: dict = Depends(_writer)):
    """Отозвать ошибочную запись. Строка остаётся; уже отправленное Уоррену поручение отзыв не отменяет."""
    reason = _text(body.reason)
    if len(re.findall(r"\w", reason)) < 3:
        _refuse(400, "reason_required", "Напиши, почему запись о сдаче отзывается.")
    conn = get_production()
    try:
        conn.execute("BEGIN IMMEDIATE")
        before = conn.execute("SELECT * FROM handover_events WHERE id = ?", (event_id,)).fetchone()
        if not before:
            _refuse(404, "not_found", "Такого события сдачи нет.")
        if before["revoked_at"]:
            return {"revoked": False, "event": _event(conn, event_id)}
        conn.execute("UPDATE handover_events SET revoked_at = datetime('now'), revoke_reason = ? WHERE id = ?",
                     (reason, event_id))
        audit(conn, "handover", event_id, "status",
              f"Отозвана запись о сдаче: {before['stage_title'] or 'заказ целиком'} — {reason[:200]}", before_row=before)
        conn.commit()
        return {"revoked": True, "event": _event(conn, event_id)}
    finally:
        conn.close()

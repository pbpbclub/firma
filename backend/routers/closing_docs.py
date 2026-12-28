"""«УПД и акты» — реестр закрывающих документов (поручение Юры 23.12.2026 через Баффета).

🔒 Документ — факт бумаги. Роутер пишет ТОЛЬКО в closing_doc* и audit_log: ни заказ, ни цена,
ни оплата, ни долг, ни статус, ни расход отсюда не меняются, в выручку документы не входят.

Жизнь документа: `draft` (наш черновик) → `issued` (выпущен: номер занят, PDF в архиве);
`registered` — чужой или старый документ, внесённый импортом; `void` — аннулирован, обратимо.
Действующий = issued|registered без более позднего исправления той же цепочки (`root_id`).
УКД (`ukd`) — отдельная запись с дельтой суммы (бывает отрицательной).

Каждая правка сверяет `expected_version` (row_version) — чужое изменение не затирается;
прежние значения — снимком в audit_log (`closing_doc`), он же история документа.
"""
import hashlib
import json
import logging
import os
import re
import sqlite3
import stat
import uuid
from datetime import date
from pathlib import Path
from typing import List, Literal, Optional

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, ConfigDict, Field

import textsearch
from audit import audit, current_actor
from auth import get_current_user
from closing_pdf import payment_docs_text, render_pdf
from closing_xml import MAX_XML, parse_upd
from db import CLOSING_ROOT, get_finance, get_production
from routers.dossiers import resolve_order, safe_filename
from routers.media import file_auth
from requisites import SUPPLIER

log = logging.getLogger(__name__)


async def _actor(user: dict = Depends(get_current_user), x_firma_client: Optional[str] = Header(None)):
    """К учётке — имя агента за MCP (yos, warren): у них один токен на всех."""
    if x_firma_client and re.fullmatch(r"[a-z0-9_-]{1,24}", x_firma_client):
        current_actor.set(f"{user['email']} · {x_firma_client}")


files_router = APIRouter()                          # файлы — под ?token= (file_auth)
router = APIRouter(dependencies=[Depends(_actor)])  # всё остальное — под JWT

EPS = 0.01
MAX_FILE = 30 * 1024 * 1024
FILE_EXT = {"pdf", "xml", "xlsx", "xls", "docx", "doc", "png", "jpg", "jpeg", "zip", "sig", "p7s"}
INLINE = {"pdf": "application/pdf", "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg"}
# Откуда можно подшить файл, уже лежащий на сервере (акты и счета фин-агента)
SERVER_ROOTS = (Path("/opt/fin-agent/data/uploads"), Path("/opt/fin-agent/data/invoices"))
# Куда выгружается выпущенный PDF по просьбе агента: имя клиента MCP → (корень, подкаталог). Пути — только здесь
EXPORT_DIRS = {"warren": ("/opt/warren-agent", "workspace/work/upd-private")}
KIND = {"upd": "УПД", "act": "Акт", "ukd": "УКД"}
EDO = ("unknown", "none", "sent", "delivered", "signed", "rejected", "annulled")
LIVE = "('issued','registered')"
EFFECTIVE = (f"d.status IN {LIVE} AND NOT EXISTS (SELECT 1 FROM closing_docs n WHERE n.root_id = d.root_id "
             f"AND n.kind = d.kind AND n.revision > d.revision AND n.status IN {LIVE})")
_LOOKALIKE = str.maketrans("abcehkmoptxy", "авсенкмортху")

Kind = Literal["upd", "act", "ukd"]
Direction = Literal["out", "in"]
Edo = Literal["unknown", "none", "sent", "delivered", "signed", "rejected", "annulled"]
_strict = ConfigDict(extra="forbid", allow_inf_nan=False)


class Party(BaseModel):
    model_config = _strict
    name: Optional[str] = Field(None, max_length=500)
    inn: Optional[str] = Field(None, max_length=12)
    kpp: Optional[str] = Field(None, max_length=9)
    address: Optional[str] = Field(None, max_length=500)


class LineIn(BaseModel):
    model_config = _strict
    title: str = Field(min_length=1, max_length=2000)
    qty: Optional[float] = None
    unit: Optional[str] = Field(None, max_length=30)
    price: Optional[float] = None
    amount: Optional[float] = None      # пусто — qty × price
    vat_rate: Optional[str] = Field(None, max_length=30)
    vat_amount: float = 0


class LinkIn(BaseModel):
    model_config = _strict
    order: str = Field(min_length=1, max_length=200)
    amount: Optional[float] = None      # пусто — весь нераспределённый остаток документа
    note: Optional[str] = Field(None, max_length=500)


class DocIn(BaseModel):
    """Существующий документ для реестра (импорт / привязка акта)."""
    model_config = _strict
    direction: Direction = "out"
    kind: Kind
    upd_function: Optional[Literal["1", "2"]] = None
    external_id: Optional[str] = Field(None, max_length=300)
    number: str = Field(min_length=1, max_length=60)
    doc_date: date
    revision: int = Field(0, ge=0, le=99)
    revision_date: Optional[date] = None
    corrects_id: Optional[str] = None   # УКД: id исправляемого документа
    seller: Party = Party()
    buyer: Party = Party()
    basis: Optional[str] = Field(None, max_length=1000)
    lines: List[LineIn] = Field(default=[], max_length=500)
    total: Optional[float] = None
    vat_total: Optional[float] = None
    edo_status: Edo = "unknown"
    notes: Optional[str] = Field(None, max_length=2000)
    links: List[LinkIn] = Field(default=[], max_length=50)
    file_sha256: Optional[str] = Field(None, pattern=r"^[a-f0-9]{64}$")


class ImportIn(BaseModel):
    model_config = _strict
    source: str = Field(pattern=r"^[a-z0-9_-]{2,30}$")   # sbis, 1c, diadoc, paper, fin-agent…
    docs: List[DocIn] = Field(min_length=1, max_length=100)
    preview_key: Optional[str] = None


class PaymentDocIn(BaseModel):
    """Платёжное поручение для строки (5) УПД."""
    model_config = _strict
    number: str = Field(min_length=1, max_length=30)
    date: date


class DraftIn(BaseModel):
    model_config = _strict
    kind: Literal["upd", "act"]
    links: List[LinkIn] = Field(min_length=1, max_length=50)
    number: Optional[str] = Field(None, max_length=60)
    doc_date: Optional[date] = None
    buyer: Optional[Party] = None       # пусто — клиент заказа
    basis: Optional[str] = Field(None, max_length=1000)
    payment_docs: Optional[List[PaymentDocIn]] = Field(None, max_length=20)   # строка (5) УПД
    lines: Optional[List[LineIn]] = Field(None, max_length=500)   # пусто — активная смета заказов
    notes: Optional[str] = Field(None, max_length=2000)


class PatchIn(BaseModel):
    model_config = _strict
    expected_version: int
    kind: Optional[Kind] = None
    direction: Optional[Direction] = None
    number: Optional[str] = Field(None, max_length=60)
    doc_date: Optional[date] = None
    external_id: Optional[str] = Field(None, max_length=300)
    seller: Optional[Party] = None
    buyer: Optional[Party] = None
    basis: Optional[str] = Field(None, max_length=1000)
    payment_docs: Optional[List[PaymentDocIn]] = Field(None, max_length=20)   # строка (5); [] — очистить
    lines: Optional[List[LineIn]] = Field(None, max_length=500)
    total: Optional[float] = None
    vat_total: Optional[float] = None
    edo_status: Optional[Edo] = None
    edo_note: Optional[str] = Field(None, max_length=500)
    notes: Optional[str] = Field(None, max_length=2000)


class VersionIn(BaseModel):
    model_config = _strict
    expected_version: int


class ReasonIn(VersionIn):
    reason: str = Field(min_length=3, max_length=500)


class LinkAdd(LinkIn):
    expected_version: int


class RevisionIn(VersionIn):
    revision_date: Optional[date] = None


class IssueIn(VersionIn):
    number: str = Field(min_length=1, max_length=60)
    doc_date: date
    allow_over_coverage: bool = False   # закрыть заказ больше его цены — только явно
    preview_key: Optional[str] = None


class ServerFileIn(VersionIn):
    path: str = Field(min_length=1, max_length=500)
    role: Literal["original", "signed", "other"] = "original"


class AckIn(BaseModel):
    model_config = _strict
    issue_key: str = Field(max_length=200)
    signature: str = Field(max_length=64)
    reason: str = Field(min_length=3, max_length=500)


# ─── мелочи ───────────────────────────────────────────────────────────────────

def _fail(status: int, code: str, message: str, **extra):
    raise HTTPException(status, {"code": code, "message": message, **extra})


def _hash(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


def _r(v) -> float:
    return round(float(v or 0), 2)


def _rub(v) -> str:
    return f"{_r(v):,.2f}".replace(",", " ").replace(".00", "") + " ₽"


def _clean(s) -> Optional[str]:
    return re.sub(r"\s+", " ", str(s)).strip() or None if s is not None else None


def number_key(s) -> Optional[str]:
    """«№ 038-H/26» = «38-н/26»: регистр, пробелы, ведущие нули, латиница-двойник."""
    s = re.sub(r"[\s№#]+", "", str(s or "")).casefold().translate(_LOOKALIKE)
    return re.sub(r"(?<!\d)0+(?=\d)", "", s) or None


def inn_ok(inn: Optional[str]) -> bool:
    if not inn or not re.fullmatch(r"\d{10}|\d{12}", inn):
        return False
    d = [int(c) for c in inn]
    ctl = lambda k: sum(a * b for a, b in zip(k, d)) % 11 % 10   # noqa: E731
    if len(d) == 10:
        return ctl((2, 4, 10, 3, 5, 9, 4, 6, 8)) == d[9]
    return ctl((7, 2, 4, 10, 3, 5, 9, 4, 6, 8)) == d[10] and ctl((3, 7, 2, 4, 10, 3, 5, 9, 4, 6, 8)) == d[11]


def _me() -> dict:
    return SUPPLIER


def _open(write=False):
    conn = get_production()
    textsearch.install(conn)
    if write:
        conn.execute("BEGIN IMMEDIATE")
    return conn


def _party(p: Optional[Party], side: str) -> dict:
    p = p or Party()
    digits = lambda v: re.sub(r"\s", "", v) or None if v else None   # noqa: E731
    return {f"{side}_name": _clean(p.name), f"{side}_inn": digits(p.inn),
            f"{side}_kpp": digits(p.kpp), f"{side}_address": _clean(p.address)}


def _lines(lines: List[LineIn]) -> List[dict]:
    out = []
    for n, x in enumerate(lines, 1):
        amount = x.amount
        if amount is None:
            if x.qty is None or x.price is None:
                _fail(400, "line_without_amount", f"строка {n}: нужна сумма либо количество и цена")
            amount = x.qty * x.price
        out.append({"n": n, "title": _clean(x.title) or "—", "qty": x.qty, "unit": _clean(x.unit),
                    "price": x.price, "amount": _r(amount), "vat_rate": _clean(x.vat_rate),
                    "vat_amount": _r(x.vat_amount)})
    return out


def _seller_key(d: dict) -> str:
    return d.get("seller_inn") or textsearch.norm(d.get("seller_name")) or "?"


_HASHED = ("direction", "kind", "number_key", "doc_date", "revision", "seller_key", "buyer_inn", "total", "vat_total")


def _payload_hash(d: dict, lines: List[dict]) -> str:
    return _hash([[d.get(k) for k in _HASHED],
                  [[x["title"], x["qty"], x["price"], x["amount"]] for x in lines]])


def _row(conn, doc_id: str) -> dict:
    r = conn.execute("SELECT * FROM closing_docs WHERE id = ?", (doc_id,)).fetchone()
    if not r:
        raise HTTPException(404, "документ не найден")
    return dict(r)


def _checked(conn, doc_id: str, expected: int) -> dict:
    d = _row(conn, doc_id)
    if d["row_version"] != expected:
        _fail(409, "doc_changed", f"документ уже изменили (версия записи {d['row_version']}, а не {expected}) — "
              "перечитай его и повтори", current_version=d["row_version"])
    return d


def _lines_of(conn, doc_id: str) -> List[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT n, title, qty, unit, price, amount, vat_rate, vat_amount FROM closing_doc_lines "
        "WHERE doc_id = ? ORDER BY n", (doc_id,))]


def _links_of(conn, doc_id: str, removed=False) -> List[dict]:
    rows = conn.execute(
        "SELECT l.*, o.number AS order_number, o.title AS order_title FROM closing_doc_links l "
        "LEFT JOIN orders o ON o.id = l.order_id WHERE l.doc_id = ?"
        + ("" if removed else " AND l.removed_at IS NULL") + " ORDER BY l.created_at, l.rowid", (doc_id,))
    return [dict(r) for r in rows]


def _snapshot(conn, d: dict) -> dict:
    """Полное прежнее состояние — в журнал."""
    return {**d, "lines": _lines_of(conn, d["id"]), "links": [
        {k: x[k] for k in ("id", "order_id", "order_number", "amount", "note")} for x in _links_of(conn, d["id"])]}


def _name(d: dict) -> str:
    s = f"{KIND[d['kind']]} № {d['number'] or 'б/н'}"
    if d.get("doc_date"):
        s += f" от {d['doc_date'][8:10]}.{d['doc_date'][5:7]}.{d['doc_date'][:4]}"
    return s + (f" (испр. {d['revision']})" if d.get("revision") else "")


def _touch(conn, doc_id: str):
    conn.execute("UPDATE closing_docs SET row_version = row_version + 1, updated_at = datetime('now') "
                 "WHERE id = ?", (doc_id,))


def _payment_docs(docs: Optional[List[PaymentDocIn]], kind: str) -> Optional[str]:
    """Реквизиты строки (5) — только те, что есть в выписке: приход с этим номером и датой. JSON или None."""
    if not docs:
        return None
    if kind != "upd":
        _fail(400, "payment_docs_upd_only", "платёжное поручение (строка 5) указывается только в УПД")
    out = []
    try:
        fin = get_finance()
        try:
            for x in docs:
                num, day = x.number.strip(), x.date.isoformat()
                dates = [r[0][:10] for r in fin.execute(
                    "SELECT DISTINCT date FROM transactions WHERE direction = 'in' AND TRIM(doc_num) = ? ORDER BY date DESC", (num,))]
                if day not in dates:
                    _fail(400, "payment_doc_not_found", f"в выписке нет поступления по п/п № {num} от {day}"
                          + (f"; с этим номером есть: {', '.join(dates[:5])}" if dates else "") + " — проверь номер и дату")
                if {"number": num, "date": day} not in out:
                    out.append({"number": num, "date": day})
        finally:
            fin.close()
    except sqlite3.Error:
        log.exception("closing docs: выписка недоступна")
        _fail(503, "statement_unavailable", "выписка банка недоступна — номер п/п проверить нечем, повтори позже")
    return json.dumps(out, ensure_ascii=False)


def _order_payment_docs(conn, order_ids: List[str]) -> List[dict]:
    """П/п из выписки, разнесённые на заказы, — подсказка; в документ сами не попадают."""
    ids = [str(r[0]) for o in order_ids for r in conn.execute(
        "SELECT bank_tx_id FROM payments WHERE order_id = ? AND bank_tx_id IS NOT NULL", (o,))]
    if not ids:
        return []
    try:
        fin = get_finance()
        try:
            return [{"number": r[0].strip(), "date": r[1][:10]} for r in fin.execute(
                "SELECT DISTINCT doc_num, date FROM transactions WHERE direction = 'in' AND TRIM(COALESCE(doc_num,'')) <> '' "
                f"AND CAST(id AS TEXT) IN ({','.join('?' * len(ids))}) ORDER BY date", ids)]
        finally:
            fin.close()
    except sqlite3.Error:
        return []


def _payment_docs_warnings(conn, d: dict, order_ids: List[str]) -> List[str]:
    if d["kind"] != "upd":
        return []
    known = _order_payment_docs(conn, order_ids)
    if not d["payment_docs"]:
        return ["строка (5) пустая, в PDF будет прочерк" + (
            f"; по заказу в выписке п/п № {payment_docs_text(known)} — передай нужные в payment_docs" if known else "")]
    alien = [x for x in json.loads(d["payment_docs"]) if x not in known]
    return [f"строка (5): п/п № {payment_docs_text(alien)} есть в выписке, но не разнесено на заказ документа"] if alien else []


def _write_lines(conn, doc_id: str, lines: List[dict]):
    conn.execute("DELETE FROM closing_doc_lines WHERE doc_id = ?", (doc_id,))
    conn.executemany(
        "INSERT INTO closing_doc_lines (id, doc_id, n, title, qty, unit, price, amount, vat_rate, vat_amount) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        [(str(uuid.uuid4()), doc_id, x["n"], x["title"], x["qty"], x["unit"], x["price"], x["amount"],
          x["vat_rate"], x["vat_amount"]) for x in lines])


def _insert(conn, d: dict, lines: List[dict]) -> str:
    did = str(uuid.uuid4())
    d = {**d, "id": did, "root_id": d.get("root_id") or did, "seller_key": _seller_key(d),
         "number_key": number_key(d.get("number")), "created_by": current_actor.get()}
    d["payload_hash"] = _payload_hash(d, lines)
    cols = list(d)
    conn.execute(f"INSERT INTO closing_docs ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                 [d[c] for c in cols])
    _write_lines(conn, did, lines)
    return did


def _resolve_links(conn, links: List[LinkIn], total: float, need_amount=False) -> List[dict]:
    """Доли по заказам: сумма не больше документа, один заказ — одна доля."""
    out, rest, seen = [], _r(total), set()
    if sum(x.amount is None for x in links) > 1:
        _fail(400, "link_amount_required", "без суммы можно указать долю только одного заказа — "
              "остальным назови сумму")
    for x in sorted(links, key=lambda x: x.amount is None):
        o = resolve_order(conn, x.order)
        if not o:
            _fail(404, "order_not_found", f"заказ «{x.order}» не найден")
        if o["id"] in seen:
            _fail(400, "order_twice", f"{o['number']} указан дважды — сложи доли в одну")
        seen.add(o["id"])
        amount = rest if x.amount is None else _r(x.amount)
        rest = _r(rest - amount)
        out.append({"order_id": o["id"], "order_number": o["number"], "amount": amount, "note": _clean(x.note)})
    _check_shares(total, [x["amount"] for x in out])
    return out


def _check_shares(total: float, amounts: List[float]):
    sign = -1 if total < 0 else 1
    if any(a * sign <= 0 for a in amounts):
        _fail(400, "bad_share", "доля заказа должна быть больше нуля (у УКД на уменьшение — отрицательной); "
              "возможно, документ уже распределён полностью")
    if sum(amounts) * sign > total * sign + EPS:
        _fail(409, "over_linked", f"доли по заказам ({_rub(sum(amounts))}) больше суммы документа ({_rub(total)})")


def _write_links(conn, doc_id: str, links: List[dict]):
    for x in links:
        conn.execute("INSERT INTO closing_doc_links (id, doc_id, order_id, amount, note, created_by) "
                     "VALUES (?,?,?,?,?,?)",
                     (str(uuid.uuid4()), doc_id, x["order_id"], x["amount"], x["note"], current_actor.get()))


# ─── дубли ────────────────────────────────────────────────────────────────────

def _same_number(conn, d: dict, exclude: Optional[str] = None) -> Optional[dict]:
    """Документ с тем же номером, видом, продавцом, годом и исправлением. Номер
    аннулированного ВЫПУЩЕННОГО документа остаётся занятым: бумага могла уйти."""
    r = conn.execute(
        f"""SELECT * FROM closing_docs WHERE direction = ? AND kind = ? AND seller_key = ? AND number_key = ?
              AND substr(doc_date,1,4) = ? AND revision = ? AND id IS NOT ?
              AND (status IN {LIVE} OR (status = 'void' AND issued_at IS NOT NULL))
            ORDER BY status = 'void' LIMIT 1""",
        (d["direction"], d["kind"], _seller_key(d), number_key(d.get("number")),
         (d.get("doc_date") or "")[:4], d.get("revision") or 0, exclude)).fetchone()
    return dict(r) if r else None


def _chain_root(conn, d: dict) -> Optional[str]:
    """Цепочка исправлений: тот же номер/продавец/год, любое исправление."""
    r = conn.execute(
        f"""SELECT root_id FROM closing_docs WHERE direction = ? AND kind = ? AND seller_key = ?
              AND number_key = ? AND substr(doc_date,1,4) = ? AND status IN {LIVE}
            ORDER BY revision LIMIT 1""",
        (d["direction"], d["kind"], _seller_key(d), number_key(d["number"]), d["doc_date"][:4])).fetchone()
    return r[0] if r else None


def _normalize(x: DocIn, source: str) -> tuple:
    lines = _lines(x.lines)
    lsum = _r(sum(i["amount"] for i in lines))
    total = _r(x.total) if x.total is not None else lsum
    d = {"direction": x.direction, "kind": x.kind, "upd_function": x.upd_function if x.kind == "upd" else None,
         "status": "registered", "edo_status": x.edo_status, "source": source, "external_id": _clean(x.external_id),
         "number": _clean(x.number), "doc_date": x.doc_date.isoformat(), "revision": x.revision,
         "revision_date": x.revision_date.isoformat() if x.revision_date else None, "corrects_id": x.corrects_id,
         **_party(x.seller, "seller"), **_party(x.buyer, "buyer"), "basis": _clean(x.basis), "total": total,
         "vat_total": _r(x.vat_total) if x.vat_total is not None else _r(sum(i["vat_amount"] for i in lines)),
         "notes": _clean(x.notes)}
    me = _me()
    if x.direction == "out" and not d["seller_inn"] and not d["seller_name"]:
        d.update(seller_name=me["name"], seller_inn=me["inn"], seller_address=me["address"])
    if x.direction == "in" and not d["buyer_inn"] and not d["buyer_name"]:
        d.update(buyer_name=me["name"], buyer_inn=me["inn"], buyer_address=me["address"])
    d["seller_key"], d["number_key"] = _seller_key(d), number_key(d["number"])
    return d, lines


def _doc_problems(d: dict, lines: List[dict]) -> tuple:
    errors, warnings = [], []
    ours, other = ("seller", "buyer") if d["direction"] == "out" else ("buyer", "seller")
    if d[f"{ours}_inn"] != _me()["inn"]:
        errors.append(f"ИНН {'продавца' if ours == 'seller' else 'покупателя'} не наш ({d[f'{ours}_inn'] or 'пусто'}): "
                      "проверь направление документа (out — выставили мы, in — нам)")
    if not d["number_key"]:
        errors.append("пустой номер")
    if not d[f"{other}_name"] and not d[f"{other}_inn"]:
        errors.append("не указан контрагент")
    if d[f"{other}_inn"] and not inn_ok(d[f"{other}_inn"]):
        warnings.append(f"ИНН контрагента {d[f'{other}_inn']} не проходит контрольную сумму")
    if not d[f"{other}_inn"]:
        warnings.append("у контрагента нет ИНН")
    if d["kind"] != "ukd" and d["total"] <= 0:
        errors.append("сумма документа должна быть больше нуля")
    if d["kind"] == "ukd" and not d["total"]:
        errors.append("у УКД нужна сумма изменения (со знаком)")
    if d["revision"] and not d["revision_date"]:
        warnings.append("у исправления нет даты")
    if not lines:
        warnings.append("нет строк")
    elif abs(sum(x["amount"] for x in lines) - d["total"]) > EPS:
        warnings.append(f"сумма строк {_rub(sum(x['amount'] for x in lines))} не равна итогу {_rub(d['total'])}")
    if d["doc_date"] > date.today().isoformat():
        warnings.append("дата документа в будущем")
    return errors, warnings


def _suggest_orders(conn, d: dict) -> List[dict]:
    """Подсказка, не привязка: номер заказа в основании, иначе заказы клиента с этим ИНН."""
    out = {}
    for n in re.findall(r"(?:ORD|ОРД)-?(\d{1,4})", (d["basis"] or "") + " " + (d["notes"] or ""), re.I):
        o = resolve_order(conn, f"ORD-{int(n):03d}")
        if o:
            out[o["id"]] = {**o, "why": "номер в основании"}
    if not out and d["direction"] == "out" and d["buyer_inn"]:
        for r in conn.execute(
                "SELECT o.id, o.number, o.title FROM orders o JOIN customers c ON c.id = o.customer_id "
                "WHERE c.inn = ? AND o.status <> 'cancelled' ORDER BY o.created_at DESC LIMIT 8", (d["buyer_inn"],)):
            out[r["id"]] = {**dict(r), "why": "ИНН клиента"}
    return list(out.values())


def _classify(conn, d: dict, lines: List[dict], file_sha: Optional[str]) -> dict:
    """new | duplicate | conflict. duplicate — уже в реестре, пропускается; conflict — разбирать руками."""
    ph = _payload_hash(d, lines)

    def hit(r, code, msg):
        same = r["payload_hash"] == ph
        return {"verdict": "duplicate" if same else "conflict", "code": code, "existing_id": r["id"],
                "message": f"уже в реестре: {_name(r)}" if same else msg.format(_name(r))}
    if d["external_id"]:
        r = conn.execute("SELECT * FROM closing_docs WHERE source = ? AND external_id = ? AND status <> 'void'",
                         (d["source"], d["external_id"])).fetchone()
        if r:
            return hit(dict(r), "external_id", "этот внешний ID уже у документа {}, но содержимое другое")
    r = _same_number(conn, d)
    if r and r["status"] == "void":
        # Номер занят, но действующей записи нет: пропустить как «уже в реестре» нельзя
        return {"verdict": "conflict", "code": "number_void", "existing_id": r["id"],
                "message": f"номер занят аннулированным документом: {_name(r)}. Если документ действует — верни его в реестре"}
    if r:
        return hit(r, "number", "номер занят: {} с другим содержимым. Если это исправление — укажи revision")
    if file_sha:
        r = conn.execute("SELECT d.* FROM closing_doc_files f JOIN closing_docs d ON d.id = f.doc_id "
                         "WHERE f.sha256 = ? AND d.status <> 'void' LIMIT 1", (file_sha,)).fetchone()
        if r:
            return hit(dict(r), "file", "этот файл уже подшит к документу {}")
    return {"verdict": "new"}


def _similar(conn, d: dict, exclude=None) -> List[str]:
    side = "buyer" if d["direction"] == "out" else "seller"
    if not d[f"{side}_inn"]:
        return []
    return [f"похожий документ: {_name(dict(r))} на ту же сумму тому же контрагенту" for r in conn.execute(
        f"SELECT * FROM closing_docs WHERE status IN {LIVE} AND direction = ? AND {side}_inn = ? AND "
        "doc_date = ? AND ABS(total - ?) < 0.01 AND number_key IS NOT ? AND id IS NOT ? LIMIT 3",
        (d["direction"], d[f"{side}_inn"], d["doc_date"], d["total"], number_key(d["number"]), exclude))]


def _base_problems(conn, d: dict) -> tuple:
    """Исправляемый документ (corrects_id): есть в реестре, действует, стороны те же."""
    r = conn.execute("SELECT * FROM closing_docs WHERE id = ?", (d["corrects_id"],)).fetchone()
    if not r:
        return ["исправляемого документа (corrects_id) нет в реестре"], []
    errors, warnings = [], []
    if r["status"] not in ("issued", "registered"):
        errors.append(f"исправляемый документ {_name(dict(r))} — {'аннулирован' if r['status'] == 'void' else 'черновик'}")
    if r["direction"] != d["direction"]:
        errors.append(f"исправляемый документ {_name(dict(r))} — другого направления (out/in)")
        return errors, warnings
    for side, title in (("seller", "продавец"), ("buyer", "покупатель")):
        was, now = r[f"{side}_inn"], d[f"{side}_inn"]
        if was and now:
            if was != now:
                errors.append(f"{title} не тот, что в исправляемом документе {_name(dict(r))}: ИНН {now}, а там {was}")
        elif textsearch.norm(r[f"{side}_name"]) != textsearch.norm(d[f"{side}_name"]):
            warnings.append(f"{title} не сверен с исправляемым документом {_name(dict(r))}: нет ИНН, названия разные")
    return errors, warnings


def _preview_import(conn, body: ImportIn) -> dict:
    if body.source == "firma":
        _fail(400, "source_reserved", "источник firma — только для документов, выпущенных здесь; назови, откуда документ")
    items, seen = [], {}
    for i, x in enumerate(body.docs):
        item = {"index": i, "errors": [], "warnings": []}
        try:
            d, lines = _normalize(x, body.source)
            item["errors"], item["warnings"] = _doc_problems(d, lines)
            item.update(_classify(conn, d, lines, x.file_sha256))
            keys = [("n", d["direction"], d["kind"], d["seller_key"], d["number_key"], d["doc_date"][:4], d["revision"])]
            keys += [("e", d["external_id"])] if d["external_id"] else []
            keys += [("f", x.file_sha256)] if x.file_sha256 else []
            # Как и против реестра: ключ и содержимое те же — повтор, только ключ — конфликт
            ph = _payload_hash(d, lines)
            twins = [seen[k] for k in keys if k in seen]
            if twins and item["verdict"] == "new":
                other = next((n for n, h in twins if h != ph), None)
                if other is None:
                    item.update(verdict="duplicate", code="batch", message=f"повтор документа {twins[0][0] + 1} этого же набора")
                else:
                    item.update(verdict="conflict", code="batch", message=f"тот же номер, внешний ID или файл, что у документа "
                                f"{other + 1} этого же набора, но содержимое другое")
            for k in keys:
                seen.setdefault(k, (i, ph))
            if item["verdict"] == "new":
                item["warnings"] += _similar(conn, d)
                if d["corrects_id"]:
                    errors, warnings = _base_problems(conn, d)
                    item["errors"] += errors
                    item["warnings"] += warnings
                elif d["kind"] == "ukd":
                    item["warnings"].append("УКД без ссылки на исходный документ (corrects_id)")
            links = _resolve_links(conn, x.links, d["total"]) if x.links else []
            item.update(name=_name(d), direction=d["direction"], buyer=d["buyer_name"], seller=d["seller_name"],
                        total=d["total"], lines=len(lines), edo_status=d["edo_status"],
                        links=[{k: y[k] for k in ("order_number", "amount")} for y in links],
                        suggested_orders=[] if links else _suggest_orders(conn, d))
            item["_doc"], item["_lines"], item["_links"] = d, lines, links
        except HTTPException as e:
            item["errors"].append(e.detail["message"] if isinstance(e.detail, dict) else str(e.detail))
        if item["errors"]:
            item["verdict"] = "error"
        items.append(item)
    public = [{k: v for k, v in it.items() if not k.startswith("_")} for it in items]
    counts = {v: sum(it["verdict"] == v for it in items) for v in ("new", "duplicate", "conflict", "error")}
    # Состояние реестра — в ключе: после любой правки в нём предпросмотр делается заново
    state = tuple(conn.execute("SELECT COUNT(*), COALESCE(SUM(row_version),0) FROM closing_docs").fetchone())
    key = _hash([state, body.model_dump(exclude={"preview_key"}), [[p["verdict"], p.get("existing_id"), p["warnings"],
                                                              p["errors"]] for p in public]])
    return {"items": public, "counts": counts, "can_import": counts["new"] > 0 and not counts["conflict"]
            and not counts["error"], "preview_key": key, "_items": items}


# ─── покрытие и расхождения ───────────────────────────────────────────────────

def _coverage(conn, order_id: Optional[str] = None) -> List[dict]:
    """Цена заказа ↔ закрыто нашими действующими документами. Выручка — та же
    `_margin`, что в карточке; отсюда она только читается."""
    from routers.orders import (PAYMENT_IS_BANK_SQL, _active_set, _discounts, _extras_totals, _margin,
                                _transit_facts)
    where, args = ("o.id = ?", [order_id]) if order_id else ("COALESCE(o.archived,0) = 0", [])
    orders = conn.execute(
        f"SELECT o.*, c.name AS customer, c.inn AS customer_inn FROM orders o "
        f"LEFT JOIN customers c ON c.id = o.customer_id WHERE {where} ORDER BY o.number DESC", args).fetchall()
    sums = {}
    for r in conn.execute(
            f"""SELECT l.order_id, d.direction, d.status = 'draft' AS draft, SUM(l.amount) AS s, COUNT(*) AS n
                  FROM closing_doc_links l JOIN closing_docs d ON d.id = l.doc_id
                 WHERE l.removed_at IS NULL AND (d.status = 'draft' OR ({EFFECTIVE}))
                 GROUP BY 1, 2, 3"""):
        sums[(r["order_id"], "draft" if r["draft"] else r["direction"])] = (_r(r["s"]), r["n"])
    paid = {r["order_id"]: r for r in conn.execute(
        f"SELECT order_id, SUM(amount) AS total, SUM(CASE WHEN {PAYMENT_IS_BANK_SQL} THEN amount ELSE 0 END) AS bank "
        "FROM payments GROUP BY order_id")}
    facts, disc, extras = _transit_facts(conn), _discounts(conn), _extras_totals(conn)
    out = []
    for o in orders:
        est = _active_set(conn, o["id"])
        revenue = _r(_margin(conn, o["id"], o["price_plan"], o["cost_plan"], est=est, transit_facts=facts,
                             discounts=disc, extras=extras)["revenue"])
        closed, n = sums.get((o["id"], "out"), (0.0, 0))
        p = paid.get(o["id"])
        bank = _r(p["bank"]) if p else 0.0
        state = ("over" if closed > revenue + 1 else "covered" if closed and closed >= revenue - 1
                 else "partial" if closed else "none")
        out.append({
            "order_id": o["id"], "number": o["number"], "title": o["title"], "status": o["status"],
            "customer": o["customer"], "customer_inn": o["customer_inn"], "revenue": revenue, "closed": closed,
            "rest": _r(revenue - closed), "docs": n, "state": state,
            "draft": sums.get((o["id"], "draft"), (0.0, 0))[0], "incoming": sums.get((o["id"], "in"), (0.0, 0))[0],
            "paid": _r(p["total"]) if p else 0.0, "paid_bank": bank,
            # Закрывающие нужны там, где деньги идут через р/с
            "needs_docs": bank > 0 or bool(est and est["payment_type"] in ("bank", "transit"))})
    return out


ISSUE_TITLES = {
    "order_over": "заказ закрыт документами больше своей цены", "edo_rejected": "отклонён или аннулирован в ЭДО",
    "links_on_replaced": "связи остались на заменённой версии", "inn_mismatch": "ИНН документа ≠ ИНН клиента заказа",
    "sum_mismatch": "сумма строк ≠ итогу", "similar": "возможный дубль", "ukd_without_base": "УКД без исходного документа",
    "link_cancelled_order": "привязан к отменённому заказу", "partly_linked": "распределён по заказам не полностью",
    "unlinked": "не привязан к заказу", "no_file": "нет файла в архиве", "order_not_closed": "завершён, но не закрыт документами",
}


def _issues(conn) -> List[dict]:
    out = []

    def add(kind, ref, text, nums, **extra):
        key = f"{kind}:{ref}"
        out.append({"issue_key": key, "type": kind, "type_title": ISSUE_TITLES[kind], "text": text,
                    "signature": _hash([key, nums])[:16], **extra})
    docs = [dict(r) for r in conn.execute(
        f"""SELECT d.*, ({EFFECTIVE}) AS effective,
                   (SELECT COALESCE(SUM(amount),0) FROM closing_doc_links l WHERE l.doc_id = d.id AND l.removed_at IS NULL) AS linked,
                   (SELECT COUNT(*) FROM closing_doc_links l WHERE l.doc_id = d.id AND l.removed_at IS NULL) AS links_n,
                   (SELECT SUM(amount) FROM closing_doc_lines x WHERE x.doc_id = d.id) AS lines_sum,
                   (SELECT COUNT(*) FROM closing_doc_files f WHERE f.doc_id = d.id) AS files_n
              FROM closing_docs d WHERE d.status IN {LIVE} ORDER BY d.doc_date DESC""")]
    twins = {}
    for d in docs:
        ref = {"doc_id": d["id"], "doc": _name(d)}
        if not d["effective"]:
            new = next((x for x in docs if x["root_id"] == d["root_id"] and x["kind"] == d["kind"] and x["effective"]), None)
            if d["links_n"] and new and not new["links_n"]:
                add("links_on_replaced", d["id"], f"{_name(d)} заменён, а у {_name(new)} нет связей с заказами",
                    [d["linked"], new["id"]], **ref)
            continue
        if d["edo_status"] in ("rejected", "annulled"):
            add("edo_rejected", d["id"], f"{_name(d)}: {'отклонён' if d['edo_status'] == 'rejected' else 'аннулирован'} в ЭДО",
                [d["edo_status"]], **ref)
        if not d["links_n"]:
            add("unlinked", d["id"], f"{_name(d)} на {_rub(d['total'])} не привязан к заказу", [d["total"]], **ref)
        elif abs(d["total"] - d["linked"]) > EPS:
            add("partly_linked", d["id"], f"{_name(d)}: распределено {_rub(d['linked'])} из {_rub(d['total'])}",
                [d["total"], d["linked"]], **ref)
        if d["lines_sum"] is not None and abs(d["lines_sum"] - d["total"]) > EPS:
            add("sum_mismatch", d["id"], f"{_name(d)}: строки {_rub(d['lines_sum'])}, итог {_rub(d['total'])}",
                [d["total"], _r(d["lines_sum"])], **ref)
        if d["kind"] == "ukd" and not d["corrects_id"]:
            add("ukd_without_base", d["id"], f"{_name(d)} не связан с исходным документом", [], **ref)
        if not d["files_n"]:
            add("no_file", d["id"], f"{_name(d)}: файла нет", [], **ref)
        other = "buyer" if d["direction"] == "out" else "seller"
        if d[f"{other}_inn"]:
            k = (d["direction"], d[f"{other}_inn"], d["doc_date"], d["total"])
            if k in twins:
                a = twins[k]
                add("similar", ":".join(sorted((a["id"], d["id"]))), f"{_name(a)} и {_name(d)} — одна дата, сумма и контрагент",
                    [d["total"]], **ref)
            twins.setdefault(k, d)
    for r in conn.execute(
            f"""SELECT d.*, l.order_id, o.number AS onum, o.status AS ostatus, c.inn AS cinn FROM closing_doc_links l
                  JOIN closing_docs d ON d.id = l.doc_id JOIN orders o ON o.id = l.order_id
                  LEFT JOIN customers c ON c.id = o.customer_id
                 WHERE l.removed_at IS NULL AND {EFFECTIVE}"""):
        d = dict(r)
        ref = {"doc_id": d["id"], "doc": _name(d), "order_id": d["order_id"], "order_number": d["onum"]}
        if d["direction"] == "out" and d["buyer_inn"] and d["cinn"] and d["buyer_inn"] != d["cinn"].strip():
            add("inn_mismatch", f"{d['id']}:{d['order_id']}", f"{_name(d)}: покупатель ИНН {d['buyer_inn']}, "
                f"у клиента {d['onum']} — {d['cinn']}", [d["buyer_inn"], d["cinn"]], **ref)
        if d["ostatus"] == "cancelled":
            add("link_cancelled_order", f"{d['id']}:{d['order_id']}", f"{_name(d)} привязан к отменённому {d['onum']}", [], **ref)
    for c in _coverage(conn):
        ref = {"order_id": c["order_id"], "order_number": c["number"]}
        if c["state"] == "over":
            add("order_over", c["order_id"], f"{c['number']}: закрыто {_rub(c['closed'])} при цене {_rub(c['revenue'])}",
                [c["closed"], c["revenue"]], **ref)
        elif c["status"] == "completed" and c["needs_docs"] and c["state"] != "covered" and c["revenue"] > 0:
            add("order_not_closed", c["order_id"], f"{c['number']} «{c['title']}»: не закрыто {_rub(c['rest'])} "
                f"из {_rub(c['revenue'])}", [c["closed"], c["revenue"]], **ref)
    order = list(ISSUE_TITLES)
    out.sort(key=lambda x: order.index(x["type"]))
    acks = {r["issue_key"]: dict(r) for r in conn.execute("SELECT * FROM closing_doc_acks")}
    for x in out:
        a = acks.get(x["issue_key"])
        x["acknowledged"] = {"reason": a["reason"], "by": a["created_by"], "at": a["created_at"]} \
            if a and a["signature"] == x["signature"] else None
    return out


# ─── чтение ───────────────────────────────────────────────────────────────────

_LIST_SQL = f"""SELECT d.*, ({EFFECTIVE}) AS effective,
    (SELECT COALESCE(SUM(amount),0) FROM closing_doc_links l WHERE l.doc_id = d.id AND l.removed_at IS NULL) AS linked,
    (SELECT COUNT(*) FROM closing_doc_files f WHERE f.doc_id = d.id) AS files_count,
    (SELECT json_group_array(json_object('link_id', l.id, 'order_id', l.order_id, 'order_number', o.number,
                                         'order_title', o.title, 'amount', l.amount))
       FROM closing_doc_links l LEFT JOIN orders o ON o.id = l.order_id
      WHERE l.doc_id = d.id AND l.removed_at IS NULL) AS orders
  FROM closing_docs d"""
_HIDDEN = ("payload_hash", "number_key", "seller_key")


def _brief(r) -> dict:
    d = {k: v for k, v in dict(r).items() if k not in _HIDDEN}
    d["name"], d["orders"] = _name(d), json.loads(d["orders"])
    d["payment_docs"] = json.loads(d["payment_docs"]) if d.get("payment_docs") else []
    d["effective"] = bool(d["effective"])
    d["unlinked"] = _r(d["total"] - d["linked"])
    return d


@router.get("")
def list_docs(q: Optional[str] = None, kind: Optional[Kind] = None, direction: Optional[Direction] = None,
              status: Optional[Literal["draft", "issued", "registered", "void", "live"]] = None,
              edo_status: Optional[Edo] = None, order: Optional[str] = None, inn: Optional[str] = None,
              source: Optional[str] = None, linked: Optional[Literal["yes", "no", "partial"]] = None,
              date_from: Optional[date] = None, date_to: Optional[date] = None,
              offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=200)):
    """Реестр. По умолчанию — всё, кроме аннулированных (они — `status=void`)."""
    conn = _open()
    try:
        where, args = [], []
        for col, v in (("kind", kind), ("direction", direction), ("edo_status", edo_status), ("source", source)):
            if v:
                where.append(f"d.{col} = ?"); args.append(v)
        if status == "live":
            where.append(EFFECTIVE)
        elif status:
            where.append("d.status = ?"); args.append(status)
        else:
            where.append("d.status <> 'void'")
        if order:
            o = resolve_order(conn, order)
            if not o:
                raise HTTPException(404, f"заказ «{order}» не найден")
            where.append("d.id IN (SELECT doc_id FROM closing_doc_links WHERE order_id = ? AND removed_at IS NULL)")
            args.append(o["id"])
        if inn:
            where.append("(d.buyer_inn = ? OR d.seller_inn = ?)"); args += [inn, inn]
        if date_from:
            where.append("d.doc_date >= ?"); args.append(date_from.isoformat())
        if date_to:
            where.append("d.doc_date <= ?"); args.append(date_to.isoformat())
        if q and q.strip():
            sql, p = textsearch.sql_match(q, ["d.number", "d.buyer_name", "d.buyer_inn", "d.seller_name", "d.seller_inn",
                                              "d.basis", "d.external_id", "d.notes",
                                              "(SELECT group_concat(title, ' ') FROM closing_doc_lines x WHERE x.doc_id = d.id)",
                                              "(SELECT group_concat(o.number || ' ' || o.title, ' ') FROM closing_doc_links l "
                                              "JOIN orders o ON o.id = l.order_id WHERE l.doc_id = d.id AND l.removed_at IS NULL)"])
            where.append(sql); args += p
        rows = [_brief(r) for r in conn.execute(
            f"{_LIST_SQL} WHERE {' AND '.join(where)} ORDER BY COALESCE(d.doc_date, d.created_at) DESC, d.created_at DESC", args)]
        if linked:
            state = lambda d: "no" if not d["orders"] else "partial" if abs(d["unlinked"]) > EPS else "yes"   # noqa: E731
            rows = [d for d in rows if state(d) == linked]
        live = [d for d in rows if d["effective"]]
        return {"items": rows[offset:offset + limit], "total_count": len(rows), "offset": offset, "limit": limit,
                "sums": {"out": _r(sum(d["total"] for d in live if d["direction"] == "out")),
                         "in": _r(sum(d["total"] for d in live if d["direction"] == "in"))}}
    finally:
        conn.close()


@router.get("/coverage")
def coverage(order: Optional[str] = None, state: Optional[Literal["none", "partial", "covered", "over"]] = None,
             all: int = Query(0, description="1 — и заказы, которым закрывающие не нужны")):
    conn = _open()
    try:
        if order:
            o = resolve_order(conn, order)
            if not o:
                raise HTTPException(404, f"заказ «{order}» не найден")
            return {"items": _coverage(conn, o["id"])}
        rows = [c for c in _coverage(conn) if c["docs"] or c["draft"] or (c["revenue"] > 0 and (
            all or (c["needs_docs"] and c["status"] in ("completed", "in_production"))))]
        counts = {s: sum(c["state"] == s for c in rows) for s in ("none", "partial", "covered", "over")}
        return {"items": [c for c in rows if not state or c["state"] == state], "counts": counts}
    finally:
        conn.close()


@router.get("/issues")
def issues(type: Optional[str] = None, include_acknowledged: int = 0,
           offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=500)):
    if type and type not in ISSUE_TITLES:
        raise HTTPException(400, f"неизвестный вид расхождения; есть: {', '.join(ISSUE_TITLES)}")
    conn = _open()
    try:
        rows = [x for x in _issues(conn) if include_acknowledged or not x["acknowledged"]]
        counts = {}
        for x in rows:
            counts[x["type"]] = counts.get(x["type"], 0) + 1
        rows = [x for x in rows if not type or x["type"] == type]
        return {"items": rows[offset:offset + limit], "total_count": len(rows), "counts": counts, "titles": ISSUE_TITLES}
    finally:
        conn.close()


@router.post("/issues/ack")
def ack_issue(body: AckIn):
    """«Проверено, так и надо» — убрать из очереди, пока цифры те же."""
    conn = _open(write=True)
    try:
        x = next((i for i in _issues(conn) if i["issue_key"] == body.issue_key), None)
        if not x:
            raise HTTPException(404, "такого расхождения сейчас нет")
        if x["signature"] != body.signature:
            _fail(409, "issue_changed", "цифры расхождения изменились — посмотри его заново")
        conn.execute("INSERT OR REPLACE INTO closing_doc_acks (issue_key, signature, reason, created_by) VALUES (?,?,?,?)",
                     (body.issue_key, body.signature, body.reason.strip(), current_actor.get()))
        audit(conn, "closing_doc" if x.get("doc_id") else "closing_issue", x.get("doc_id") or x.get("order_id"), "update",
              f"Расхождение принято: {x['text']} — {body.reason.strip()}")
        conn.commit()
        return {"id": body.issue_key, "acknowledged": True}
    finally:
        conn.close()


@router.delete("/issues/ack/{issue_key}")
def unack_issue(issue_key: str):
    conn = _open(write=True)
    try:
        r = conn.execute("SELECT * FROM closing_doc_acks WHERE issue_key = ?", (issue_key,)).fetchone()
        if not r:
            raise HTTPException(404, "отметки нет")
        conn.execute("DELETE FROM closing_doc_acks WHERE issue_key = ?", (issue_key,))
        audit(conn, "closing_issue", issue_key, "delete", "Расхождение возвращено в очередь", before_row=r)
        conn.commit()
        return {"id": issue_key, "acknowledged": False}
    finally:
        conn.close()


@router.get("/number-hint")
def number_hint(kind: Literal["upd", "act"] = "upd", year: Optional[int] = None):
    """Последние номера вида за год. Своего счётчика у реестра нет: номер называет человек."""
    conn = _open()
    try:
        y = str(year or date.today().year)
        rows = conn.execute(
            f"SELECT number, doc_date, status FROM closing_docs WHERE direction = 'out' AND kind = ? AND substr(doc_date,1,4) = ? "
            f"AND (status IN {LIVE} OR issued_at IS NOT NULL) ORDER BY doc_date DESC, created_at DESC LIMIT 5", (kind, y)).fetchall()
        return {"kind": kind, "year": int(y), "last": [dict(r) for r in rows],
                "note": "Номер назначает человек: часть документов могла быть выпущена мимо Фирмы."}
    finally:
        conn.close()


def _full(conn, doc_id: str) -> dict:
    d = _brief(conn.execute(f"{_LIST_SQL} WHERE d.id = ?", (doc_id,)).fetchone() or _row(conn, doc_id))
    d.pop("orders"); d.pop("files_count")
    d["lines"] = _lines_of(conn, doc_id)
    links = _links_of(conn, doc_id, removed=True)
    d["links"] = [x for x in links if not x["removed_at"]]
    d["removed_links"] = [x for x in links if x["removed_at"]]
    d["files"] = [dict(r) for r in conn.execute(
        "SELECT id, role, filename, bytes, sha256, created_by, created_at FROM closing_doc_files WHERE doc_id = ? "
        "ORDER BY created_at, rowid", (doc_id,))]
    d["versions"] = [{"id": r["id"], "name": _name(dict(r)), "status": r["status"], "total": r["total"],
                      "kind": r["kind"], "revision": r["revision"]} for r in conn.execute(
        "SELECT * FROM closing_docs WHERE id <> ? AND (root_id = ? OR corrects_id = ? OR id = ?) ORDER BY revision",
        (doc_id, d["root_id"], doc_id, d["corrects_id"]))]
    d["history"] = [{"at": r["created_at"], "actor": r["actor"], "on_behalf": r["on_behalf"],
                     "action": r["action"], "summary": r["summary"],
                     "before": json.loads(r["changes"]) if r["changes"] else None} for r in conn.execute(
        "SELECT * FROM audit_log WHERE entity_type = 'closing_doc' AND entity_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 100",
        (doc_id,))]
    return d


@router.get("/{doc_id}")
def get_doc(doc_id: str):
    conn = _open()
    try:
        _row(conn, doc_id)
        return _full(conn, doc_id)
    finally:
        conn.close()


# ─── импорт ───────────────────────────────────────────────────────────────────

@router.post("/import/parse")
def import_parse(file: UploadFile = File(...)):
    """УПД формата ФНС (XML из СБИС/1С) → документ для предпросмотра. Ничего не пишет."""
    data = file.file.read(MAX_XML + 1)
    try:
        res = parse_upd(data)
    except ValueError as e:
        raise HTTPException(400, f"{file.filename}: {e}")
    doc, me = res["doc"], _me()
    if (doc["buyer"].get("inn") == me["inn"]) and doc["seller"].get("inn") != me["inn"]:
        doc["direction"] = "in"
    else:
        doc["direction"] = "out"
    doc["file_sha256"] = hashlib.sha256(data).hexdigest()
    return {"filename": file.filename, **res}


@router.post("/import/preview")
def import_preview(body: ImportIn):
    conn = _open()
    try:
        res = _preview_import(conn, body)
        res.pop("_items")
        return res
    finally:
        conn.close()


@router.post("/import", status_code=201)
def import_docs(body: ImportIn):
    """Внести новые документы набора. Дубли пропускаются, конфликт или ошибка — весь набор стоп."""
    conn = _open(write=True)
    try:
        res = _preview_import(conn, body)
        if body.preview_key != res["preview_key"]:
            _fail(409, "preview_changed", "предпросмотр устарел или не сделан — вызови предпросмотр этого же набора и повтори")
        bad = res["counts"]["conflict"] + res["counts"]["error"]
        if bad:
            _fail(409, "import_has_conflicts", f"в наборе {bad} документов с конфликтом или ошибкой — убери или исправь их; ничего не внесено")
        created, skipped = [], []
        for it in res["_items"]:
            if it["verdict"] != "new":
                skipped.append({"index": it["index"], "existing_id": it.get("existing_id"), "message": it.get("message")})
                continue
            d = {k: v for k, v in it["_doc"].items() if k not in ("seller_key", "number_key")}
            d["root_id"] = _chain_root(conn, d)
            did = _insert(conn, d, it["_lines"])
            _write_links(conn, did, it["_links"])
            audit(conn, "closing_doc", did, "create", f"Внесён из «{body.source}»: {_name(d)}, {_rub(d['total'])}"
                  + (", заказы: " + ", ".join(f"{x['order_number']} {_rub(x['amount'])}" for x in it["_links"]) if it["_links"] else ""))
            created.append({"index": it["index"], "id": did, "name": _name(d)})
        conn.commit()
        return {"created": created, "skipped": skipped}
    except sqlite3.IntegrityError as e:
        _fail(409, "duplicate", f"документ с таким номером или внешним ID уже есть ({e}); ничего не внесено")
    finally:
        conn.close()


# ─── черновики и правка ───────────────────────────────────────────────────────

def _order_lines(conn, order_id: str) -> tuple:
    """Строки документа из активной сметы: сумма позиции — та же, что в счёте (money.client_price)."""
    from money import client_price
    from routers.orders import _active_set, _margin
    o = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    est, warnings, lines = _active_set(conn, order_id), [], []
    if est and est["status"] != "superseded":
        if est["status"] != "approved":
            warnings.append(f"{o['number']}: смета не утверждена")
        for r in conn.execute("SELECT * FROM estimate_items WHERE set_id = ? ORDER BY sort_order", (est["id"],)):
            amount = client_price(r["sale_price"] or 0, est["payment_type"], est["bank_pct"])
            lines.append({"title": r["title"] or "Без названия", "qty": r["quantity"] or 1, "unit": "шт", "amount": amount})
    for r in conn.execute("SELECT * FROM order_extras WHERE order_id = ? AND COALESCE(price,0) > 0 ORDER BY created_at", (order_id,)):
        lines.append({"title": r["title"], "qty": 1, "unit": "шт", "amount": r["price"]})
    lines = [x for x in lines if x["amount"]]
    revenue = _r(_margin(conn, order_id, o["price_plan"], o["cost_plan"])["revenue"])
    if not lines:
        if revenue <= 0:
            _fail(409, "order_without_price", f"у {o['number']} нет ни позиций, ни цены — передай lines явно")
        lines = [{"title": o["title"], "qty": 1, "unit": "шт", "amount": revenue}]
    gross = sum(x["amount"] for x in lines)
    if abs(gross - revenue) > EPS:
        if o["discount"] and 0 < revenue < gross:
            for x in lines:
                x["amount"] = _r(x["amount"] * revenue / gross)
            lines[-1]["amount"] = _r(lines[-1]["amount"] + revenue - sum(x["amount"] for x in lines))
            warnings.append(f"{o['number']}: скидка {_rub(gross - revenue)} распределена по строкам")
        else:
            warnings.append(f"{o['number']}: строки {_rub(gross)}, цена заказа {_rub(revenue)} — проверь состав")
    for x in lines:
        x["price"] = _r(x["amount"] / x["qty"])
        x["vat_rate"], x["vat_amount"], x["title"] = "без НДС", 0.0, _clean(x["title"]) or "Без названия"
        x["amount"] = _r(x["amount"])
    return lines, warnings


@router.post("/drafts", status_code=201)
def create_draft(body: DraftIn):
    """Черновик нашего УПД/акта. Номер не занимается, в покрытии не участвует."""
    conn = _open(write=True)
    try:
        orders = []
        for x in body.links:
            o = resolve_order(conn, x.order)
            if not o:
                _fail(404, "order_not_found", f"заказ «{x.order}» не найден")
            orders.append(o)
        warnings, links = [], [x.model_copy() for x in body.links]
        if body.lines:
            lines = _lines(body.lines)
        else:
            if any(x.amount is not None for x in links):
                _fail(400, "lines_required", "для части суммы заказа передай строки (lines): без них берётся вся смета целиком")
            lines = []
            for x, o in zip(links, orders):
                got, w = _order_lines(conn, o["id"])
                x.amount = _r(sum(i["amount"] for i in got))
                lines += got; warnings += w
            for n, i in enumerate(lines, 1):
                i["n"] = n
        total = _r(sum(i["amount"] for i in lines))
        shares = _resolve_links(conn, links, total)
        if body.buyer:
            buyer = _party(body.buyer, "buyer")
        else:
            cs = {r["id"]: r for o in orders for r in conn.execute(
                "SELECT c.* FROM customers c JOIN orders o ON o.customer_id = c.id WHERE o.id = ?", (o["id"],))}
            if len(cs) > 1:
                _fail(409, "different_customers", "у заказов разные клиенты — передай покупателя (buyer) явно")
            c = next(iter(cs.values()), None)
            buyer = _party(Party(name=(c["full_name"] or c["name"])[:500], inn=(c["inn"] or "").strip()[:12] or None) if c else None, "buyer")
            # КПП и адреса в карточке клиента нет — берём из прошлого документа тому же ИНН
            if buyer["buyer_inn"]:
                p = conn.execute(f"SELECT buyer_kpp, buyer_address FROM closing_docs WHERE direction = 'out' AND buyer_inn = ? "
                                 f"AND status IN {LIVE} ORDER BY doc_date DESC LIMIT 1", (buyer["buyer_inn"],)).fetchone()
                if p:
                    buyer.update(dict(p))
        me = _me()
        for c in (c for o in orders for c in _coverage(conn, o["id"])):
            if c["closed"] or c["draft"]:
                warnings.append(f"{c['number']}: уже закрыто {_rub(c['closed'])}, в черновиках {_rub(c['draft'])} из {_rub(c['revenue'])}")
        d = {"direction": "out", "kind": body.kind, "upd_function": "2" if body.kind == "upd" else None, "status": "draft",
             "edo_status": "none", "source": "firma", "number": _clean(body.number),
             "doc_date": body.doc_date.isoformat() if body.doc_date else None,
             "seller_name": me["name"], "seller_inn": me["inn"], "seller_kpp": None, "seller_address": me["address"],
             **buyer, "basis": _clean(body.basis), "payment_docs": _payment_docs(body.payment_docs, body.kind), "total": total, "vat_total": _r(sum(i["vat_amount"] for i in lines)),
             "notes": _clean(body.notes)}
        warnings += _payment_docs_warnings(conn, d, [o["id"] for o in orders])
        did = _insert(conn, d, lines)
        _write_links(conn, did, shares)
        audit(conn, "closing_doc", did, "create", f"Черновик: {KIND[body.kind]}, {_rub(total)}, заказы: "
              + ", ".join(f"{x['order_number']} {_rub(x['amount'])}" for x in shares))
        conn.commit()
        return {**_full(conn, did), "warnings": warnings}
    finally:
        conn.close()


_ALWAYS = {"edo_status", "edo_note", "external_id", "notes"}   # у выпущенного — только сопровождение


@router.patch("/{doc_id}")
def patch_doc(doc_id: str, body: PatchIn):
    conn = _open(write=True)
    try:
        d = _checked(conn, doc_id, body.expected_version)
        sent = body.model_fields_set - {"expected_version"}
        if d["status"] == "void":
            _fail(409, "doc_void", "документ аннулирован — сначала верни его")
        if d["status"] == "issued" and sent - _ALWAYS:
            _fail(409, "doc_issued", "выпущенный документ не правится (кроме статуса ЭДО, внешнего ID и заметок) — "
                  "сделай исправление")
        if d["status"] == "draft" and sent & {"direction"} or (d["status"] == "draft" and body.kind == "ukd"):
            _fail(400, "draft_is_ours", "черновик — только наш УПД или акт")
        for f in ("kind", "direction", "edo_status", "total", "vat_total", "lines", "seller", "buyer"):
            if f in sent and getattr(body, f) is None:
                _fail(400, "empty_value", f"поле {f} нельзя очистить")
        if d["status"] == "registered" and (("number" in sent and not number_key(body.number)) or ("doc_date" in sent and not body.doc_date)):
            _fail(400, "empty_value", "у документа в реестре нужны номер и дата")
        before, new = _snapshot(conn, d), dict(d)
        for f in ("kind", "direction", "total", "vat_total", "edo_status"):
            if f in sent:
                new[f] = getattr(body, f)
        for f in ("number", "external_id", "basis", "edo_note", "notes"):
            if f in sent:
                new[f] = _clean(getattr(body, f))
        if "payment_docs" in sent:
            new["payment_docs"] = _payment_docs(body.payment_docs, new["kind"])
        elif new["kind"] != "upd":
            new["payment_docs"] = None      # строка (5) есть только в УПД
        if "doc_date" in sent:
            new["doc_date"] = body.doc_date.isoformat() if body.doc_date else None
        for side in ("seller", "buyer"):
            if side in sent:
                if side == "seller" and d["status"] == "draft":
                    _fail(400, "draft_is_ours", "продавец в нашем документе — ИП, не меняется")
                p = _party(getattr(body, side), side)   # только присланные реквизиты
                new.update({f"{side}_{k}": p[f"{side}_{k}"] for k in getattr(body, side).model_fields_set})
        if new["kind"] == "upd":
            new["upd_function"] = new["upd_function"] or "2"
        else:
            new["upd_function"] = None
        lines = _lines(body.lines) if "lines" in sent else before["lines"]
        if "lines" in sent:
            if "total" not in sent:
                new["total"] = _r(sum(x["amount"] for x in lines))
            if "vat_total" not in sent:
                new["vat_total"] = _r(sum(x["vat_amount"] for x in lines))
        new["total"], new["vat_total"] = _r(new["total"]), _r(new["vat_total"])
        if sent - _ALWAYS:
            new["seller_key"], new["number_key"] = _seller_key(new), number_key(new["number"])
            if new["status"] == "registered":
                errors, _ = _doc_problems(new, lines)
                if errors:
                    _fail(400, "bad_doc", "; ".join(errors))
                twin = _same_number(conn, new, exclude=doc_id)
                if twin:
                    _fail(409, "number_taken", f"такой документ уже есть: {_name(twin)}", existing_id=twin["id"])
                if new["revision"] == 0 or d["root_id"] == doc_id:
                    chained = conn.execute("SELECT 1 FROM closing_docs WHERE root_id = ? AND id <> ?", (doc_id, doc_id)).fetchone()
                    if chained and (new["number_key"], new["kind"], new["seller_key"]) != (d["number_key"], d["kind"], d["seller_key"]):
                        _fail(409, "has_revisions", "у документа есть исправления — номер, вид и продавца менять нельзя")
            if before["links"] and new["total"] != d["total"]:
                _check_shares(new["total"], [x["amount"] for x in before["links"]])
            new["payload_hash"] = _payload_hash(new, lines)
        changed = [k for k in new if new[k] != d[k]]
        if not changed and lines == before["lines"]:
            return _full(conn, doc_id)
        if changed:
            conn.execute(f"UPDATE closing_docs SET {', '.join(f'{k} = ?' for k in changed)} WHERE id = ?",
                         [new[k] for k in changed] + [doc_id])
        if "lines" in sent:
            _write_lines(conn, doc_id, lines)
        _touch(conn, doc_id)
        show = lambda k, v: "—" if v is None else payment_docs_text(v) if k == "payment_docs" else v   # noqa: E731
        shown = [f"{k}: {show(k, d[k])} → {show(k, new[k])}"
                 for k in changed if k not in _HIDDEN]
        if lines != before["lines"]:
            shown.append(f"строки: {len(before['lines'])} → {len(lines)}")
        audit(conn, "closing_doc", doc_id, "update", f"{_name(d)}: " + "; ".join(shown), before_row=before)
        conn.commit()
        return _full(conn, doc_id)
    except sqlite3.IntegrityError:
        _fail(409, "duplicate", "документ с таким номером или внешним ID уже есть")
    finally:
        conn.close()


@router.post("/{doc_id}/revision", status_code=201)
def create_revision(doc_id: str, body: RevisionIn):
    """Черновик исправления выпущенного у нас документа: тот же номер и дата, следующий № исправления."""
    conn = _open(write=True)
    try:
        d = _checked(conn, doc_id, body.expected_version)
        if d["direction"] != "out" or d["kind"] == "ukd" or d["status"] not in ("issued", "registered"):
            _fail(409, "not_revisable", "исправление делается к нашему действующему УПД или акту")
        chain = [dict(r) for r in conn.execute("SELECT * FROM closing_docs WHERE root_id = ? AND kind = ? ", (d["root_id"], d["kind"]))]
        if any(x["status"] == "draft" for x in chain):
            _fail(409, "revision_exists", "черновик исправления уже есть", existing_id=next(x["id"] for x in chain if x["status"] == "draft"))
        if any(x["status"] in ("issued", "registered") and x["revision"] > d["revision"] for x in chain):
            _fail(409, "not_latest", "это не последняя версия — исправляй последнюю")
        new = {k: d[k] for k in ("direction", "kind", "upd_function", "number", "doc_date", "seller_name", "seller_inn", "seller_kpp",
                                 "seller_address", "buyer_name", "buyer_inn", "buyer_kpp", "buyer_address", "basis", "payment_docs", "total",
                                 "vat_total", "root_id")}
        new.update(status="draft", edo_status="none", source="firma", corrects_id=doc_id,
                   revision=max(x["revision"] for x in chain) + 1,
                   revision_date=(body.revision_date or date.today()).isoformat())
        did = _insert(conn, new, _lines_of(conn, doc_id))
        _write_links(conn, did, _links_of(conn, doc_id))
        audit(conn, "closing_doc", did, "create", f"Черновик исправления к {_name(d)}")
        conn.commit()
        return _full(conn, did)
    finally:
        conn.close()


# ─── выпуск ───────────────────────────────────────────────────────────────────

def _issue_check(conn, d: dict, body: IssueIn) -> dict:
    lines, links = _lines_of(conn, d["id"]), _links_of(conn, d["id"])
    new = {**d, "number": _clean(body.number), "doc_date": body.doc_date.isoformat()}
    errors, warnings = [], []
    if d["status"] != "draft":
        errors.append(f"документ не черновик (статус {d['status']})")
    if not number_key(new["number"]):
        errors.append("пустой номер")
    twin = _same_number(conn, new, exclude=d["id"])
    if twin:
        errors.append(f"номер занят: {_name(twin)}" + (" (аннулирован, но был выпущен)" if twin["status"] == "void" else ""))
    if d["revision"]:
        base = _row(conn, d["corrects_id"])
        if base["status"] not in ("issued", "registered"):
            errors.append("исправляемый документ аннулирован")
        if (number_key(new["number"]), new["doc_date"]) != (base["number_key"], base["doc_date"]):
            errors.append(f"у исправления номер и дата — как у исходного ({_name(base)})")
    else:
        later = conn.execute(
            f"SELECT * FROM closing_docs WHERE direction = 'out' AND kind = ? AND status IN {LIVE} AND doc_date > ? "
            "AND substr(doc_date,1,4) = ? ORDER BY doc_date DESC LIMIT 1", (d["kind"], new["doc_date"], new["doc_date"][:4])).fetchone()
        if later:
            warnings.append(f"есть документ с более поздней датой: {_name(dict(later))}")
        if new["doc_date"] > date.today().isoformat():
            warnings.append("дата документа в будущем")
    if not lines:
        errors.append("нет строк")
    if any((x["qty"] or 0) <= 0 or x["price"] is None or x["amount"] <= 0 for x in lines):
        errors.append("у каждой строки нужны количество, цена и сумма больше нуля")
    elif any(abs(x["qty"] * x["price"] - x["amount"]) > max(1, x["qty"] * 0.01) for x in lines):
        errors.append("в строке количество × цена не сходится с суммой")
    elif any(abs(x["qty"] * x["price"] - x["amount"]) > 0.005 for x in lines):
        warnings.append("в строке количество × цена расходится с суммой на копейки (округление цены)")
    if abs(sum(x["amount"] for x in lines) - d["total"]) > EPS:
        errors.append("сумма строк не равна итогу")
    if d["vat_total"] or any(x["vat_amount"] for x in lines) or any(
            x["vat_rate"] and textsearch.norm(x["vat_rate"]) != "без ндс" for x in lines):
        errors.append("выпуск с НДС не поддержан: форма рассчитана на «без НДС»")
    if not d["buyer_name"]:
        errors.append("нет наименования покупателя")
    if not d["buyer_inn"]:
        warnings.append("у покупателя нет ИНН")
    elif not inn_ok(d["buyer_inn"]):
        errors.append(f"ИНН покупателя {d['buyer_inn']} не проходит контрольную сумму")
    elif len(d["buyer_inn"]) == 10 and not re.fullmatch(r"\d{4}[\dA-Z]{2}\d{3}", d["buyer_kpp"] or ""):
        warnings.append("у покупателя-организации нет КПП")
    if not d["buyer_address"]:
        warnings.append("нет адреса покупателя")
    if not d["basis"]:
        warnings.append("не указано основание")
    warnings += _payment_docs_warnings(conn, d, [x["order_id"] for x in links])
    linked = _r(sum(x["amount"] for x in links))
    if not links:
        warnings.append("документ не привязан к заказу")
    elif abs(linked - d["total"]) > EPS:
        warnings.append(f"по заказам распределено {_rub(linked)} из {_rub(d['total'])}")
    cover = []
    for x in links:
        c = next(iter(_coverage(conn, x["order_id"])), None)
        if not c:
            errors.append("связанный заказ удалён — сними связь")
            continue
        # Исправление заменяет прежнюю версию: её доля из «закрыто» уйдёт
        old = conn.execute(f"SELECT COALESCE(SUM(l.amount),0) FROM closing_doc_links l JOIN closing_docs d ON d.id = l.doc_id "
                           f"WHERE l.removed_at IS NULL AND l.order_id = ? AND d.root_id = ? AND d.kind = ? AND {EFFECTIVE}",
                           (x["order_id"], d["root_id"], d["kind"])).fetchone()[0]
        after = _r(c["closed"] - old + x["amount"])
        cover.append({"order_number": c["number"], "title": c["title"], "price": c["revenue"], "closed_before": c["closed"],
                      "closed_after": after})
        if after > c["revenue"] + 1:
            text = f"{c['number']}: будет закрыто {_rub(after)} при цене {_rub(c['revenue'])}"
            (warnings if body.allow_over_coverage else errors).append(text)
    d2 = {k: new[k] for k in new if k not in ("updated_at",)}
    key = _hash([d2, lines, [[x["order_id"], x["amount"]] for x in links], errors, warnings, body.allow_over_coverage])
    return {"doc": new, "lines": lines, "errors": errors, "warnings": warnings, "coverage": cover, "preview_key": key}


@router.post("/{doc_id}/issue-preview")
def issue_preview(doc_id: str, body: IssueIn):
    conn = _open()
    try:
        c = _issue_check(conn, _checked(conn, doc_id, body.expected_version), body)
        return {"id": doc_id, "name": _name(c["doc"]), "buyer": c["doc"]["buyer_name"], "total": c["doc"]["total"],
                "can_issue": not c["errors"], **{k: c[k] for k in ("errors", "warnings", "coverage", "preview_key")}}
    finally:
        conn.close()


def _store(doc: dict, name: str, data: bytes) -> tuple:
    """Файл в архив: <год>/<id документа>/<начало sha>_<имя>, только чтение."""
    sha = hashlib.sha256(data).hexdigest()
    folder = Path(CLOSING_ROOT) / (doc["doc_date"] or date.today().isoformat())[:4] / doc["id"]
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{sha[:12]}_{safe_filename(name)}"
    if not path.exists():
        tmp = path.with_name(f".{uuid.uuid4().hex}.tmp")
        tmp.write_bytes(data)
        os.chmod(tmp, 0o444)
        os.replace(tmp, path)
    return path, sha


def _add_file(conn, doc: dict, role: str, name: str, data: bytes) -> str:
    path, sha = _store(doc, name, data)
    fid = str(uuid.uuid4())
    conn.execute("INSERT INTO closing_doc_files (id, doc_id, role, filename, path, bytes, sha256, created_by) VALUES (?,?,?,?,?,?,?,?)",
                 (fid, doc["id"], role, safe_filename(name), str(path), len(data), sha, current_actor.get()))
    return fid


@router.post("/{doc_id}/issue")
def issue(doc_id: str, body: IssueIn):
    """Выпуск: номер занят, PDF в архиве, документ заморожен. Ничего не подписывает и не отправляет."""
    conn = _open()
    try:
        c = _issue_check(conn, _checked(conn, doc_id, body.expected_version), body)
    finally:
        conn.close()
    _guard_issue(c, body)
    try:
        pdf = render_pdf(c["doc"], c["lines"], _me()["ogrnip"])   # до транзакции: рендер долгий
    except Exception:
        log.exception("closing doc %s: PDF не собрался", doc_id)
        raise HTTPException(502, "PDF не собрался — документ не выпущен, номер не занят")
    conn = _open(write=True)
    try:
        d = _checked(conn, doc_id, body.expected_version)
        c = _issue_check(conn, d, body)
        _guard_issue(c, body)
        new = c["doc"]
        conn.execute("UPDATE closing_docs SET status = 'issued', number = ?, number_key = ?, doc_date = ?, payload_hash = ?, "
                     "issued_at = datetime('now'), issued_by = ? WHERE id = ?",
                     (new["number"], number_key(new["number"]), new["doc_date"],
                      _payload_hash({**new, "number_key": number_key(new["number"])}, c["lines"]), current_actor.get(), doc_id))
        _add_file(conn, new, "issued", f"{_name(new)}.pdf".replace("/", "-"), pdf)
        _touch(conn, doc_id)
        audit(conn, "closing_doc", doc_id, "approve", f"Выпущен {_name(new)}, {_rub(new['total'])}", before_row=_snapshot(conn, d))
        conn.commit()
        return {**_full(conn, doc_id), "warnings": c["warnings"]}
    except sqlite3.IntegrityError:
        _fail(409, "number_taken", "номер только что занял другой документ")
    finally:
        conn.close()


def _guard_issue(c: dict, body: IssueIn):
    if c["errors"]:
        _fail(409, "cannot_issue", "выпустить нельзя: " + "; ".join(c["errors"]), errors=c["errors"])
    if body.preview_key != c["preview_key"]:
        _fail(409, "preview_changed", "предпросмотр выпуска устарел или не сделан — посмотри его заново")


# ─── аннулирование ────────────────────────────────────────────────────────────

@router.post("/{doc_id}/void")
def void_doc(doc_id: str, body: ReasonIn):
    """Убрать ошибочную запись из реестра (обратимо). Номер выпущенного остаётся занятым."""
    conn = _open(write=True)
    try:
        d = _checked(conn, doc_id, body.expected_version)
        if d["status"] == "void":
            _fail(409, "already_void", "документ уже аннулирован")
        before = _snapshot(conn, d)
        conn.execute("UPDATE closing_docs SET status = 'void', void_reason = ? WHERE id = ?", (body.reason.strip(), doc_id))
        _touch(conn, doc_id)
        audit(conn, "closing_doc", doc_id, "status", f"Аннулирован {_name(d)}: {body.reason.strip()}", before_row=before)
        conn.commit()
        return _full(conn, doc_id)
    finally:
        conn.close()


@router.post("/{doc_id}/restore")
def restore_doc(doc_id: str, body: VersionIn):
    conn = _open(write=True)
    try:
        d = _checked(conn, doc_id, body.expected_version)
        if d["status"] != "void":
            _fail(409, "not_void", "документ не аннулирован")
        status = "issued" if d["issued_at"] else "draft" if d["source"] == "firma" else "registered"
        if status != "draft":
            twin = _same_number(conn, d, exclude=doc_id)
            if twin:
                _fail(409, "number_taken", f"номер уже у другого документа: {_name(twin)}", existing_id=twin["id"])
        conn.execute("UPDATE closing_docs SET status = ?, void_reason = NULL WHERE id = ?", (status, doc_id))
        _touch(conn, doc_id)
        audit(conn, "closing_doc", doc_id, "status", f"Возвращён {_name(d)}", before_row=d)
        conn.commit()
        return _full(conn, doc_id)
    except sqlite3.IntegrityError:
        _fail(409, "duplicate", "внешний ID или номер уже у другого документа")
    finally:
        conn.close()


# ─── связи с заказами ─────────────────────────────────────────────────────────

def _linkable(d: dict):
    if d["status"] == "void":
        _fail(409, "doc_void", "документ аннулирован")


@router.post("/{doc_id}/links", status_code=201)
def add_link(doc_id: str, body: LinkAdd):
    """Доля документа на заказ. Уже есть доля этого заказа — меняется её сумма (прежняя остаётся снятой)."""
    conn = _open(write=True)
    try:
        d = _checked(conn, doc_id, body.expected_version)
        _linkable(d)
        o = resolve_order(conn, body.order)
        if not o:
            _fail(404, "order_not_found", f"заказ «{body.order}» не найден")
        links = _links_of(conn, doc_id)
        old = next((x for x in links if x["order_id"] == o["id"]), None)
        others = [x["amount"] for x in links if x["order_id"] != o["id"]]
        amount = _r(d["total"] - sum(others)) if body.amount is None else _r(body.amount)
        _check_shares(d["total"], others + [amount])
        before = _snapshot(conn, d)
        if old:
            _remove(conn, old["id"], f"доля изменена на {_rub(amount)}")
        _write_links(conn, doc_id, [{"order_id": o["id"], "amount": amount, "note": _clean(body.note)}])
        _touch(conn, doc_id)
        audit(conn, "closing_doc", doc_id, "link", f"{_name(d)} → {o['number']}: "
              + (f"{_rub(old['amount'])} → " if old else "") + _rub(amount), before_row=before)
        conn.commit()
        return {**_full(conn, doc_id), "coverage": _coverage(conn, o["id"])}
    finally:
        conn.close()


def _remove(conn, link_id: str, reason: str):
    conn.execute("UPDATE closing_doc_links SET removed_at = datetime('now'), removed_by = ?, removed_reason = ? WHERE id = ?",
                 (current_actor.get(), reason, link_id))


def _link(conn, doc_id: str, link_id: str) -> dict:
    x = next((x for x in _links_of(conn, doc_id, removed=True) if x["id"] == link_id), None)
    if not x:
        raise HTTPException(404, "связь не найдена")
    return x


@router.post("/{doc_id}/links/{link_id}/remove")
def remove_link(doc_id: str, link_id: str, body: ReasonIn):
    conn = _open(write=True)
    try:
        d = _checked(conn, doc_id, body.expected_version)
        x = _link(conn, doc_id, link_id)
        if x["removed_at"]:
            _fail(409, "already_removed", "связь уже снята")
        before = _snapshot(conn, d)
        _remove(conn, link_id, body.reason.strip())
        _touch(conn, doc_id)
        audit(conn, "closing_doc", doc_id, "unlink", f"{_name(d)}: снята связь с {x['order_number'] or 'удалённым заказом'} "
              f"({_rub(x['amount'])}) — {body.reason.strip()}", before_row=before)
        conn.commit()
        return _full(conn, doc_id)
    finally:
        conn.close()


@router.post("/{doc_id}/links/{link_id}/restore")
def restore_link(doc_id: str, link_id: str, body: VersionIn):
    conn = _open(write=True)
    try:
        d = _checked(conn, doc_id, body.expected_version)
        _linkable(d)
        x = _link(conn, doc_id, link_id)
        live = _links_of(conn, doc_id)
        if not x["removed_at"]:
            _fail(409, "not_removed", "связь не снята")
        if not x["order_number"]:
            _fail(409, "order_deleted", "заказа этой связи больше нет")
        if any(y["order_id"] == x["order_id"] for y in live):
            _fail(409, "already_linked", "у заказа уже есть действующая доля в этом документе")
        _check_shares(d["total"], [y["amount"] for y in live] + [x["amount"]])
        before = _snapshot(conn, d)
        conn.execute("UPDATE closing_doc_links SET removed_at = NULL, removed_by = NULL, removed_reason = NULL WHERE id = ?", (link_id,))
        _touch(conn, doc_id)
        audit(conn, "closing_doc", doc_id, "link", f"{_name(d)}: возвращена связь с {x['order_number']} ({_rub(x['amount'])})", before_row=before)
        conn.commit()
        return _full(conn, doc_id)
    finally:
        conn.close()


# ─── архив файлов ─────────────────────────────────────────────────────────────

def _attach(doc_id: str, expected: int, role: str, name: str, data: bytes) -> dict:
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext not in FILE_EXT:
        raise HTTPException(400, f"тип файла .{ext} не принимается; можно: {', '.join(sorted(FILE_EXT))}")
    if not data or len(data) > MAX_FILE:
        raise HTTPException(400, "файл пустой или больше 30 МБ")
    conn = _open(write=True)
    try:
        d = _checked(conn, doc_id, expected)
        _linkable(d)
        sha = hashlib.sha256(data).hexdigest()
        r = conn.execute("SELECT d.* FROM closing_doc_files f JOIN closing_docs d ON d.id = f.doc_id "
                         "WHERE f.sha256 = ? AND (d.status <> 'void' OR d.id = ?)", (sha, doc_id)).fetchone()
        if r:
            _fail(409, "file_exists", f"этот файл уже подшит: {_name(dict(r))}", existing_id=r["id"])
        fid = _add_file(conn, d, role, name, data)
        _touch(conn, doc_id)
        audit(conn, "closing_doc", doc_id, "update", f"{_name(d)}: подшит файл {safe_filename(name)}")
        conn.commit()
        return {**_full(conn, doc_id), "file_id": fid}
    finally:
        conn.close()


@router.post("/{doc_id}/files", status_code=201)
def upload_file(doc_id: str, expected_version: int = Form(...),
                role: Literal["original", "signed", "other"] = Form("original"), file: UploadFile = File(...)):
    return _attach(doc_id, expected_version, role, file.filename or "file", file.file.read(MAX_FILE + 1))


@router.post("/{doc_id}/server-file", status_code=201)
def attach_server_file(doc_id: str, body: ServerFileIn):
    """Подшить файл, который агент уже сделал на сервере (акты фин-агента). Копия, оригинал не трогаем."""
    p = Path(body.path).resolve()
    if not any(p.is_relative_to(r.resolve()) for r in SERVER_ROOTS):
        raise HTTPException(400, "файл можно взять только из " + ", ".join(map(str, SERVER_ROOTS)))
    if not p.is_file():
        raise HTTPException(404, "файла по этому пути нет")
    if p.stat().st_size > MAX_FILE:
        raise HTTPException(400, "файл больше 30 МБ")
    return _attach(doc_id, body.expected_version, body.role, p.name, p.read_bytes())


def _open_export_dir(root: str, sub: str) -> int:
    """Дескриптор каталога выгрузки. Пишем под root в каталог агента, поэтому по ссылкам не ходим."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(root, flags)
    for part in Path(sub).parts:
        try:
            nxt = os.open(part, flags, dir_fd=fd)
        finally:
            os.close(fd)
        fd = nxt
    return fd


def _same_file(dirfd: int, name: str, data: bytes) -> bool:
    """Лежит ли под этим именем обычный файл с тем же содержимым."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dirfd)
    except OSError:
        return False
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        return stat.S_ISREG(st.st_mode) and st.st_size == len(data) and f.read(len(data) + 1) == data


def _export(dirfd: int, name: str, data: bytes) -> bool:
    """Положить файл без перезаписи (link не затирает). False — такой же уже лежит."""
    tmp = f".{uuid.uuid4().hex}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dirfd)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            owner = os.fstat(dirfd)
            os.fchown(f.fileno(), owner.st_uid, owner.st_gid)
            os.fsync(f.fileno())
        try:
            os.link(tmp, name, src_dir_fd=dirfd, dst_dir_fd=dirfd, follow_symlinks=False)
            created = True
        except FileExistsError:
            created = False
    finally:
        os.unlink(tmp, dir_fd=dirfd)
    if not _same_file(dirfd, name, data):
        if created:
            _fail(500, "export_mismatch", "записанный файл не сошёлся с архивом по SHA256 — не используй его")
        _fail(409, "export_exists", f"в каталоге уже лежит другой файл {name} — не перезаписан")
    return created


@router.post("/{doc_id}/files/{file_id}/export")
def export_file(doc_id: str, file_id: str, request: Request, x_firma_client: Optional[str] = Header(None)):
    """Копия выпущенного PDF в закрытый каталог агента. Реестр не меняется, путь клиент не выбирает."""
    target = EXPORT_DIRS.get(x_firma_client or "")
    if not target or not getattr(request.state, "service_token", False):
        _fail(403, "export_forbidden", "для этого клиента каталог выгрузки не заведён")
    conn = _open()
    try:
        d = _row(conn, doc_id)
        f = conn.execute("SELECT * FROM closing_doc_files WHERE id = ? AND doc_id = ?", (file_id, doc_id)).fetchone()
    finally:
        conn.close()
    if not f:
        raise HTTPException(404, "у этого документа нет такого файла")
    if d["status"] != "issued" or f["role"] != "issued" or not f["filename"].lower().endswith(".pdf"):
        _fail(409, "not_issued_pdf", "выгружается только PDF, созданный при выпуске действующего документа")
    try:
        data = Path(f["path"]).read_bytes()
    except OSError:
        raise HTTPException(404, "файла нет в архиве")
    if hashlib.sha256(data).hexdigest() != f["sha256"]:
        _fail(409, "archive_mismatch", "файл в архиве не сходится с SHA256 реестра — выгрузка остановлена")
    root, sub = target
    name = f"{f['sha256'][:12]}_{safe_filename(f['filename'])}"
    folder = Path(root) / sub
    try:
        dirfd = _open_export_dir(root, sub)
    except OSError:
        _fail(409, "export_dir_missing", f"нет каталога {folder} (или на пути ссылка) — создай его: mkdir -p, права 700")
    try:
        created = _export(dirfd, name, data)
    except OSError:
        log.exception("closing doc %s: выгрузка файла %s", doc_id, file_id)
        _fail(500, "export_failed", "файл не записан в каталог выгрузки")
    finally:
        os.close(dirfd)
    log.info("closing doc %s: файл %s выгружен клиенту %s (created=%s)", doc_id, file_id, x_firma_client, created)
    return {"doc_id": doc_id, "file_id": file_id, "document": _name(d), "path": str(folder / name), "bytes": len(data),
            "sha256": f["sha256"], "sha256_verified": True, "already_exported": not created}


@files_router.get("/files/{file_id}", dependencies=[Depends(file_auth)])
def get_file(file_id: str, download: int = 0):
    conn = _open()
    try:
        f = conn.execute("SELECT * FROM closing_doc_files WHERE id = ?", (file_id,)).fetchone()
    finally:
        conn.close()
    if not f or not Path(f["path"]).exists():
        raise HTTPException(404, "файл не найден")
    # Открывается во вкладке только pdf/картинка: чужой xml со стилями исполнился бы в нашем домене
    mime = INLINE.get(f["filename"].rsplit(".", 1)[-1].lower())
    return FileResponse(f["path"], media_type=mime or "application/octet-stream", filename=f["filename"],
                        content_disposition_type="inline" if mime and not download else "attachment",
                        headers={"X-Content-Type-Options": "nosniff"})


@files_router.get("/{doc_id}/draft.pdf", dependencies=[Depends(file_auth)])
def draft_pdf(doc_id: str):
    """Черновик на просмотр — с водяным знаком, в архив не попадает."""
    conn = _open()
    try:
        d, lines = _row(conn, doc_id), _lines_of(conn, doc_id)
    finally:
        conn.close()
    if d["status"] != "draft":
        raise HTTPException(409, "документ не черновик — открой файл из архива")
    try:
        return Response(render_pdf(d, lines, _me()["ogrnip"], draft=True), media_type="application/pdf")
    except Exception:
        log.exception("closing doc %s: черновик PDF не собрался", doc_id)
        raise HTTPException(502, "PDF не собрался")

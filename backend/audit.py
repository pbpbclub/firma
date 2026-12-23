"""Журнал изменений через веб (A1, спека ЛЕСКОВО 04.08.2026).

Одна обёртка на весь бэкенд — иначе половина эндпоинтов журнал забудет.
НЕ коммитит: запись уходит в транзакцию вызывающего и откатывается вместе
с ней — журнал не может разойтись с данными.

Актора кладёт auth.get_current_user в contextvar на каждом запросе; фоновые
вызовы без запроса (миграции, скрипты) пишутся как 'system'. Журнал агентов
(tools/audit.py, отдельная база) этим не заменяется: он про их действия,
этот — про правки людей через веб.
"""
import json
import uuid
from contextvars import ContextVar
from typing import Optional
from urllib.parse import unquote

current_actor: ContextVar[str] = ContextVar("current_actor", default="system")

# «По чьей просьбе» (этап 2 прав бухгалтера, 23.12.2026): за одним сервисным входом стоят
# разные люди. Заголовок X-Firma-On-Behalf, значение — UTF-8 в percent-encoding (в HTTP-заголовке
# кириллицы нет). Кладёт auth.get_current_user и ТОЛЬКО для сервисного токена; это подпись
# в журнале, прав она не даёт.
ON_BEHALF_HEADER = "X-Firma-On-Behalf"
current_on_behalf: ContextVar[Optional[str]] = ContextVar("current_on_behalf", default=None)


def clean_on_behalf(raw: Optional[str]) -> Optional[str]:
    """Заголовок → имя: раскодировать, убрать управляющие символы, не длиннее 80."""
    text = "".join(ch if ch.isprintable() else " " for ch in unquote(raw or ""))
    return " ".join(text.split())[:80].strip() or None


def changed_fields(before, new: dict) -> list[str]:
    """Какие из присланных полей действительно меняются. Форма шлёт все поля разом —
    пересохранение без правок в журнал не пишем."""
    old = dict(before)
    return sorted(k for k, v in new.items() if old.get(k) != v)


def audit(conn, entity_type: str, entity_id, action: str, summary: str,
          before_row=None) -> None:
    """Записать событие в audit_log на переданном соединении.

    action: create | update | delete | status | link | unlink | approve.
    before_row — sqlite3.Row или dict строки ДО изменения (полный снимок, не
    diff: проще код, надёжнее восстановление); для create — None.
    """
    changes = None
    if before_row is not None:
        changes = json.dumps(dict(before_row), ensure_ascii=False, default=str)
    conn.execute(
        """INSERT INTO audit_log (id, actor, entity_type, entity_id, action, summary, changes, on_behalf, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))""",
        (str(uuid.uuid4()), current_actor.get(), entity_type,
         str(entity_id) if entity_id is not None else None, action, summary, changes,
         current_on_behalf.get()),
    )

#!/usr/bin/env python3
"""stdio ↔ HTTP мост к MCP Фирмы (firma-mcp, 127.0.0.1:8031) для клиентов вне сервера.

Конструктор на маке (12.12.2026) запускает его через ssh как stdio-сервер MCP:
    FIRMA_MCP_KEY=… python3 firma_mcp_client.py hetzner     # tools/firma_mcp_client.py, с 18.12.2026
(прежняя связка `sh -c '{ printf …; cat; } | ssh …'` не замечала обрыва ssh — вызов висел 30 минут)
ПЕРВАЯ строка stdin — ключ доступа (не в argv: аргументы видны всем в ps). Дальше — JSON-RPC
построчно, как в stdio-транспорте MCP; каждое сообщение уходит POST'ом, ответ — строкой в stdout.
Права решает сам firma-mcp по ключу (SCOPED_KEYS в firma_mcp.py) — мост ничего не фильтрует.
Только stdlib: на сервере запускается системным python3.
"""
import json
import sys
import urllib.error
import urllib.request

URL = "http://127.0.0.1:8031/mcp"
TIMEOUT = 40   # с; сам firma-mcp ждёт API по 15 с на запрос. Меньше предела firma_mcp_client (60)


def reply_error(msg, text):
    if isinstance(msg, dict) and msg.get("id") is not None:
        out = {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32603, "message": text}}
        sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
        sys.stdout.flush()


def main():
    key = sys.stdin.readline().strip()
    if not key:
        sys.stderr.write("firma_mcp_bridge: первая строка stdin должна быть ключом доступа\n")
        return 2
    headers = {"Authorization": "Bearer " + key, "Content-Type": "application/json",
               "Accept": "application/json, text/event-stream"}
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        req = urllib.request.Request(URL, data=line.encode(), headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                body = resp.read().decode()
        except urllib.error.HTTPError as exc:
            text = "доступ запрещён: неверный ключ" if exc.code == 401 else f"firma-mcp ответил {exc.code}"
            reply_error(msg, text)
            continue
        except Exception as exc:  # сеть/таймаут — модели честный отказ, мост живёт дальше
            reply_error(msg, f"firma-mcp не ответил ({type(exc).__name__}, предел {TIMEOUT} с). Поиск можно повторить; "
                             "если это была запись — исход неизвестен, сначала проверь её в Фирме.")
            continue
        if body.strip():
            sys.stdout.write(body.strip() + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())

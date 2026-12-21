#!/usr/bin/env python3
"""MCP Фирмы для клиента вне сервера (мак Конструктора): stdio ↔ ssh ↔ firma_mcp_bridge.py.

Заменяет `sh -c '{ printf …; cat; } | ssh …'` (18.12.2026): у той связки при обрыве ssh `cat` и `sh`
держали stdout открытым — клиент MCP не видел обрыва и ждал 30 минут, а следующий вызов падал
«Connection closed». Здесь обрыв и таймаут — понятная ошибка на запрос, следующий запрос сам
открывает новый ssh (firma-mcp без сессий, повторный initialize не нужен).

    FIRMA_MCP_KEY=… python3 firma_mcp_client.py [ssh-хост, по умолчанию hetzner]

Сам запросы НЕ повторяет: запись могла дойти до сервера. Только stdlib, Python 3.9+.
FIRMA_MCP_TIMEOUT — предел ожидания ответа, с (60; больше предела моста — 40).
Мост последователен (один POST за раз, ответы по порядку), поэтому предел отсчитывается от НАЧАЛА
обработки — с момента, когда запрос стал первым неотвеченным на этом соединении, а не от отправки:
запрос в очереди за медленным соседом иначе получал ложный таймаут и рвал всё соединение.
"""
import json
import os
import subprocess
import sys
import threading

TIMEOUT = float(os.environ.get("FIRMA_MCP_TIMEOUT", "60"))
REMOTE = "python3 /opt/ai-os/tools/firma_mcp_bridge.py"
SSH = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=10",
       "-o", "ServerAliveCountMax=2", "-o", "ControlMaster=no", "-o", "ControlPath=none"]
UNKNOWN = (" Поиск можно просто повторить. Если это была запись — исход неизвестен: сначала найди "
           "её в Фирме, не создавай повторно вслепую.")

lock = threading.RLock()   # link, pending и stdout
link = None
pending = {}               # id запроса -> [ssh-процесс, таймер|None]; порядок вставки = порядок отправки
TIMEOUT_TEXT = (f"Сервер Фирмы не ответил за {TIMEOUT:g} с, соединение сброшено. "
                "Следующий вызов подключится заново." + UNKNOWN)


def emit(line):
    with lock:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


def fail(msg_id, text):
    """Ответить ошибкой, если на запрос ещё не ответили."""
    with lock:
        entry = pending.pop(msg_id, None)
        if entry is None:
            return
        if entry[1] is not None:
            entry[1].cancel()
        emit(json.dumps({"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32603, "message": text}},
                        ensure_ascii=False))


def arm_head(proc):
    """Запустить предел у первого неотвеченного запроса соединения: мост взялся именно за него.
    Стоящие за ним ждут без таймера — их очередь ещё не дошла."""
    with lock:
        for msg_id, entry in pending.items():
            if entry[0] is proc:
                if entry[1] is None:
                    entry[1] = threading.Timer(TIMEOUT, expire, (msg_id, proc))
                    entry[1].daemon = True
                    entry[1].start()
                return


def expire(msg_id, proc):
    """Предел вышел у запроса, который мост обрабатывает. Ответ мог прийти в ту же долю секунды —
    тогда таймер уже отменён, но поток успел стартовать: соединение не рвём."""
    with lock:
        if msg_id not in pending:
            return
    drop(proc, TIMEOUT_TEXT)


def drop(proc, text):
    """Связь потеряна: закрыть ssh, ответить ошибкой на всё, что через него ушло."""
    global link
    with lock:
        if link is proc:
            link = None
        for msg_id in [i for i, (p, _) in pending.items() if p is proc]:
            fail(msg_id, text)
    proc.kill()


def read_answers(proc):
    for raw in proc.stdout:
        line = raw.decode("utf-8", "replace").strip()
        try:
            msg = json.loads(line)
        except ValueError:
            continue            # приветствие ssh и прочий не-JSON в протокол не пускаем
        if not isinstance(msg, dict):
            continue
        with lock:
            if "method" not in msg:
                entry = pending.pop(msg.get("id"), None)
                if entry is None:
                    continue    # на этот запрос уже ответили ошибкой
                if entry[1] is not None:
                    entry[1].cancel()
            emit(line)
            arm_head(proc)      # следующий в очереди начал обрабатываться сейчас
    code = proc.wait()
    drop(proc, f"Связь с сервером Фирмы оборвалась (ssh, код {code}). Следующий вызов подключится заново." + UNKNOWN)


def connect(key, host):
    global link
    if link is None or link.poll() is not None:
        link = subprocess.Popen(SSH + [host, REMOTE], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        threading.Thread(target=read_answers, args=(link,), daemon=True).start()
        link.stdin.write(key.encode() + b"\n")
    return link


def main():
    key = os.environ.get("FIRMA_MCP_KEY", "").strip()
    if not key:
        sys.stderr.write("firma_mcp_client: нет FIRMA_MCP_KEY\n")
        return 2
    host = sys.argv[1] if len(sys.argv) > 1 else "hetzner"
    for raw in sys.stdin.buffer:
        try:
            msg = json.loads(raw)
        except ValueError:
            continue
        msg_id = msg.get("id") if isinstance(msg, dict) and "method" in msg else None
        proc = None
        try:
            with lock:
                proc = connect(key, host)
                if msg_id is not None:
                    pending[msg_id] = [proc, None]
                    arm_head(proc)   # таймер стартует, только если впереди никого нет
            proc.stdin.write(raw.rstrip(b"\r\n") + b"\n")
            proc.stdin.flush()
        except OSError as exc:
            if proc is not None:
                drop(proc, f"Не удалось отправить запрос на сервер Фирмы ({type(exc).__name__})." + UNKNOWN)
            else:
                sys.stderr.write(f"firma_mcp_client: ssh не запустился: {exc}\n")
                return 1
    # stdin закрыт: даём мосту дочитать и ответить, ждём не дольше таймаута
    proc = link
    if proc is not None:
        try:
            proc.stdin.close()
            proc.wait(TIMEOUT)
        except (OSError, subprocess.TimeoutExpired):
            proc.kill()
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Токен стенда аудита MCP — только штатным сервисным токеном (учёт, срок, отзыв).

    python3 tools/mcp_audit/tok.py [--sub EMAIL] [--days N] [--out PATH]

Выпускает через backend/scripts/service_token.py issue (запись в auth.db.service_tokens,
agent=yos — аудит шёл поручением YOS), кладёт токен в файл с правами 0600 и НЕ печатает
его. Печатает только jti — по нему токен отзывается после прогона:
    python3 backend/scripts/service_token.py revoke <jti>
"""
import argparse
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / "backend" / "scripts" / "service_token.py"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sub", default="yuranek@pbpb.club", help="учётка, чьи права получит токен")
    ap.add_argument("--days", type=int, default=1, help="срок жизни, дней (по умолчанию 1)")
    ap.add_argument("--out", default="/tmp/mcpaudit/token", help="куда положить токен")
    a = ap.parse_args()

    r = subprocess.run([sys.executable, str(CLI), "issue", "--agent", "yos", "--sub", a.sub,
                        "--days", str(a.days), "--note", "mcp audit stand"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit(r.stderr.strip() or r.stdout.strip() or "service_token.py issue упал")
    token = r.stdout.strip()

    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(token)
    os.chmod(out, 0o600)
    # stderr service_token.py — строка «jti: … срок: …», сам токен не печатаем.
    print(r.stderr.strip(), file=sys.stderr)
    print(f"токен записан в {out} (0600); после прогона отозвать: "
          f"python3 {CLI} revoke <jti>", file=sys.stderr)


if __name__ == "__main__":
    main()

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
import stat
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / "backend" / "scripts" / "service_token.py"


def _private_dir(d: Path) -> None:
    """Каталог под секрет — только свой и 0700. Чужой или symlink — отказ (code_rules:225):
    иначе на общем /tmp заранее созданный кем-то /tmp/mcpaudit отдаёт ему токен.
    Права существующего каталога не меняем: от root это мог бы быть сам /tmp, от claude-runner — репо."""
    try:
        os.mkdir(d, 0o700)
    except FileExistsError:
        pass
    st = os.lstat(d)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise RuntimeError(f"{d} — не каталог (symlink?), писать туда секрет нельзя")
    if st.st_uid != os.getuid():
        raise RuntimeError(f"{d} принадлежит uid {st.st_uid}, не мне — выбери другой --out")
    mode = stat.S_IMODE(st.st_mode)
    if mode & 0o077:
        raise RuntimeError(f"{d} открыт другим (права {mode:04o}) — укажи --out в новом каталоге; "
                           f"если каталог только под стенд, закрой его сам: chmod 700 {d}")


def _write_secret(path: Path, data: str) -> None:
    """Файл создаётся заново с O_EXCL|O_NOFOLLOW в уже проверенном приватном каталоге."""
    try:
        os.unlink(path)  # старый токен прошлого прогона; каталог 0700 — подменить его некому
    except FileNotFoundError:
        pass
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(data)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sub", default="yuranek@pbpb.club", help="учётка, чьи права получит токен")
    ap.add_argument("--days", type=int, default=1, help="срок жизни, дней (по умолчанию 1)")
    ap.add_argument("--out", default="/tmp/mcpaudit/token", help="куда положить токен")
    a = ap.parse_args()

    out = Path(a.out)
    try:
        _private_dir(out.parent)
    except (OSError, RuntimeError) as e:
        sys.exit(f"каталог для токена непригоден: {e}")

    r = subprocess.run([sys.executable, str(CLI), "issue", "--agent", "yos", "--sub", a.sub,
                        "--days", str(a.days), "--note", "mcp audit stand"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit(r.stderr.strip() or r.stdout.strip() or "service_token.py issue упал")
    token = r.stdout.strip()

    try:
        _write_secret(out, token)
    except (OSError, RuntimeError) as e:
        sys.exit(f"токен выпущен, но не записан: {e}\n"
                 f"отзови его: python3 {CLI} revoke <jti из строки ниже>\n{r.stderr.strip()}")
    # stderr service_token.py — строка «jti: … срок: …», сам токен не печатаем.
    print(r.stderr.strip(), file=sys.stderr)
    print(f"токен записан в {out} (0600); после прогона отозвать: "
          f"python3 {CLI} revoke <jti>", file=sys.stderr)


if __name__ == "__main__":
    main()

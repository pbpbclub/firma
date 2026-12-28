from typing import Optional

from fastapi import APIRouter, HTTPException, Depends
from pydantic import BaseModel, EmailStr, Field
from auth import (
    get_db, get_current_user, create_token, create_user, pwd_ctx,
    create_service_token, SERVICE_AGENTS, find_user,
)

router = APIRouter()


def _guard_owner(target_email: str, current) -> None:
    """Учёткой владельца распоряжается только он сам (28.12.2026). Роли мало: администраторов
    двое, а сброс пароля, токен или тёзка по почте открывали личные финансы (privacy.py)."""
    from privacy import is_owner
    if is_owner(target_email) and not is_owner(current):
        raise HTTPException(status_code=403, detail="Учёткой владельца распоряжается только сам владелец")


class LoginRequest(BaseModel):
    email: str
    password: str


class CreateUserRequest(BaseModel):
    email: str
    name: str
    password: str
    role: str = "viewer"


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str


@router.post("/login")
def login(body: LoginRequest):
    conn = get_db()
    try:
        user = find_user(conn, body.email)
        if not user or not pwd_ctx.verify(body.password, user["password_hash"]):
            raise HTTPException(status_code=401, detail="Неверный email или пароль")
        token = create_token(user["email"])
        from privacy import is_owner
        return {
            "token": token,
            "user": {"email": user["email"], "name": user["name"], "role": user["role"],
                     "is_owner": is_owner(user)},
        }
    finally:
        conn.close()


@router.get("/me")
def me(user=Depends(get_current_user)):
    # is_owner ВЫЧИСЛЯЕТСЯ (privacy.py), в auth.db его нет: иначе admin выдал бы
    # его себе через заведение пользователя. Фронту он нужен только чтобы не
    # рисовать лишние пункты меню — защита остаётся на сервере.
    from privacy import is_owner
    return {"email": user["email"], "name": user["name"], "role": user["role"],
            "is_owner": is_owner(user)}


@router.get("/users")
def list_users(current=Depends(get_current_user)):
    if current["role"] != "admin":
        raise HTTPException(status_code=403, detail="Только для администратора")
    conn = get_db()
    try:
        rows = conn.execute("SELECT id, email, name, role, created_at FROM users").fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


@router.post("/users")
def add_user(body: CreateUserRequest, current=Depends(get_current_user)):
    if current["role"] != "admin":
        raise HTTPException(status_code=403, detail="Только для администратора")
    _guard_owner(body.email, current)
    ok = create_user(body.email, body.name, body.password, body.role)
    if not ok:
        raise HTTPException(status_code=400, detail="Email уже занят")
    return {"ok": True}


class ResetPasswordRequest(BaseModel):
    new_password: str


@router.post("/users/{user_id}/reset-password")
def reset_password(user_id: int, body: ResetPasswordRequest, current=Depends(get_current_user)):
    """Админский сброс чужого пароля: bcrypt не восстанавливается, «напомнить
    пароль» невозможно в принципе — только выдать новый."""
    if current["role"] != "admin":
        raise HTTPException(status_code=403, detail="Только для администратора")
    if len(body.new_password) < 8:
        raise HTTPException(status_code=400, detail="Пароль короче 8 символов")
    conn = get_db()
    try:
        r = conn.execute("SELECT id, email FROM users WHERE id = ?", (user_id,)).fetchone()
        if not r:
            raise HTTPException(status_code=404, detail="Пользователь не найден")
        _guard_owner(r["email"], current)
        conn.execute("UPDATE users SET password_hash = ? WHERE id = ?",
                     (pwd_ctx.hash(body.new_password), user_id))
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


@router.delete("/users/{user_id}")
def delete_user(user_id: int, current=Depends(get_current_user)):
    if current["role"] != "admin":
        raise HTTPException(status_code=403, detail="Только для администратора")
    conn = get_db()
    try:
        r = conn.execute("SELECT email FROM users WHERE id = ?", (user_id,)).fetchone()
        if r:
            _guard_owner(r["email"], current)
        conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


@router.post("/change-password")
def change_password(body: ChangePasswordRequest, current=Depends(get_current_user)):
    conn = get_db()
    try:
        user = conn.execute("SELECT * FROM users WHERE email = ?", (current["email"],)).fetchone()
        if not pwd_ctx.verify(body.current_password, user["password_hash"]):
            raise HTTPException(status_code=400, detail="Неверный текущий пароль")
        conn.execute(
            "UPDATE users SET password_hash = ? WHERE email = ?",
            (pwd_ctx.hash(body.new_password), current["email"]),
        )
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


# ── Сервисные токены агентов (ТЗ Юры 05.10.2026) ─────────────────────────────

class ServiceTokenRequest(BaseModel):
    agent: str
    sub: str                      # учётка в users, чьими правами ходит агент
    days: Optional[int] = Field(None, ge=1, le=3650)   # None — бессрочный
    note: Optional[str] = None


def _require_admin(current):
    if current["role"] != "admin":
        raise HTTPException(status_code=403, detail="Только для администратора")


@router.get("/service-tokens")
def list_service_tokens(current=Depends(get_current_user)):
    _require_admin(current)
    conn = get_db()
    try:
        # state считается из ВСЕХ полей, определяющих судьбу токена: истёкший
        # expires_at — такой же «не работает», как отзыв, и человек обязан это
        # видеть здесь, а не по 401 у агента (code_rules 05.10.2026).
        # expires_at пишется в UTC («%Y-%m-%d %H:%M:%S»), datetime('now') — тоже UTC.
        rows = conn.execute(
            "SELECT jti, agent, sub, note, created_at, created_by, expires_at,"
            " revoked_at, revoked_by,"
            " CASE WHEN revoked_at IS NOT NULL THEN 'revoked'"
            "      WHEN expires_at IS NOT NULL AND expires_at <= datetime('now')"
            "           THEN 'expired'"
            "      ELSE 'live' END AS state"
            " FROM service_tokens ORDER BY created_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


@router.post("/service-tokens")
def issue_service_token(body: ServiceTokenRequest, current=Depends(get_current_user)):
    """Токен показывается ОДИН раз, в базе хранится только jti."""
    _require_admin(current)
    if body.agent not in SERVICE_AGENTS:
        raise HTTPException(status_code=400,
                            detail=f"agent: одно из {', '.join(SERVICE_AGENTS)}")
    _guard_owner(body.sub, current)
    conn = get_db()
    try:
        user = find_user(conn, body.sub)
        if not user:
            raise HTTPException(status_code=400, detail=f"Учётки {body.sub} нет в users")
    finally:
        conn.close()
    return create_service_token(body.agent, user["email"], body.days, body.note,
                                created_by=current["email"])


@router.delete("/service-tokens/{jti}")
def revoke_service_token(jti: str, current=Depends(get_current_user)):
    _require_admin(current)
    conn = get_db()
    try:
        t = conn.execute("SELECT sub FROM service_tokens WHERE jti = ?", (jti,)).fetchone()
        if t:
            _guard_owner(t["sub"], current)
        cur = conn.execute(
            "UPDATE service_tokens SET revoked_at = datetime('now'), revoked_by = ?"
            " WHERE jti = ? AND revoked_at IS NULL", (current["email"], jti))
        conn.commit()
        if not cur.rowcount:
            raise HTTPException(status_code=404, detail="Нет живого токена с таким jti")
        return {"ok": True, "jti": jti}
    finally:
        conn.close()

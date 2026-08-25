"""用户账号、邀请码、会话 token 的读写与校验（纯 stdlib，零新依赖）。"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

from .config import DATA_DIR

USERS_FILE = "users.json"
INVITE_FILE = "invite_codes.json"
SECRET_FILE = "secret.key"

_lock = threading.Lock()
PBKDF2_ITERATIONS = 200_000


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _load_json(path: Path, default):
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data is not None:
                return data
        except Exception:
            pass
    return default


def _save_json_locked(path: Path, data) -> None:
    """写入 JSON 文件（调用方须已持有 _lock）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def load_users(data_dir: Path = DATA_DIR) -> dict:
    return _load_json(data_dir / USERS_FILE, {})


def _save_users(data_dir: Path, users: dict) -> None:
    with _lock:
        _save_json_locked(data_dir / USERS_FILE, users)


def load_invite_codes(data_dir: Path = DATA_DIR) -> list:
    return _load_json(data_dir / INVITE_FILE, [])


def _save_invite_codes(data_dir: Path, codes: list) -> None:
    with _lock:
        _save_json_locked(data_dir / INVITE_FILE, codes)


def hash_password(password: str, salt: bytes) -> str:
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return dk.hex()


def verify_password(user: dict, password: str) -> bool:
    try:
        salt = bytes.fromhex(user["salt"])
    except (KeyError, ValueError):
        return False
    expected = hash_password(password, salt)
    return hmac.compare_digest(user.get("password_hash", ""), expected)


def create_user(username: str, password: str, is_admin: bool = False,
                data_dir: Path = DATA_DIR) -> dict:
    username = str(username or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9_]{3,32}", username):
        raise ValueError("用户名须为 3-32 位字母/数字/下划线")
    if len(password) < 6:
        raise ValueError("密码至少 6 位")
    with _lock:
        users = load_users(data_dir)
        if any(u.get("username") == username for u in users.values()):
            raise ValueError("用户名已存在")
        salt = secrets.token_bytes(16)
        uid = uuid.uuid4().hex
        user = {
            "id": uid,
            "username": username,
            "password_hash": hash_password(password, salt),
            "salt": salt.hex(),
            "is_admin": bool(is_admin),
            "created_at": _now(),
        }
        users[uid] = user
        _save_json_locked(data_dir / USERS_FILE, users)
    return user


def find_user(username: str, data_dir: Path = DATA_DIR) -> dict | None:
    username = str(username or "").strip().lower()
    for u in load_users(data_dir).values():
        if u.get("username") == username:
            return u
    return None


def change_password(uid: str, old_password: str, new_password: str,
                    data_dir: Path = DATA_DIR) -> dict:
    """校验原密码后为指定用户设置新密码，返回 {ok, reason?}。"""
    with _lock:
        users = load_users(data_dir)
        user = users.get(uid)
        if not user:
            return {"ok": False, "reason": "账号不存在"}
        if not verify_password(user, str(old_password or "")):
            return {"ok": False, "reason": "原密码错误"}
        if len(str(new_password or "")) < 6:
            return {"ok": False, "reason": "新密码至少 6 位"}
        salt = secrets.token_bytes(16)
        user["salt"] = salt.hex()
        user["password_hash"] = hash_password(new_password, salt)
        _save_json_locked(data_dir / USERS_FILE, users)
    return {"ok": True}


def get_user(uid: str, data_dir: Path = DATA_DIR) -> dict | None:
    return load_users(data_dir).get(uid)


def list_users(data_dir: Path = DATA_DIR) -> list[dict]:
    return list(load_users(data_dir).values())


def delete_user(uid: str, data_dir: Path = DATA_DIR) -> bool:
    with _lock:
        users = load_users(data_dir)
        if uid not in users:
            return False
        del users[uid]
        _save_json_locked(data_dir / USERS_FILE, users)
    return True


def public_user(user: dict) -> dict:
    return {
        "id": user.get("id"),
        "username": user.get("username"),
        "is_admin": bool(user.get("is_admin")),
        "created_at": user.get("created_at"),
    }


def create_invite_code(data_dir: Path = DATA_DIR) -> str:
    code = secrets.token_urlsafe(12)
    with _lock:
        codes = load_invite_codes(data_dir)
        codes.append({"code": code, "created_at": _now(), "used_by": None, "used_at": None, "disabled": False})
        _save_json_locked(data_dir / INVITE_FILE, codes)
    return code


def list_invite_codes(data_dir: Path = DATA_DIR) -> list:
    return load_invite_codes(data_dir)


def consume_invite_code(code: str, uid: str, data_dir: Path = DATA_DIR) -> bool:
    with _lock:
        codes = load_invite_codes(data_dir)
        for c in codes:
            if c.get("code") == code and not c.get("used_by") and not c.get("disabled"):
                c["used_by"] = uid
                c["used_at"] = _now()
                _save_json_locked(data_dir / INVITE_FILE, codes)
                return True
    return False


def disable_invite_code(code: str, data_dir: Path = DATA_DIR) -> bool:
    with _lock:
        codes = load_invite_codes(data_dir)
        for c in codes:
            if c.get("code") == code:
                c["disabled"] = True
                _save_json_locked(data_dir / INVITE_FILE, codes)
                return True
    return False


def delete_invite_code(code: str, data_dir: Path = DATA_DIR) -> bool:
    """真正删除一条邀请码记录（不仅是标记作废）。"""
    with _lock:
        codes = load_invite_codes(data_dir)
        original_len = len(codes)
        codes = [c for c in codes if c.get("code") != code]
        if len(codes) == original_len:
            return False
        _save_json_locked(data_dir / INVITE_FILE, codes)
    return True


def get_or_create_secret(data_dir: Path = DATA_DIR) -> bytes:
    env = os.environ.get("SECRET_KEY", "").strip()
    if env:
        return env.encode("utf-8")
    path = data_dir / SECRET_FILE
    if path.exists():
        return path.read_bytes().strip()
    secret = secrets.token_bytes(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(secret)
    return secret


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    pad = "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s + pad)


def sign_token(uid: str, ttl_days: int = 30) -> str:
    exp = int(time.time()) + int(ttl_days) * 86400
    payload = f"{uid}.{exp}".encode("utf-8")
    sig = hmac.new(get_or_create_secret(), payload, hashlib.sha256).hexdigest()
    return f"{uid}.{exp}.{sig}"


def verify_token(token: str) -> str | None:
    if not token:
        return None
    parts = str(token).split(".")
    if len(parts) != 3:
        return None
    uid, exp_s, sig = parts
    try:
        exp = int(exp_s)
    except ValueError:
        return None
    if exp < time.time():
        return None
    payload = f"{uid}.{exp_s}".encode("utf-8")
    expected = hmac.new(get_or_create_secret(), payload, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig):
        return None
    return uid

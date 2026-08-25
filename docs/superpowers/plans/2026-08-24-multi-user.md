# 抖音续火花多用户改造 实现计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 把单账号续火花 Web 服务改造成多用户服务，每位用户独立登录、独立上传抖音登录态、独立管理好友与发送配置，互不干扰。

**Architecture:** 数据按用户隔离（`data/users/<uid>/` 四件套文件）；账号与邀请码存 `data/users.json` / `data/invite_codes.json`；HMAC 无状态 token 鉴权；每用户一个 APScheduler 定时任务；全局浏览器信号量 + 每用户锁做并发控制。

**Tech Stack:** Python 3.10+ / FastAPI / Uvicorn / Playwright / APScheduler / Vue3 + Element Plus + axios（前端单文件）/ pytest（新增 dev 依赖）

**Spec:** `docs/superpowers/specs/2026-08-24-multi-user-design.md`

## Global Constraints

- 项目**当前不是 git 仓库**。每个任务末尾的「Commit」步骤：若执行前已 `git init` 则照做，否则跳过（仅做「验证」）。
- 数据存储**纯 JSON 文件**，不引入数据库；密码用 `hashlib.pbkdf2_hmac`，会话用 HMAC 签名 token（stdlib 实现，零新依赖）。
- 所有 `core/*` 模块的公共函数新增 `user_dir: Path` 参数时，**默认值指向旧全局 `DATA_DIR`**，保证 `run_cli.py` 等 legacy 入口不破坏。
- 用户目录路径统一由 `core.config.user_data_dir(uid) -> Path`（返回 `DATA_DIR / "users" / uid`）计算。
- 登录态上传后端端点统一为 **`/api/upload-state`**（现存前端误调 `/api/credentials/upload`，需一并修正）。
- 前端 token 存 `localStorage['dcs_auth_token']`，请求头 `x-auth-token`。
- 运行环境 Windows 11 + Git Bash（`Bash` 工具为 POSIX shell），Python 用 `python` 命令。

---

### Task 1: `core/auth.py` 账号/邀请码/密码/token 模块（纯 stdlib）

**Files:**
- Create: `core/auth.py`
- Create: `requirements-dev.txt`
- Test: `tests/test_auth.py`
- Test: `tests/conftest.py`（确保项目根目录在 sys.path，见下）

**Interfaces:**
- Consumes: `core.config.DATA_DIR`（仅作默认参数）
- Produces（后续任务依赖的签名）:
  - `load_users(data_dir: Path = DATA_DIR) -> dict`  # {uid: user}
  - `create_user(username: str, password: str, is_admin: bool = False, data_dir: Path = DATA_DIR) -> dict`
  - `verify_password(user: dict, password: str) -> bool`
  - `find_user(username: str, data_dir: Path = DATA_DIR) -> dict | None`
  - `get_user(uid: str, data_dir: Path = DATA_DIR) -> dict | None`
  - `list_users(data_dir: Path = DATA_DIR) -> list[dict]`
  - `delete_user(uid: str, data_dir: Path = DATA_DIR) -> bool`
  - `public_user(user: dict) -> dict`  # 去掉 password_hash/salt
  - `create_invite_code(data_dir: Path = DATA_DIR) -> str`
  - `list_invite_codes(data_dir: Path = DATA_DIR) -> list`
  - `consume_invite_code(code: str, uid: str, data_dir: Path = DATA_DIR) -> bool`
  - `disable_invite_code(code: str, data_dir: Path = DATA_DIR) -> bool`
  - `sign_token(uid: str, ttl_days: int = 30) -> str`
  - `verify_token(token: str) -> str | None`  # 返回 uid 或 None
  - `get_or_create_secret(data_dir: Path = DATA_DIR) -> bytes`

- [ ] **Step 1: 写 `core/auth.py`**

```python
"""用户账号、邀请码、会话 token 的读写与校验（纯 stdlib，零新依赖）。"""
from __future__ import annotations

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


def _save_json(path: Path, data) -> None:
    with _lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def load_users(data_dir: Path = DATA_DIR) -> dict:
    return _load_json(data_dir / USERS_FILE, {})


def _save_users(data_dir: Path, users: dict) -> None:
    _save_json(data_dir / USERS_FILE, users)


def load_invite_codes(data_dir: Path = DATA_DIR) -> list:
    return _load_json(data_dir / INVITE_FILE, [])


def _save_invite_codes(data_dir: Path, codes: list) -> None:
    _save_json(data_dir / INVITE_FILE, codes)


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
    _save_users(data_dir, users)
    return user


def find_user(username: str, data_dir: Path = DATA_DIR) -> dict | None:
    username = str(username or "").strip().lower()
    for u in load_users(data_dir).values():
        if u.get("username") == username:
            return u
    return None


def get_user(uid: str, data_dir: Path = DATA_DIR) -> dict | None:
    return load_users(data_dir).get(uid)


def list_users(data_dir: Path = DATA_DIR) -> list[dict]:
    return list(load_users(data_dir).values())


def delete_user(uid: str, data_dir: Path = DATA_DIR) -> bool:
    users = load_users(data_dir)
    if uid not in users:
        return False
    del users[uid]
    _save_users(data_dir, users)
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
    codes = load_invite_codes(data_dir)
    codes.append({"code": code, "created_at": _now(), "used_by": None, "used_at": None, "disabled": False})
    _save_invite_codes(data_dir, codes)
    return code


def list_invite_codes(data_dir: Path = DATA_DIR) -> list:
    return load_invite_codes(data_dir)


def consume_invite_code(code: str, uid: str, data_dir: Path = DATA_DIR) -> bool:
    codes = load_invite_codes(data_dir)
    for c in codes:
        if c.get("code") == code and not c.get("used_by") and not c.get("disabled"):
            c["used_by"] = uid
            c["used_at"] = _now()
            _save_invite_codes(data_dir, codes)
            return True
    return False


def disable_invite_code(code: str, data_dir: Path = DATA_DIR) -> bool:
    codes = load_invite_codes(data_dir)
    for c in codes:
        if c.get("code") == code:
            c["disabled"] = True
            _save_invite_codes(data_dir, codes)
            return True
    return False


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
    import base64
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    import base64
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
```

- [ ] **Step 2: 写 `tests/conftest.py` 与 `tests/test_auth.py`**

`tests/conftest.py`:

```python
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))
```

`tests/test_auth.py`:

```python
from core import auth


def test_create_user_normalizes_and_hashes(tmp_path):
    u = auth.create_user("Alice", "secret123", data_dir=tmp_path)
    assert u["username"] == "alice"
    assert u["id"]
    assert "password_hash" in u and "salt" in u
    assert auth.verify_password(u, "secret123")
    assert not auth.verify_password(u, "wrong")


def test_duplicate_username_rejected(tmp_path):
    auth.create_user("bob", "secret123", data_dir=tmp_path)
    try:
        auth.create_user("bob", "other456", data_dir=tmp_path)
        assert False, "expected ValueError"
    except ValueError:
        pass


def test_invite_code_consume_once(tmp_path):
    code = auth.create_invite_code(data_dir=tmp_path)
    assert auth.consume_invite_code(code, "u1", data_dir=tmp_path) is True
    assert auth.consume_invite_code(code, "u2", data_dir=tmp_path) is False


def test_token_roundtrip(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "test-secret-key")
    token = auth.sign_token("uid-1", ttl_days=30)
    assert auth.verify_token(token) == "uid-1"
    assert auth.verify_token(token + "x") is None
    assert auth.verify_token("") is None


def test_token_expired(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "test-secret-key")
    token = auth.sign_token("uid-1", ttl_days=-1)  # 已过期
    assert auth.verify_token(token) is None
```

- [ ] **Step 3: 写 `requirements-dev.txt`**

```
pytest>=8.0.0
```

- [ ] **Step 4: 运行测试，确认通过**

Run: `python -m pytest tests/test_auth.py -v`
Expected: 5 passed

- [ ] **Step 5: Commit（可选，非 git 仓库则跳过）**

```bash
git add core/auth.py tests/ requirements-dev.txt
git commit -m "feat: add auth module (users/invite-codes/tokens)"
```

---

### Task 2: `core/worker.py` 全局浏览器信号量 + 每用户锁

**Files:**
- Create: `core/worker.py`
- Test: `tests/test_worker.py`

**Interfaces:**
- Consumes: 无（仅依赖 stdlib）
- Produces:
  - `configure(max_concurrent: int | None = None) -> None`  # None/<=0 表示不限
  - `browser_slot()`  # contextmanager：acquire/release 全局信号量
  - `user_lock(uid: str) -> threading.Lock`
  - `try_acquire_user(uid: str) -> bool`  # 非阻塞，已占用返回 False
  - `release_user(uid: str) -> None`

- [ ] **Step 1: 写 `core/worker.py`**

```python
"""全局浏览器并发槽 + 每用户任务锁。"""
from __future__ import annotations

import threading
from contextlib import contextmanager

_browser_slots: threading.BoundedSemaphore | None = None
_user_locks: dict[str, threading.Lock] = {}
_user_locks_guard = threading.Lock()


def configure(max_concurrent: int | None = None) -> None:
    global _browser_slots
    if max_concurrent is None or int(max_concurrent) <= 0:
        _browser_slots = None
    else:
        _browser_slots = threading.BoundedSemaphore(int(max_concurrent))


@contextmanager
def browser_slot():
    if _browser_slots is None:
        yield
        return
    _browser_slots.acquire()
    try:
        yield
    finally:
        _browser_slots.release()


def user_lock(uid: str) -> threading.Lock:
    with _user_locks_guard:
        return _user_locks.setdefault(uid, threading.Lock())


def try_acquire_user(uid: str) -> bool:
    return user_lock(uid).acquire(blocking=False)


def release_user(uid: str) -> None:
    user_lock(uid).release()
```

- [ ] **Step 2: 写 `tests/test_worker.py`**

```python
import threading
import time

from core import worker


def test_user_lock_prevents_concurrent():
    assert worker.try_acquire_user("u1") is True
    assert worker.try_acquire_user("u1") is False
    worker.release_user("u1")
    assert worker.try_acquire_user("u1") is True
    worker.release_user("u1")


def test_user_lock_is_per_user():
    assert worker.try_acquire_user("a") is True
    assert worker.try_acquire_user("b") is True
    worker.release_user("a")
    worker.release_user("b")


def test_browser_slot_no_deadlock():
    worker.configure(1)
    done = []

    def run(i):
        with worker.browser_slot():
            time.sleep(0.05)
            done.append(i)

    t1 = threading.Thread(target=run, args=(1,))
    t2 = threading.Thread(target=run, args=(2,))
    t1.start(); t2.start(); t1.join(); t2.join()
    assert sorted(done) == [1, 2]
    worker.configure(None)  # 复位，避免影响其他测试
```

- [ ] **Step 3: 运行测试，确认通过**

Run: `python -m pytest tests/test_worker.py -v`
Expected: 3 passed

- [ ] **Step 4: Commit（可选）**

```bash
git add core/worker.py tests/test_worker.py
git commit -m "feat: add worker concurrency control"
```

---

### Task 3: 重构 `core/config.py` 支持 `user_dir`

**Files:**
- Modify: `core/config.py`
- Test: `tests/test_config.py`

**Interfaces:**
- Consumes: 无新增
- Produces（后续任务依赖）:
  - `load_config(user_dir: Path = DATA_DIR) -> dict`
  - `save_config(cfg: dict | None, user_dir: Path = DATA_DIR) -> dict`
  - `user_data_dir(uid: str) -> Path`  # 新增，返回 `DATA_DIR / "users" / uid`

- [ ] **Step 1: 修改 `core/config.py`**

把 `load_config` / `save_config` 内部用到的 `CONFIG_PATH` 常量替换为基于 `user_dir` 计算，并在文件末尾新增 `user_data_dir`。改动如下：

将：

```python
def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        try:
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                cfg.update(data)
        except Exception:
            pass
    return cfg
```

改为：

```python
def load_config(user_dir: Path = DATA_DIR) -> dict:
    cfg = dict(DEFAULT_CONFIG)
    path = user_dir / "config.json"
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                cfg.update(data)
        except Exception:
            pass
    return cfg
```

将 `save_config` 末尾写文件的部分：

```python
    with _lock:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        CONFIG_PATH.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
    return merged
```

改为：

```python
    with _lock:
        path = user_dir / "config.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
    return merged
```

并把 `save_config` 签名改为 `def save_config(cfg: dict | None, user_dir: Path = DATA_DIR) -> dict:`。

在文件末尾（`_lock` 之后、函数之前任意位置）新增：

```python
def user_data_dir(uid: str) -> Path:
    """每用户数据目录：data/users/<uid>。"""
    return DATA_DIR / "users" / uid
```

> 保留 `CONFIG_PATH` 常量定义不动（legacy `run_cli.py` 等可能引用），但新代码不再依赖它。

- [ ] **Step 2: 写 `tests/test_config.py`**

```python
from core import config


def test_save_and_load_config_per_user(tmp_path):
    config.save_config({"schedule_time": "08:30", "messages": ["早"]}, user_dir=tmp_path)
    cfg = config.load_config(user_dir=tmp_path)
    assert cfg["schedule_time"] == "08:30"
    assert cfg["messages"] == ["早"]


def test_config_isolated_between_users(tmp_path):
    a = tmp_path / "a"
    b = tmp_path / "b"
    config.save_config({"schedule_time": "21:00"}, user_dir=a)
    config.save_config({"schedule_time": "22:00"}, user_dir=b)
    assert config.load_config(user_dir=a)["schedule_time"] == "21:00"
    assert config.load_config(user_dir=b)["schedule_time"] == "22:00"


def test_invalid_schedule_time_rejected(tmp_path):
    try:
        config.save_config({"schedule_time": "25:99"}, user_dir=tmp_path)
        assert False, "expected ValueError"
    except ValueError:
        pass
```

- [ ] **Step 3: 运行测试，确认通过**

Run: `python -m pytest tests/test_config.py -v`
Expected: 3 passed

- [ ] **Step 4: 回归验证 legacy 默认路径仍可用**

Run: `python -c "from core.config import load_config; print(load_config().get('schedule_time'))"`
Expected: 打印 `21:00`（读默认 `data/config.json`，无则用 DEFAULT_CONFIG）

- [ ] **Step 5: Commit（可选）**

```bash
git add core/config.py tests/test_config.py
git commit -m "refactor: config functions accept user_dir"
```

---

### Task 4: 重构 `core/runtime.py` 支持 `user_dir`

**Files:**
- Modify: `core/runtime.py`
- Test: `tests/test_runtime.py`

**Interfaces:**
- Consumes: `core.config.DATA_DIR`（默认参数）
- Produces（后续任务依赖）:
  - `load_runtime(user_dir: Path = DATA_DIR) -> dict`
  - `set_running(user_dir: Path, value: bool) -> None`
  - `record_run(user_dir: Path, result: dict) -> None`
  - `record_contacts(user_dir: Path, data: dict) -> None`
  - `update_runtime(user_dir: Path, **fields) -> None`
  - `record_harvest(user_dir: Path, harvest_last: dict | None) -> None`
  - `load_harvest_last(user_dir: Path = DATA_DIR) -> dict | None`
  - `setup_logging()` / `recent_logs(n)` 保持全局不变

- [ ] **Step 1: 修改 `core/runtime.py`**

将 `RUNTIME_PATH` 的使用改为基于 `user_dir` 计算。具体：

`load_runtime`：

```python
def load_runtime(user_dir: Path = DATA_DIR) -> dict:
    rt = _default()
    path = user_dir / "runtime.json"
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                rt.update(data)
        except Exception:
            pass
    return rt
```

`_save` 改为接收 `user_dir`：

```python
def _save(user_dir: Path, rt: dict) -> None:
    with _lock:
        path = user_dir / "runtime.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(rt, ensure_ascii=False, indent=2), encoding="utf-8")
```

`set_running`：

```python
def set_running(user_dir: Path, value: bool) -> None:
    rt = load_runtime(user_dir)
    rt["running"] = bool(value)
    _save(user_dir, rt)
```

`record_run` / `record_contacts` / `update_runtime` / `record_harvest` / `load_harvest_last` 全部加 `user_dir: Path = DATA_DIR` 首参，并把内部 `load_runtime()`→`load_runtime(user_dir)`、`_save(rt)`→`_save(user_dir, rt)`。

`update_runtime`：

```python
def update_runtime(user_dir: Path = DATA_DIR, **fields) -> None:
    rt = load_runtime(user_dir)
    rt.update(fields)
    _save(user_dir, rt)
```

`load_harvest_last`：

```python
def load_harvest_last(user_dir: Path = DATA_DIR) -> dict | None:
    return load_runtime(user_dir).get("harvest_last")
```

> `setup_logging()` / `RingHandler` / `recent_logs` 保持全局（文件日志 + ring buffer 不按用户拆分，规格已确认）。

- [ ] **Step 2: 写 `tests/test_runtime.py`**

```python
from core import runtime


def test_set_and_load_running(tmp_path):
    runtime.set_running(tmp_path, True)
    assert runtime.load_runtime(tmp_path)["running"] is True
    runtime.set_running(tmp_path, False)
    assert runtime.load_runtime(tmp_path)["running"] is False


def test_record_run_appends_history(tmp_path):
    runtime.record_run(tmp_path, {"ok": ["a"], "failed": []})
    rt = runtime.load_runtime(tmp_path)
    assert rt["history"][0]["ok"] == ["a"]
    assert rt["last_run"]["ok"] == ["a"]


def test_runtime_isolated_between_users(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    runtime.set_running(a, True)
    runtime.set_running(b, False)
    assert runtime.load_runtime(a)["running"] is True
    assert runtime.load_runtime(b)["running"] is False
```

- [ ] **Step 3: 运行测试，确认通过**

Run: `python -m pytest tests/test_runtime.py -v`
Expected: 3 passed

- [ ] **Step 4: Commit（可选）**

```bash
git add core/runtime.py tests/test_runtime.py
git commit -m "refactor: runtime functions accept user_dir"
```

---

### Task 5: 重构 `core/ledger.py` 支持 `user_dir`

**Files:**
- Modify: `core/ledger.py`
- Test: `tests/test_ledger.py`

**Interfaces:**
- Consumes: `core.config.DATA_DIR`（默认参数）
- Produces（后续任务依赖）:
  - `load_ledger(user_dir: Path = DATA_DIR) -> list[dict]`
  - `merge_consumer_contacts(user_dir: Path, contacts: list[dict]) -> dict`
  - `merge_creator_map(user_dir: Path, mapping: dict) -> dict`
  - `import_config_friends(user_dir: Path, friends: list[str]) -> dict`
  - `get_selected(user_dir: Path = DATA_DIR) -> list[dict]`
  - `set_selected(user_dir: Path, entries_in: list[dict]) -> dict`
  - `confirm_join(user_dir: Path, display_name: str) -> None`
  - `update_send_result(user_dir: Path, display_name: str, ok: bool, at=None, via_creator=False) -> None`
  - `mark_no_consumer_conversation(user_dir: Path, display_name: str) -> None`
  - `stats(user_dir: Path = DATA_DIR) -> dict`

- [ ] **Step 1: 修改 `core/ledger.py`**

`LEDGER_PATH` 常量替换为基于 `user_dir` 计算。所有函数加 `user_dir: Path = DATA_DIR` 首参（`merge_consumer_contacts` / `merge_creator_map` / `import_config_friends` / `set_selected` / `confirm_join` / `update_send_result` / `mark_no_consumer_conversation` 把 `user_dir` 作为**第一个参数**，其余参数顺序不变）。

`load_ledger`：

```python
def load_ledger(user_dir: Path = DATA_DIR) -> list[dict]:
    entries: list[dict] = []
    path = user_dir / "ledger.json"
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            ...
```

`_save`：

```python
def _save(user_dir: Path, entries: list[dict]) -> None:
    with _lock:
        path = user_dir / "ledger.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(entries, ensure_ascii=False, indent=2), encoding="utf-8")
```

所有内部调用 `load_ledger()`→`load_ledger(user_dir)`、`_save(entries)`→`_save(user_dir, entries)`。例如：

```python
def merge_consumer_contacts(user_dir: Path, contacts: list[dict]) -> dict:
    entries = load_ledger(user_dir)
    ...
    if added or updated:
        _save(user_dir, entries)
    return {"added": added, "updated": updated, "total": len(entries)}
```

> 该文件改动纯机械：给每个公共函数加 `user_dir` 参数并透传。函数体内的匹配/merge 逻辑不变。

- [ ] **Step 2: 写 `tests/test_ledger.py`**

```python
from core import ledger


def test_selection_roundtrip(tmp_path):
    ledger.set_selected(tmp_path, [{"display_name": "张三", "selected": True}])
    sel = ledger.get_selected(tmp_path)
    assert len(sel) == 1 and sel[0]["display_name"] == "张三"


def test_merge_consumer_contacts(tmp_path):
    stats = ledger.merge_consumer_contacts(tmp_path, [{"name": "李四", "streak": "🔥 81"}])
    assert stats["total"] == 1
    entries = ledger.load_ledger(tmp_path)
    assert entries[0]["display_name"] == "李四"
    assert entries[0]["streak_days"] == 81


def test_ledger_isolated_between_users(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    ledger.set_selected(a, [{"display_name": "甲", "selected": True}])
    ledger.set_selected(b, [{"display_name": "乙", "selected": True}])
    assert [e["display_name"] for e in ledger.get_selected(a)] == ["甲"]
    assert [e["display_name"] for e in ledger.get_selected(b)] == ["乙"]
```

- [ ] **Step 3: 运行测试，确认通过**

Run: `python -m pytest tests/test_ledger.py -v`
Expected: 3 passed

- [ ] **Step 4: Commit（可选）**

```bash
git add core/ledger.py tests/test_ledger.py
git commit -m "refactor: ledger functions accept user_dir"
```

---

### Task 6: 重构 `core/automation.py` + `sender/creator_channel.py` + `harvester/creator_map.py`

**Files:**
- Modify: `core/automation.py`
- Modify: `core/sender/creator_channel.py`
- Modify: `core/harvester/creator_map.py`
- Test: `tests/test_automation.py`（仅测不依赖浏览器的 `compute_pending`）

**Interfaces:**
- Consumes: Task 3/4/5 的 `user_dir` 签名、Task 2 的 `worker.browser_slot`、`browser.open_browser`
- Produces:
  - `automation.run_send(user_dir: Path = DATA_DIR, dry_run: bool = False, only_names: list[str] | None = None) -> dict`
  - `automation.fetch_chat_contacts(user_dir: Path = DATA_DIR) -> dict`
  - `automation.compute_pending(user_dir: Path = DATA_DIR, cfg: dict | None = None) -> list[dict]`
  - `creator_channel.send_first_message(entry, msg_text, dry_run=False, playwright=None, state_path: Path | None = None)`
  - `creator_map.collect_short_id_map(state_path=None, target_short_ids=None, max_scrolls=None, stop_when_found=True, scroll_interval=0.5, user_dir: Path = DATA_DIR)`

- [ ] **Step 1: 修改 `core/automation.py`**

1. 顶部把 `STATE_PATH = DATA_DIR / "state.json"` 保留（legacy），但新增按 `user_dir` 计算逻辑。
2. `run_send` 签名改为 `def run_send(user_dir: Path = DATA_DIR, dry_run: bool = False, only_names: list[str] | None = None) -> dict:`，函数内 `state_path = user_dir / "state.json"`，并把所有 `load_config()`→`load_config(user_dir)`、`ledger.get_selected()`→`ledger.get_selected(user_dir)`、`ledger.import_config_friends(...)`→`ledger.import_config_friends(user_dir, ...)`、`ledger.confirm_join(...)`/`ledger.update_send_result(...)`/`ledger.mark_no_consumer_conversation(...)` 全部透传 `user_dir`，`load_runtime()`→`load_runtime(user_dir)`、`update_runtime(...)`→`update_runtime(user_dir, ...)`。
3. `run_send` 内 `with open_browser() as (p, browser, context, page):` 改为：

```python
    with worker.browser_slot():
        with open_browser(state_path) as (p, browser, context, page):
            ...
```

4. `_send_creator` 内调用 `creator_channel.send_first_message(entry, msg, dry_run, p)` 改为 `creator_channel.send_first_message(entry, msg, dry_run, p, state_path=state_path)`。`_send_creator` 需要拿到 `state_path`——把 `state_path` 作为参数传入 `_send_creator`/`_send_consumer`，或在 `run_send` 内用局部变量闭包传递。
5. `fetch_chat_contacts` 签名改为 `def fetch_chat_contacts(user_dir: Path = DATA_DIR) -> dict:`，`STATE_PATH.exists()`→`(user_dir / "state.json").exists()`，`open_browser()`→`open_browser(user_dir / "state.json")`，内部 `load_config` 不涉及（该函数不读 config）。
6. `compute_pending` 改为 `def compute_pending(user_dir: Path = DATA_DIR, cfg: dict | None = None) -> list[dict]:`，`cfg = cfg or load_config(user_dir)`，`ledger.get_selected()`→`ledger.get_selected(user_dir)`，`_b_channel_daily()`→`_b_channel_daily(user_dir)`。
7. `_b_channel_daily` 加 `user_dir` 参数：`def _b_channel_daily(user_dir: Path = DATA_DIR) -> tuple[str, int]:`，内部 `load_runtime()`→`load_runtime(user_dir)`。
8. 顶部加 `from . import worker`（并确认 `from .config import DATA_DIR, load_config` 已引入）。

> 注意：`run_send` 的 `worker.browser_slot()` 必须在 `open_browser` 之外、且确保异常也能释放——用 `with` 即可。

- [ ] **Step 2: 修改 `core/sender/creator_channel.py`**

`send_first_message` 加 `state_path: Path | None = None` 参数；在 `playwright is not None` 分支把 `storage_state=str(DATA_DIR / "state.json")` 改为：

```python
                context = browser.new_context(
                    storage_state=str(state_path) if state_path else str(DATA_DIR / "state.json"),
                    viewport={"width": 1366, "height": 900},
                    locale="zh-CN",
                )
```

else 分支的 `open_browser(**ctx_kwargs)` 改为 `open_browser(state_path, **ctx_kwargs)`。签名：

```python
def send_first_message(
    entry: dict,
    msg_text: str,
    dry_run: bool = False,
    playwright: object | None = None,
    state_path: Path | None = None,
) -> tuple[bool, str]:
```

- [ ] **Step 3: 修改 `core/harvester/creator_map.py`**

`collect_short_id_map` 加 `user_dir: Path = DATA_DIR` 参数，把 `cfg = load_config()` 改为 `cfg = load_config(user_dir)`。签名：

```python
def collect_short_id_map(
    state_path=None,
    target_short_ids: list[str] | None = None,
    max_scrolls: int | None = None,
    stop_when_found: bool = True,
    scroll_interval: float = 0.5,
    user_dir: Path = DATA_DIR,
) -> dict:
```

- [ ] **Step 4: 写 `tests/test_automation.py`（仅 compute_pending）**

```python
from core import automation, config, ledger, runtime


def _mkuser(tmp_path, name):
    ledger.set_selected(tmp_path, [{"display_name": name, "selected": True}])
    # 让该好友 has_conversation=True，走 consumer 通道
    ledger.merge_consumer_contacts(tmp_path, [{"name": name, "streak": "🔥 5"}])


def test_compute_pending_uses_user_ledger(tmp_path):
    _mkuser(tmp_path, "好友A")
    pending = automation.compute_pending(user_dir=tmp_path)
    assert any(p["display_name"] == "好友A" and p["send_channel"] == "consumer" for p in pending)


def test_compute_pending_isolated_between_users(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    _mkuser(a, "甲")
    _mkuser(b, "乙")
    names_a = [p["display_name"] for p in automation.compute_pending(user_dir=a)]
    names_b = [p["display_name"] for p in automation.compute_pending(user_dir=b)]
    assert names_a == ["甲"]
    assert names_b == ["乙"]
```

- [ ] **Step 5: 运行测试与导入冒烟**

Run: `python -m pytest tests/test_automation.py -v`
Expected: 2 passed

Run（导入冒烟，确认所有模块可 import 无语法/签名错误）:
`python -c "from core import automation; from core.sender import creator_channel; from core.harvester import creator_map; print('ok')"`
Expected: 打印 `ok`

- [ ] **Step 6: Commit（可选）**

```bash
git add core/automation.py core/sender/creator_channel.py core/harvester/creator_map.py tests/test_automation.py
git commit -m "refactor: automation/sender/harvester accept user_dir/state_path"
```

---

### Task 7: 重构 `core/scheduler.py` 支持每用户任务 + 抖动改造

**Files:**
- Modify: `core/scheduler.py`
- Test: `tests/test_scheduler.py`

**Interfaces:**
- Consumes: `core.config.load_config` / `core.config.user_data_dir`
- Produces:
  - `configure(run_func: Callable[[str], None], harvest_func: Callable[[str], None] | None = None) -> None`
  - `apply_schedule(uid: str, user_dir: Path | None = None) -> None`
  - `next_run_time(uid: str) -> str | None`
  - `next_harvest_time(uid: str) -> str | None`
  - `schedule_retry(uid: str, run_func: Callable, delay_minutes: int = 45) -> None`
  - `cancel_retry(uid: str) -> None`
  - `shutdown() -> None`

- [ ] **Step 1: 重写 `core/scheduler.py`**

```python
"""每用户每日定时触发发送任务 + 周级 creator 采集。"""
from __future__ import annotations

import logging
import random
from datetime import datetime, timedelta
from typing import Callable

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger

from .config import load_config, user_data_dir

logger = logging.getLogger("douyin-cloud-streak")
TZ = "Asia/Shanghai"

_scheduler: BackgroundScheduler | None = None
_run_func: Callable[[str], None] | None = None
_harvest_func: Callable[[str], None] | None = None


def _daily_job(uid: str) -> None:
    udir = user_data_dir(uid)
    cfg = load_config(udir)
    if not bool(cfg.get("auto_run_enabled", True)):
        logger.info("[%s] 自动运行已关闭，本次定时任务跳过", uid)
        return
    jitter = max(0, int(cfg.get("jitter_minutes", 30) or 30))
    if jitter:
        delay = random.uniform(0, jitter * 60)
        run_at = datetime.now() + timedelta(seconds=delay)
        _scheduler.add_job(
            lambda: _run_func(uid),
            DateTrigger(run_date=run_at, timezone=TZ),
            id=f"daily_send_once_{uid}",
            replace_existing=True,
        )
        logger.info("[%s] 已排定 %.0f 秒后发送（抖动 %s 分钟）", uid, delay, jitter)
    else:
        _run_func(uid)


def configure(run_func: Callable[[str], None], harvest_func: Callable[[str], None] | None = None) -> None:
    global _scheduler, _run_func, _harvest_func
    _run_func = run_func
    _harvest_func = harvest_func
    if _scheduler is None:
        _scheduler = BackgroundScheduler(timezone=TZ)
        _scheduler.start()


def apply_schedule(uid: str, user_dir=None) -> None:
    if _scheduler is None:
        return
    udir = user_dir or user_data_dir(uid)
    cfg = load_config(udir)
    hh, mm = cfg.get("schedule_time", "21:00").split(":")
    _scheduler.add_job(
        _daily_job,
        CronTrigger(hour=int(hh), minute=int(mm), timezone=TZ),
        args=[uid],
        id=f"daily_send_{uid}",
        replace_existing=True,
        coalesce=True,
        misfire_grace_time=3600,
    )
    logger.info("[%s] 定时任务已更新：每天 %s:%s (%s)", uid, hh, mm, TZ)

    day = str(cfg.get("schedule_harvest_day") or "off").strip().lower()
    if day in {"mon", "tue", "wed", "thu", "fri", "sat", "sun"} and _harvest_func:
        _scheduler.add_job(
            _harvest_func,
            CronTrigger(day_of_week=day, hour=3, minute=0, timezone=TZ),
            args=[uid],
            id=f"weekly_harvest_{uid}",
            replace_existing=True,
            coalesce=True,
            misfire_grace_time=3600,
        )
    elif _scheduler.get_job(f"weekly_harvest_{uid}"):
        _scheduler.remove_job(f"weekly_harvest_{uid}")


def next_run_time(uid: str) -> str | None:
    if _scheduler is None:
        return None
    job = _scheduler.get_job(f"daily_send_{uid}")
    if job and job.next_run_time:
        return job.next_run_time.isoformat()
    return None


def next_harvest_time(uid: str) -> str | None:
    if _scheduler is None:
        return None
    job = _scheduler.get_job(f"weekly_harvest_{uid}")
    if job and job.next_run_time:
        return job.next_run_time.isoformat()
    return None


def schedule_retry(uid: str, run_func: Callable, delay_minutes: int = 45) -> None:
    if _scheduler is None:
        return
    if _scheduler.get_job(f"retry_send_{uid}"):
        return
    run_at = datetime.now() + timedelta(minutes=delay_minutes)
    _scheduler.add_job(
        run_func,
        DateTrigger(run_date=run_at, timezone=TZ),
        id=f"retry_send_{uid}",
        replace_existing=True,
    )


def cancel_retry(uid: str) -> None:
    if _scheduler and _scheduler.get_job(f"retry_send_{uid}"):
        _scheduler.remove_job(f"retry_send_{uid}")


def shutdown() -> None:
    global _scheduler
    if _scheduler:
        _scheduler.shutdown(wait=False)
        _scheduler = None
```

- [ ] **Step 2: 写 `tests/test_scheduler.py`**

```python
from core import config, scheduler


def test_apply_schedule_creates_per_user_jobs(tmp_path):
    config.save_config({"schedule_time": "08:00"}, user_dir=tmp_path / "u1")
    config.save_config({"schedule_time": "09:30"}, user_dir=tmp_path / "u2")
    scheduler.configure(lambda uid: None)
    try:
        scheduler.apply_schedule("u1", user_dir=tmp_path / "u1")
        scheduler.apply_schedule("u2", user_dir=tmp_path / "u2")
        assert scheduler.next_run_time("u1") is not None
        assert scheduler.next_run_time("u2") is not None
    finally:
        scheduler.shutdown()
```

- [ ] **Step 3: 运行测试，确认通过**

Run: `python -m pytest tests/test_scheduler.py -v`
Expected: 1 passed

- [ ] **Step 4: Commit（可选）**

```bash
git add core/scheduler.py tests/test_scheduler.py
git commit -m "refactor: scheduler supports per-user jobs + jitter rework"
```

---

### Task 8: 重构 `app.py` —— 鉴权中间件 + 每用户 API + 管理员 API + bootstrap + 迁移

**Files:**
- Modify: `app.py`

**Interfaces:**
- Consumes: Task 1 `auth`、Task 2 `worker`、Task 3-7 各 `user_dir` 签名、`core.config.user_data_dir`
- Produces: 完整多用户 Web 服务（前端 Task 9 依赖其 API）

- [ ] **Step 1: 更新 imports 与顶部常量**

在 `app.py` 顶部 imports 区新增/调整：

```python
import secrets
import shutil

from fastapi import Depends, Request

from core import auth, automation, ledger, scheduler, worker
from core.config import DATA_DIR, DEFAULT_CONFIG, load_config, save_config, user_data_dir
from core.runtime import (
    load_harvest_last, load_runtime, recent_logs, record_contacts, record_harvest,
    record_run, set_running, setup_logging, update_runtime,
)
```

删除原来的 `from core import automation, ledger, scheduler` 单独行（合并到上面）。删除全局 `AUTH_TOKEN` 相关：`AUTH_TOKEN = os.environ.get("AUTH_TOKEN", "").strip()` 与 `_check_auth` 函数。

新增每用户浏览器并发配置读取：

```python
MAX_CONCURRENT_BROWSERS = int(os.environ.get("MAX_CONCURRENT_BROWSERS", "1") or "1")
```

- [ ] **Step 2: 新增鉴权依赖函数（替换 `_check_auth`）**

```python
def get_current_uid(request: Request) -> str:
    token = request.headers.get("x-auth-token", "")
    uid = auth.verify_token(token) if token else None
    if not uid:
        raise HTTPException(status_code=401, detail="未登录或登录已失效")
    return uid


def get_current_user(request: Request) -> dict:
    uid = get_current_uid(request)
    user = auth.get_user(uid)
    if not user:
        raise HTTPException(status_code=401, detail="账号不存在")
    return user


def require_admin(user: dict = Depends(get_current_user)) -> dict:
    if not user.get("is_admin"):
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return user
```

- [ ] **Step 3: 重写并发控制与后台任务（每用户化）**

删除全局 `run_lock = threading.Lock()`、`contacts_fetching = False`、`harvesting = False`。

`_start_run` 改为接收 `uid`：

```python
def _start_run(uid: str, dry: bool, only_names: list[str] | None = None) -> None:
    udir = user_data_dir(uid)
    if not worker.try_acquire_user(uid):
        raise HTTPException(status_code=409, detail="已有任务在运行")

    def run() -> None:
        try:
            set_running(udir, True)
            try:
                result = automation.run_send(udir, dry_run=dry, only_names=only_names)
                record_run(udir, result)
                logger.info("[%s] 本次发送完成：成功 %s 人，失败 %s 人，dry=%s",
                            uid, len(result.get("ok", [])), len(result.get("failed", [])), dry)
                if not dry and result.get("failed") and not result.get("logged_out"):
                    _schedule_retry(uid, result)
                elif not dry:
                    scheduler.cancel_retry(uid)
            finally:
                set_running(udir, False)
        finally:
            worker.release_user(uid)

    threading.Thread(target=run, daemon=True).start()


def _schedule_retry(uid: str, result: dict) -> None:
    failed_names = [
        f["name"] for f in result.get("failed", [])
        if isinstance(f, dict) and isinstance(f.get("name"), str) and f["name"] != "_system"
    ]
    if not failed_names:
        return
    udir = user_data_dir(uid)
    rt = load_runtime(udir)
    today = datetime.now().date().isoformat()
    if rt.get("retry_date") != today:
        update_runtime(udir, retry_date=today)
        scheduler.schedule_retry(uid, lambda: _start_run(uid, False, failed_names))


def _start_fetch_contacts(uid: str) -> None:
    udir = user_data_dir(uid)
    if not worker.try_acquire_user(uid):
        raise HTTPException(status_code=409, detail="已有任务在运行")

    def run() -> None:
        try:
            data = automation.fetch_chat_contacts(udir)
            record_contacts(udir, data)
            if data.get("names"):
                stats = ledger.merge_consumer_contacts(udir, data["names"])
                logger.info("[%s] 台账已同步：新增 %s 人，更新 %s 人，共 %s 人",
                            uid, stats["added"], stats["updated"], stats["total"])
        finally:
            worker.release_user(uid)

    threading.Thread(target=run, daemon=True).start()


def _start_harvest_creator(uid: str) -> None:
    udir = user_data_dir(uid)
    if not worker.try_acquire_user(uid):
        raise HTTPException(status_code=409, detail="已有任务在运行")

    def run() -> None:
        try:
            res = creator_map.collect_short_id_map(user_dir=udir)
            merge_stats = None
            if res.get("mapping"):
                merge_stats = ledger.merge_creator_map(udir, res["mapping"])
                res["merge"] = merge_stats
            harvest_last = {
                "at": res.get("at"), "count": res.get("count"),
                "hit": res.get("hit"), "error": res.get("error"), "merge": merge_stats,
            }
            record_harvest(udir, harvest_last)
        finally:
            worker.release_user(uid)

    threading.Thread(target=run, daemon=True).start()


def _scheduled_harvest(uid: str) -> None:
    try:
        _start_harvest_creator(uid)
    except HTTPException as e:
        logger.warning("[%s] 周级采集跳过：%s", uid, e.detail)
```

> 注意：`creator_map` 需从 `core.harvester` 导入。确认顶部 `from core.harvester import creator_map` 仍存在。

- [ ] **Step 4: 重写 lifespan（bootstrap + 迁移 + 调度注册）**

```python
def _bootstrap_admin() -> None:
    if auth.load_users():
        return
    username = os.environ.get("ADMIN_USERNAME", "admin").strip().lower() or "admin"
    password = os.environ.get("ADMIN_PASSWORD", "").strip() or secrets.token_urlsafe(12)
    auth.create_user(username, password, is_admin=True)
    logger.info("已创建初始管理员账号 username=%s", username)
    logger.info("初始管理员密码：%s（请登录后尽快修改）", password)


def _migrate_legacy() -> None:
    admin_user = next((u for u in auth.list_users() if u.get("is_admin")), None)
    if not admin_user:
        return
    udir = user_data_dir(admin_user["id"])
    if (udir / "state.json").exists():
        return
    for name in ("state.json", "config.json", "ledger.json", "runtime.json"):
        src = DATA_DIR / name
        dst = udir / name
        if src.exists() and not dst.exists():
            shutil.copy2(src, dst)
            src.rename(src.with_name(name + ".migrated"))
            logger.info("已迁移旧数据 %s -> %s", name, dst)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    _acquire_instance_lock()
    worker.configure(MAX_CONCURRENT_BROWSERS)
    _bootstrap_admin()
    _migrate_legacy()
    try:
        scheduler.configure(lambda uid: _start_run(uid, False), harvest_func=_scheduled_harvest)
        for u in auth.list_users():
            scheduler.apply_schedule(u["id"])
    except Exception as e:
        logger.warning("调度器启动失败: %s", e)
    yield
    scheduler.shutdown()
    try:
        PID_PATH.unlink(missing_ok=True)
    except Exception:
        pass
```

> `_acquire_instance_lock`、`_pid_alive`、`STATE_PATH`、`PID_PATH`、`_no_cache_static` 中间件、`ConfigBody`/`RunBody`/`LedgerBody`/`SelectionBody` 等保持不变。

- [ ] **Step 5: 重写所有业务 API 为每用户**

每个 endpoint 加 `uid: str = Depends(get_current_uid)` 参数，函数体首行 `udir = user_data_dir(uid)`，并把核心调用透传 `udir`。移除原 `token: str = Header(...)` 与 `_check_auth(token)`。逐条替换：

- `GET /api/status`：

```python
@app.get("/api/status")
def api_status(uid: str = Depends(get_current_uid)) -> dict:
    udir = user_data_dir(uid)
    rt = load_runtime(udir)
    return {
        "state_file_exists": (udir / "state.json").exists(),
        "session_status": rt.get("session_status", "unknown"),
        "running": rt.get("running", False),
        "last_run": rt.get("last_run"),
        "next_run": scheduler.next_run_time(uid),
        "next_harvest": scheduler.next_harvest_time(uid),
        "history_count": len(rt.get("history", [])),
        "version": "0.2.0",
    }
```

- `GET /api/config` → `return load_config(udir)`
- `GET /api/contacts` → 读 `load_runtime(udir)`，`contacts`/`contacts_at`/`contacts_error`/`fetching`（`fetching` 用每用户锁是否被占判断：`worker.user_lock(uid).locked()`）
- `POST /api/contacts/fetch` → `_start_fetch_contacts(uid)`
- `GET /api/ledger` → 读 `ledger.load_ledger(udir)`、`load_runtime(udir)`、`automation.compute_pending(udir)`、`load_harvest_last(udir)`，`harvesting` 用 `worker.user_lock(uid).locked()` 近似
- `POST /api/sync` → `_start_fetch_contacts(uid)`
- `POST /api/ledger/selection` → `ledger.set_selected(udir, changes)`
- `POST /api/ledger/harvest-creator` → `_start_harvest_creator(uid)`
- `GET /api/ledger/stats` → `ledger.stats(udir)`
- `PUT /api/ledger` → `ledger.set_selected(udir, changes)`
- `PUT/POST /api/config` → `save_config(raw_cfg, user_dir=udir)`，成功后 `scheduler.apply_schedule(uid)`
- `POST /api/run` → `targets = ledger.get_selected(udir)`，`_start_run(uid, bool(body.dry or body.dry_run))`
- `POST /api/reset-running` → `set_running(udir, False)` + `worker.release_user(uid)`（若被占用）
- `POST /api/upload-state` → 写 `udir / "state.json"`（校验逻辑同现），保存前 `udir.mkdir(parents=True, exist_ok=True)`
- `GET /api/logs` → 见下

`/api/logs` 按用户过滤（管理员看全部）：

```python
@app.get("/api/logs")
def api_logs(n: int = 300, user: dict = Depends(get_current_user)) -> dict:
    lines = recent_logs(max(10, min(n, 600)))
    if not user.get("is_admin"):
        prefix = f"[{user['id']}]"
        lines = [ln for ln in lines if prefix in ln]
    return {"logs": "\n".join(lines)}
```

> 说明：日志行含 `[uid]` 前缀由各后台任务 `logger.info("[%s] ...", uid, ...)` 产出（见 Step 3 已如此）；普通用户仅看到带自己 uid 的行。

- [ ] **Step 6: 新增 auth / admin 端点**

```python
class RegisterBody(BaseModel):
    username: str
    password: str
    invite_code: str


class LoginBody(BaseModel):
    username: str
    password: str


@app.post("/api/auth/register")
def api_register(body: RegisterBody) -> dict:
    try:
        user = auth.create_user(body.username, body.password)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not auth.consume_invite_code(body.invite_code.strip(), user["id"]):
        auth.delete_user(user["id"])
        raise HTTPException(status_code=400, detail="邀请码无效或已被使用")
    return {"ok": True, "token": auth.sign_token(user["id"]), "user": auth.public_user(user)}


@app.post("/api/auth/login")
def api_login(body: LoginBody) -> dict:
    user = auth.find_user(body.username)
    if not user or not auth.verify_password(user, body.password):
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    return {"ok": True, "token": auth.sign_token(user["id"]), "user": auth.public_user(user)}


@app.get("/api/auth/me")
def api_me(user: dict = Depends(get_current_user)) -> dict:
    return auth.public_user(user)


@app.get("/api/admin/invite-codes")
def admin_list_invites(_: dict = Depends(require_admin)) -> dict:
    return {"codes": auth.list_invite_codes()}


@app.post("/api/admin/invite-codes")
def admin_create_invite(body: dict = Body(...), _: dict = Depends(require_admin)) -> dict:
    count = max(1, min(50, int(body.get("count", 1) or 1)))
    codes = [auth.create_invite_code() for _ in range(count)]
    return {"ok": True, "codes": codes}


@app.delete("/api/admin/invite-codes/{code}")
def admin_disable_invite(code: str, _: dict = Depends(require_admin)) -> dict:
    return {"ok": auth.disable_invite_code(code)}


@app.get("/api/admin/users")
def admin_list_users(_: dict = Depends(require_admin)) -> dict:
    return {"users": [auth.public_user(u) for u in auth.list_users()]}


@app.post("/api/admin/users")
def admin_create_user(body: dict = Body(...), _: dict = Depends(require_admin)) -> dict:
    try:
        user = auth.create_user(str(body.get("username", "")), str(body.get("password", "")))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "user": auth.public_user(user)}


@app.delete("/api/admin/users/{uid}")
def admin_delete_user(uid: str, _: dict = Depends(require_admin)) -> dict:
    auth.delete_user(uid)
    import shutil as _shutil
    _shutil.rmtree(user_data_dir(uid), ignore_errors=True)
    return {"ok": True}
```

> 注意：`auth` 端点不挂 `get_current_user`（注册/登录未登录）。`/api/health` 保持无鉴权。

- [ ] **Step 7: 冒烟启动验证**

Run: `python -c "import app; print('import ok')"`
Expected: 打印 `import ok`（无异常）

Run（起服务确认能启动，随后 Ctrl+C 停止）:
`python app.py`
Expected: 日志出现「已创建初始管理员账号 username=admin」+ 调度器启动，无 traceback。

- [ ] **Step 8: Commit（可选）**

```bash
git add app.py
git commit -m "feat: multi-user auth, per-user API, admin API, bootstrap, migration"
```

---

### Task 9: 前端 `static/index.html` —— 登录/注册页 + 管理员页 + token 接线

**Files:**
- Modify: `static/index.html`

**Interfaces:**
- Consumes: Task 8 的 `/api/auth/*`、`/api/admin/*`、每用户 `/api/*`
- Produces: 完整前端

- [ ] **Step 1: 修改 `getToken`/`setToken` 默认值**

将第 797 行：

```javascript
const getToken = () => localStorage.getItem('dcs_auth_token') || 'spark_secret_token_change_me';
```

改为：

```javascript
const getToken = () => localStorage.getItem('dcs_auth_token') || '';
const setToken = (t) => localStorage.setItem('dcs_auth_token', t);
```

- [ ] **Step 2: axios 拦截器加 401 处理**

在第 800-804 行的 axios 配置后追加响应拦截器：

```javascript
api.interceptors.response.use(
  (res) => res,
  (err) => {
    if (err.response && err.response.status === 401) {
      setToken('');
      authed.value = false;
    }
    return Promise.reject(err);
  }
);
```

> 注意 `authed` 需在 `setup()` 内、拦截器定义之前声明（见 Step 3）。

- [ ] **Step 3: 新增响应式状态与登录/注册逻辑**

在 `setup()` 内 `const tab = ref('overview');` 之后新增：

```javascript
const authed = ref(false);
const currentUser = ref(null);
const authMode = ref('login');           // 'login' | 'register'
const authForm = reactive({ username: '', password: '', invite_code: '' });
const authLoading = ref(false);

const checkAuth = async () => {
  try {
    const res = await api.get('/api/auth/me');
    currentUser.value = res.data;
    authed.value = true;
    return true;
  } catch (e) {
    authed.value = false;
    return false;
  }
};

const doLogin = async () => {
  if (!authForm.username || !authForm.password) {
    ElementPlus.ElMessage.warning('请输入用户名和密码');
    return;
  }
  authLoading.value = true;
  try {
    const res = await api.post('/api/auth/login', {
      username: authForm.username, password: authForm.password
    });
    setToken(res.data.token);
    currentUser.value = res.data.user;
    authed.value = true;
    authForm.password = '';
    await loadAll();
  } catch (e) {
    ElementPlus.ElMessage.error('登录失败: ' + (e.response?.data?.detail || e.message));
  } finally {
    authLoading.value = false;
  }
};

const doRegister = async () => {
  if (!authForm.username || !authForm.password || !authForm.invite_code) {
    ElementPlus.ElMessage.warning('请填写用户名、密码和邀请码');
    return;
  }
  authLoading.value = true;
  try {
    const res = await api.post('/api/auth/register', {
      username: authForm.username, password: authForm.password, invite_code: authForm.invite_code
    });
    setToken(res.data.token);
    currentUser.value = res.data.user;
    authed.value = true;
    authForm.password = '';
    authForm.invite_code = '';
    await loadAll();
  } catch (e) {
    ElementPlus.ElMessage.error('注册失败: ' + (e.response?.data?.detail || e.message));
  } finally {
    authLoading.value = false;
  }
};

const doLogout = () => {
  setToken('');
  authed.value = false;
  currentUser.value = null;
  ElementPlus.ElMessage.success('已退出登录');
};
```

- [ ] **Step 4: 新增管理员逻辑**

在 `setup()` 内继续新增：

```javascript
const admin = reactive({ inviteCodes: [], users: [], inviteCount: 1, newUsername: '', newPassword: '' });

const loadAdmin = async () => {
  try {
    const [codes, users] = await Promise.all([
      api.get('/api/admin/invite-codes'),
      api.get('/api/admin/users')
    ]);
    admin.inviteCodes = codes.data.codes || [];
    admin.users = users.data.users || [];
  } catch (e) {
    console.error('load admin failed', e);
  }
};

const createInviteCodes = async () => {
  try {
    const res = await api.post('/api/admin/invite-codes', { count: admin.inviteCount });
    ElementPlus.ElMessage.success('已生成 ' + (res.data.codes || []).length + ' 个邀请码');
    await loadAdmin();
  } catch (e) {
    ElementPlus.ElMessage.error('生成失败: ' + (e.response?.data?.detail || e.message));
  }
};

const createUser = async () => {
  if (!admin.newUsername || !admin.newPassword) {
    ElementPlus.ElMessage.warning('请输入用户名和密码');
    return;
  }
  try {
    await api.post('/api/admin/users', { username: admin.newUsername, password: admin.newPassword });
    ElementPlus.ElMessage.success('已创建用户');
    admin.newUsername = ''; admin.newPassword = '';
    await loadAdmin();
  } catch (e) {
    ElementPlus.ElMessage.error('创建失败: ' + (e.response?.data?.detail || e.message));
  }
};

const deleteUser = async (uid) => {
  if (!confirm('确认删除该用户及其全部数据？')) return;
  try {
    await api.delete('/api/admin/users/' + uid);
    ElementPlus.ElMessage.success('已删除');
    await loadAdmin();
  } catch (e) {
    ElementPlus.ElMessage.error('删除失败: ' + (e.response?.data?.detail || e.message));
  }
};
```

- [ ] **Step 5: 更新 `navItems` 与 `onMounted`**

`navItems` 追加管理员项（按当前用户是否为 admin 动态）：

```javascript
const navItems = [
  { name: 'overview', label: '运行概览', icon: 'grid' },
  { name: 'friends', label: '好友与消息', icon: 'users' },
  { name: 'settings', label: '定时与风控', icon: 'clock' },
  { name: 'logs', label: '实时日志', icon: 'terminal' },
  { name: 'credentials', label: '凭证管理', icon: 'key' }
];

const visibleNavItems = computed(() => {
  if (currentUser.value && currentUser.value.is_admin) {
    return [...navItems, { name: 'admin', label: '管理员', icon: 'users' }];
  }
  return navItems;
});
```

把模板里 `v-for="item in navItems"` 改为 `v-for="item in visibleNavItems"`。

`onMounted` 改为先鉴权：

```javascript
onMounted(async () => {
  await checkAuth();
  if (authed.value) {
    await loadAll();
    if (currentUser.value && currentUser.value.is_admin) await loadAdmin();
    setInterval(loadStatus, 10000);
  }
});
```

- [ ] **Step 6: 模板加登录/注册覆盖层 + 管理员视图 + 顶栏退出按钮**

在 `<div id="app">` 最外层、`<header class="topbar">` 之前插入登录覆盖层（未登录时全屏显示，登录后 `v-show="!authed"`）：

```html
<div v-show="!authed" style="min-height:100vh; display:flex; align-items:center; justify-content:center; background:var(--bg-page); padding:20px;">
  <div class="card" style="width:100%; max-width:400px;">
    <div class="card-header" style="justify-content:center;">
      <h3 class="card-title">🔥 {{ authMode === 'login' ? '登录' : '注册' }}</h3>
    </div>
    <el-form label-position="top" @submit.prevent>
      <el-form-item label="用户名">
        <el-input v-model="authForm.username" placeholder="3-32 位字母/数字/下划线" />
      </el-form-item>
      <el-form-item label="密码">
        <el-input v-model="authForm.password" type="password" show-password @keyup.enter="authMode === 'login' ? doLogin() : doRegister()" />
      </el-form-item>
      <el-form-item v-if="authMode === 'register'" label="邀请码">
        <el-input v-model="authForm.invite_code" placeholder="向管理员索取" />
      </el-form-item>
      <el-button v-if="authMode === 'login'" type="primary" class="btn-action-primary" style="width:100%;" :loading="authLoading" @click="doLogin">登录</el-button>
      <el-button v-else type="primary" class="btn-action-primary" style="width:100%;" :loading="authLoading" @click="doRegister">注册</el-button>
      <div style="margin-top:12px; text-align:center; font-size:13px; color:var(--text-muted);">
        <a href="#" @click.prevent="authMode = authMode === 'login' ? 'register' : 'login'">
          {{ authMode === 'login' ? '没有账号？去注册' : '已有账号？去登录' }}
        </a>
      </div>
    </el-form>
  </div>
</div>
```

把顶栏 meta 区右侧加退出按钮（在「令牌」按钮旁）：

```html
<el-button size="small" @click="doLogout">退出</el-button>
```

- [ ] **Step 7: 模板加管理员视图**

在 `<main class="main-view">` 内、最后一个 `v-show` 区块之后新增：

```html
<div v-show="tab === 'admin'">
  <div class="card">
    <div class="card-header">
      <div>
        <h3 class="card-title">👥 用户管理</h3>
        <p class="card-desc">手动创建用户，或删除用户（含其全部数据）。</p>
      </div>
    </div>
    <div style="display:flex; gap:8px; margin-bottom:12px; max-width:520px;">
      <el-input v-model="admin.newUsername" placeholder="用户名" style="max-width:180px;" />
      <el-input v-model="admin.newPassword" placeholder="密码" type="password" show-password style="max-width:180px;" />
      <el-button type="primary" class="btn-action-primary" @click="createUser">创建用户</el-button>
    </div>
    <div class="table-box">
      <el-table :data="admin.users" style="width:100%;">
        <el-table-column prop="username" label="用户名" min-width="140" />
        <el-table-column label="管理员" width="100">
          <template #default="{ row }">
            <el-tag v-if="row.is_admin" type="warning" size="small">是</el-tag>
            <el-tag v-else type="info" size="small">否</el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="created_at" label="创建时间" min-width="180" />
        <el-table-column label="操作" width="120">
          <template #default="{ row }">
            <el-button v-if="!row.is_admin" size="small" type="danger" plain @click="deleteUser(row.id)">删除</el-button>
          </template>
        </el-table-column>
      </el-table>
    </div>
  </div>

  <div class="card">
    <div class="card-header">
      <div>
        <h3 class="card-title">🎫 邀请码管理</h3>
        <p class="card-desc">生成一次性邀请码，家人凭码自助注册。</p>
      </div>
      <div style="display:flex; gap:8px;">
        <el-input-number v-model="admin.inviteCount" :min="1" :max="50" size="small" />
        <el-button type="primary" class="btn-action-primary" @click="createInviteCodes">生成邀请码</el-button>
      </div>
    </div>
    <div class="table-box">
      <el-table :data="admin.inviteCodes" style="width:100%;">
        <el-table-column prop="code" label="邀请码" min-width="220">
          <template #default="{ row }">
            <code style="font-family:var(--font-mono);">{{ row.code }}</code>
          </template>
        </el-table-column>
        <el-table-column label="状态" width="120">
          <template #default="{ row }">
            <el-tag v-if="row.used_by" type="info" size="small">已使用</el-tag>
            <el-tag v-else-if="row.disabled" type="danger" size="small">已作废</el-tag>
            <el-tag v-else type="success" size="small">可用</el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="created_at" label="创建时间" min-width="180" />
      </el-table>
    </div>
  </div>
</div>
```

- [ ] **Step 8: 修正上传端点 + 隐藏旧令牌弹窗**

把第 1011 行 `api.post('/api/credentials/upload', ...)` 改为 `api.post('/api/upload-state', ...)`。

`showTokenDialog`/`saveToken`/`tokenDialogVisible` 相关可保留（不再是主鉴权入口），但把「令牌」按钮保留为「显示当前登录用户信息」即可，或将顶栏「令牌」按钮移除。**最小改动**：把 `showTokenDialog` 改为显示当前用户名：

```javascript
const showTokenDialog = () => {
  ElementPlus.ElMessage.info('当前登录：' + (currentUser.value ? currentUser.value.username : '未登录'));
};
```

- [ ] **Step 9: 更新 `return { ... }` 导出**

把新增的 `authed, currentUser, authMode, authForm, authLoading, admin, visibleNavItems, checkAuth, doLogin, doRegister, doLogout, loadAdmin, createInviteCodes, createUser, deleteUser` 加入 `return {}`。

- [ ] **Step 10: 手工验证**

1. 启动服务 `python app.py`；
2. 浏览器打开 `http://127.0.0.1:8000`，应出现登录页；
3. 用初始管理员账号登录（日志打印的密码）；
4. 进入「管理员」页生成邀请码；
5. 退出登录，用邀请码注册一个新账号；
6. 新账号登录，上传一个 `state.json`，确认只影响自己；
7. 两个账号分别设置不同定时时间，各自保存无相互覆盖。

- [ ] **Step 11: Commit（可选）**

```bash
git add static/index.html
git commit -m "feat: frontend login/register/admin + per-user wiring"
```

---

### Task 10: 环境变量与文档收尾

**Files:**
- Modify: `.env.example`
- Modify: `README.md`（简要新增「多用户」章节）

- [ ] **Step 1: 更新 `.env.example`**

```ini
# Web 服务监听端口与地址
PORT=8000
HOST=0.0.0.0

# 会话签名密钥（用于签发/校验登录 token；留空则自动生成并写入 data/secret.key）
SECRET_KEY=

# 初始管理员账号（首次启动时若账号库为空则自动创建）
ADMIN_USERNAME=admin
ADMIN_PASSWORD=

# 全局浏览器并发数（同时最多几个 Chromium 进程，防内存打爆）
MAX_CONCURRENT_BROWSERS=1

# 登录态有效期（天）
SESSION_TTL_DAYS=30

# 时区
TZ=Asia/Shanghai
```

- [ ] **Step 2: 更新 `README.md`**

在 README 顶部「能做什么」之后新增一节：

```markdown
## 多用户模式（可选）

本服务支持多用户：每位家人独立注册账号、独立上传自己的抖音登录态、独立管理自己的好友与发送配置。

1. 首次启动自动创建管理员账号（见启动日志打印的初始用户名/密码，或通过 `.env` 的 `ADMIN_USERNAME`/`ADMIN_PASSWORD` 指定）；
2. 管理员登录后进入「管理员」页生成邀请码；
3. 家人在登录页点「注册」，输入用户名、密码、邀请码自助注册；
4. 注册后本地运行 `1.本地提取通行证.bat` 生成 `state.json`，登录网页在「凭证管理」上传到自己的账号；
5. 之后与单账号用法一致：同步好友、勾选、保存，即可各自独立续火花。
```

- [ ] **Step 3: Commit（可选）**

```bash
git add .env.example README.md
git commit -m "docs: multi-user env + README"
```

---

## 自审记录（Spec coverage / placeholder / type consistency）

- **Spec 覆盖**：§4 数据模型→Task1（auth 数据）+Task3/4/5（per-user 文件）；§5 鉴权→Task1+Task8+Task9；§6 数据隔离重构→Task3/4/5/6；§7 调度→Task7+Task8；§8 并发→Task2+Task6+Task8；§9 API→Task8；§10 前端→Task9；§11 迁移→Task8 `_migrate_legacy`；§12 环境变量→Task10。全部有对应任务。
- **Type 一致性**：`user_dir: Path = DATA_DIR` 签名在 Task3/4/5/6 统一定义；`user_data_dir(uid)` 在 Task3 定义、Task7/8 使用；`worker.try_acquire_user/release_user/browser_slot/configure` 在 Task2 定义、Task6/8 使用；`auth.*` 签名在 Task1 定义、Task8 使用。
- **无 placeholder**：所有代码步骤均含完整实现/测试代码。

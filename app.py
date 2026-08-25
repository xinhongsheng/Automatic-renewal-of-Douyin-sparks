"""Douyin Cloud Streak：多账号抖音续火花 Web 服务入口。"""

from __future__ import annotations

import json
import logging
import os
import secrets
import shutil
import sys
import threading
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

# 确保在 Windows 控制台下输出 Unicode/Emoji 正常
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

import uvicorn
from fastapi import Body, Depends, FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, model_validator

from core import auth, automation, ledger, scheduler, worker
from core.worker import cleanup_user as cleanup_worker_user
from core.config import DATA_DIR, DEFAULT_CONFIG, load_config, save_config, user_data_dir
from core.harvester import creator_map
from core.runtime import (
    load_harvest_last,
    load_runtime,
    recent_logs,
    record_contacts,
    record_harvest,
    record_run,
    set_running,
    setup_logging,
    update_runtime,
)

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
PID_PATH = DATA_DIR / "server.pid"  # 单实例锁文件：防旧实例 scheduler 残留再发消息

logger = setup_logging()


# ── 环境变量 ──────────────────────────────────────────────────────────────


def _load_env() -> None:
    env_path = BASE_DIR / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip())


_load_env()
MAX_CONCURRENT_BROWSERS = int(os.environ.get("MAX_CONCURRENT_BROWSERS", "1") or "1")


# ── 鉴权 ──────────────────────────────────────────────────────────────────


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


# ── 后台任务 ──────────────────────────────────────────────────────────────


def _start_run(uid: str, dry: bool, only_names: list[str] | None = None) -> None:
    udir = user_data_dir(uid)
    if not worker.try_acquire_user(uid):
        raise HTTPException(status_code=409, detail="已有任务在运行")

    def run() -> None:
        try:
            set_running(udir, True)
            try:
                result = automation.run_send(udir, dry_run=dry, only_names=only_names, uid=uid)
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
    """安排 45 分钟后补发失败好友。"""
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
        def _safe_retry():
            try:
                _start_run(uid, False, failed_names)
            except HTTPException as e:
                logger.warning("[%s] 重试发送失败：%s", uid, e.detail)
            except Exception as e:
                logger.error("[%s] 重试发送异常：%s", uid, e)
        scheduler.schedule_retry(uid, _safe_retry)


def _start_fetch_contacts(uid: str) -> None:
    udir = user_data_dir(uid)
    if not worker.try_acquire_user(uid):
        raise HTTPException(status_code=409, detail="已有任务在运行")

    def run() -> None:
        try:
            data = automation.fetch_chat_contacts(udir, uid=uid)
            record_contacts(udir, data)
            if data.get("names"):
                stats = ledger.merge_consumer_contacts(udir, data["names"])
                logger.info("[%s] 台账已同步：新增 %s 人，更新 %s 人，清理 %s 人，共 %s 人",
                            uid, stats["added"], stats["updated"], stats.get("removed", 0), stats["total"])
        finally:
            worker.release_user(uid)

    threading.Thread(target=run, daemon=True).start()


def _start_harvest_creator(uid: str) -> None:
    """后台线程执行 creator 抖音号采集 + 台账合并（只读，不发送消息）。"""
    udir = user_data_dir(uid)
    if not worker.try_acquire_user(uid):
        raise HTTPException(status_code=409, detail="已有任务在运行")

    def run() -> None:
        try:
            state_path = udir / "state.json"
            res = creator_map.collect_short_id_map(state_path=state_path, user_dir=udir)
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
    udir.mkdir(parents=True, exist_ok=True)
    for name in ("state.json", "config.json", "ledger.json", "runtime.json"):
        src = DATA_DIR / name
        dst = udir / name
        if src.exists() and not dst.exists():
            shutil.copy2(src, dst)
            src.rename(src.with_name(name + ".migrated"))
            logger.info("已迁移旧数据 %s -> %s", name, dst)


# ── FastAPI ────────────────────────────────────────────────────────────────


def _pid_alive(pid: int) -> bool:
    """检查 PID 对应的进程是否仍在运行（跨平台）。

    Windows 上 os.kill(pid, 0) 抛 WinError 87（不是 ProcessLookupError），
    故改用 tasklist；POSIX 用 os.kill(pid, 0)。
    """
    if os.name == "nt":  # Windows
        try:
            import subprocess
            r = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                capture_output=True, text=True, timeout=5,
            )
            return str(pid) in r.stdout and "python" in r.stdout.lower()
        except Exception:
            return False
    # POSIX
    try:
        os.kill(pid, 0)  # signal 0 = 探测进程是否存在，不实际发信号
    except ProcessLookupError:
        return False  # 进程不存在
    except PermissionError:
        return True  # 进程存在但无权限发信号
    except OSError:
        return False
    return True


def _acquire_instance_lock() -> None:
    """单实例自检：若已有活跃实例运行则拒绝启动，防旧实例 scheduler 残留再发消息。

    曾发生僵尸 python 进程导致定时超发。此锁确保同一时刻只有一个 sparkkeeper 实例
    持有调度器，避免多实例重复触发发送任务。
    """
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if PID_PATH.exists():
        try:
            old_pid = int(PID_PATH.read_text().strip())
        except (ValueError, OSError):
            old_pid = None
        if old_pid and _pid_alive(old_pid):
            logger.error(
                "检测到已有 sparkkeeper 实例在运行（PID %s），拒绝启动。"
                "请先停止旧实例再重试，避免多实例重复发送。",
                old_pid,
            )
            raise SystemExit(f"已有实例在运行（PID {old_pid}），请先停止旧实例")
        else:
            logger.info("发现旧 PID 文件但进程已退出（PID %s），可安全接管", old_pid)
    PID_PATH.write_text(str(os.getpid()), encoding="utf-8")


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


app = FastAPI(title="Douyin Cloud Streak", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.middleware("http")
async def _no_cache_static(request, call_next):
    """禁缓存：杜绝预览/浏览器缓存旧版 HTML（如缺少二次确认框的旧版）误触真实发送。"""
    response = await call_next(request)
    if request.url.path.startswith("/static/") or request.url.path == "/":
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
    return response


@app.exception_handler(Exception)
async def _unhandled_exception_handler(request: Request, exc: Exception):
    """未捕获异常：把完整 traceback 写进 app.log，便于定位 500 根因。"""
    logger.error("未处理异常: %s %s", request.method, request.url.path, exc_info=exc)
    return JSONResponse(status_code=500, content={"detail": "服务器内部错误"})


# ── 请求体模型 ────────────────────────────────────────────────────────────


class ConfigBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    config: dict

    @model_validator(mode="after")
    def _check_known_keys(self) -> "ConfigBody":
        unknown = [k for k in self.config if k not in DEFAULT_CONFIG]
        if unknown:
            raise ValueError("未知配置项：" + ", ".join(map(str, unknown)))
        return self


class RunBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dry: bool | None = None
    dry_run: bool | None = None

    @model_validator(mode="after")
    def _require_dry_flag(self) -> "RunBody":
        if self.dry is None and self.dry_run is None:
            raise ValueError("必须显式指定 dry（true=干跑 / false=真实发送）")
        return self


class LedgerBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    entries: list[dict]


class SelectionBody(BaseModel):
    model_config = ConfigDict(extra="allow")
    selected_names: list[str] = []


class RegisterBody(BaseModel):
    username: str
    password: str
    invite_code: str


class LoginBody(BaseModel):
    username: str
    password: str


class ChangePasswordBody(BaseModel):
    old_password: str
    new_password: str


# ── API 路由 ──────────────────────────────────────────────────────────────


@app.get("/")
def index() -> FileResponse:
    return FileResponse(
        STATIC_DIR / "index.html",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate", "Pragma": "no-cache"},
    )


@app.get("/api/health")
def health() -> dict:
    return {"ok": True}


# ── 认证 ──────────────────────────────────────────────────────────────────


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


@app.post("/api/auth/change-password")
def api_change_password(body: ChangePasswordBody, user: dict = Depends(get_current_user)) -> dict:
    res = auth.change_password(user["id"], body.old_password, body.new_password)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("reason", "修改失败"))
    logger.info("[%s] 已修改登录密码", user["id"])
    return {"ok": True}


# ── 管理员 ────────────────────────────────────────────────────────────────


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


@app.delete("/api/admin/invite-codes/{code}/delete")
def admin_delete_invite(code: str, _: dict = Depends(require_admin)) -> dict:
    """真正删除邀请码记录（不是仅作废）。"""
    return {"ok": auth.delete_invite_code(code)}


@app.get("/api/admin/users")
def admin_list_users(_: dict = Depends(require_admin)) -> dict:
    users = []
    for u in auth.list_users():
        info = auth.public_user(u)
        udir = user_data_dir(u["id"])
        acct = automation.get_douyin_account_info(udir)
        if acct.get("has_state") and automation.nickname_needs_refresh(udir):
            automation.refresh_douyin_account_info(udir, uid=u["id"])
            acct = automation.get_douyin_account_info(udir)
        info["nickname"] = acct.get("nickname") if acct.get("has_state") else None
        info["avatar_url"] = acct.get("avatar_url") if acct.get("has_state") else None
        info["has_state"] = acct.get("has_state", False)
        users.append(info)
    return {"users": users}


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
    shutil.rmtree(user_data_dir(uid), ignore_errors=True)
    worker.cleanup_user(uid)
    return {"ok": True}


# ── 业务 API（按当前登录用户） ─────────────────────────────────────────────


def _find_state_conflict(uid: str, udir: Path) -> str | None:
    """检查当前用户上传的 state.json 是否与其他用户使用了同一个抖音账号。

    返回冲突用户的 username，无冲突返回 None。
    """
    my_info = automation.get_douyin_account_info(udir)
    if not my_info.get("has_state"):
        return None
    my_uid_tt = my_info.get("uid_tt")
    my_session = my_info.get("sessionid_prefix")
    if not my_uid_tt and not my_session:
        return None
    for u in auth.list_users():
        if u["id"] == uid:
            continue
        other_dir = user_data_dir(u["id"])
        other_info = automation.get_douyin_account_info(other_dir)
        if not other_info.get("has_state"):
            continue
        if my_uid_tt and my_uid_tt == other_info.get("uid_tt"):
            return u.get("username")
        if my_session and my_session == other_info.get("sessionid_prefix"):
            return u.get("username")
    return None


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
        "douyin_account": automation.get_douyin_account_info(udir),
        "state_conflict": _find_state_conflict(uid, udir),
    }


@app.get("/api/config")
def api_config(uid: str = Depends(get_current_uid)) -> dict:
    return load_config(user_data_dir(uid))


@app.get("/api/contacts")
def api_contacts(uid: str = Depends(get_current_uid)) -> dict:
    rt = load_runtime(user_data_dir(uid))
    return {
        "contacts": rt.get("contacts", []),
        "contacts_at": rt.get("contacts_at"),
        "contacts_error": rt.get("contacts_error"),
        "fetching": worker.user_lock(uid).locked(),
    }


@app.post("/api/contacts/fetch")
def api_contacts_fetch(uid: str = Depends(get_current_uid)) -> dict:
    _start_fetch_contacts(uid)
    return {"ok": True, "started": True}


@app.get("/api/ledger")
def api_ledger(uid: str = Depends(get_current_uid)) -> dict:
    udir = user_data_dir(uid)
    rt = load_runtime(udir)
    entries = ledger.load_ledger(udir)
    contacts = []
    for e in entries:
        name = e.get("display_name") or e.get("nickname") or ""
        spark = int(e.get("streak_days") or e.get("spark_days") or 0)
        contacts.append({
            "display_name": name,
            "nickname": name,
            "streak_days": spark,
            "spark_days": spark,
            "selected": bool(e.get("selected", False)),
            "last_status": e.get("last_status") or ("success" if e.get("last_sent_at") else "pending"),
            "last_sent_at": e.get("last_sent_at")
        })
    b_daily = rt.get("b_channel_daily") or {}
    return {
        "entries": entries,
        "contacts": contacts,
        "selected_count": sum(1 for e in entries if e.get("selected")),
        "pending_send": [
            {"display_name": e["display_name"], "send_channel": e["send_channel"]}
            for e in automation.compute_pending(udir)
        ],
        "contacts_at": rt.get("contacts_at"),
        "contacts_error": rt.get("contacts_error"),
        "fetching": worker.user_lock(uid).locked(),
        "harvesting": worker.user_lock(uid).locked(),
        "harvest_last": load_harvest_last(udir),
        "b_channel_daily": {
            "date": b_daily.get("date"),
            "count": b_daily.get("count", 0),
        },
    }


@app.post("/api/sync")
def api_sync(uid: str = Depends(get_current_uid)) -> dict:
    """与前端同步接口对齐"""
    _start_fetch_contacts(uid)
    return {"ok": True, "started": True}


@app.post("/api/ledger/selection")
def api_ledger_selection(body: SelectionBody, uid: str = Depends(get_current_uid)) -> dict:
    """一键保存选中的好友列表"""
    selected_set = set(body.selected_names or [])
    entries = ledger.load_ledger(user_data_dir(uid))
    changes = []
    for e in entries:
        name = e.get("display_name") or e.get("nickname")
        if name:
            changes.append({
                "display_name": name,
                "selected": name in selected_set
            })
    stats = ledger.set_selected(user_data_dir(uid), changes)
    return {"ok": True, **stats}


@app.post("/api/ledger/harvest-creator")
def api_harvest_creator(uid: str = Depends(get_current_uid)) -> dict:
    _start_harvest_creator(uid)
    return {"ok": True, "started": True}


@app.get("/api/ledger/stats")
def api_ledger_stats(uid: str = Depends(get_current_uid)) -> dict:
    return ledger.stats(user_data_dir(uid))


@app.put("/api/ledger")
def api_ledger_save(body: LedgerBody, uid: str = Depends(get_current_uid)) -> dict:
    changes: list[dict] = []
    for e in body.entries or []:
        name = str(e.get("display_name", "")).strip()
        if name and isinstance(e.get("selected"), bool):
            changes.append({
                "display_name": name,
                "selected": e["selected"],
                "selected_order": e.get("selected_order"),
            })
    stats = ledger.set_selected(user_data_dir(uid), changes)
    return {"ok": True, **stats}


@app.put("/api/config")
def api_config_save_put(body: dict = Body(...), uid: str = Depends(get_current_uid)) -> dict:
    """PUT /api/config：保存配置。"""
    return _do_config_save(body, uid)


@app.post("/api/config")
def api_config_save_post(body: dict = Body(...), uid: str = Depends(get_current_uid)) -> dict:
    """POST /api/config：保存配置（兼容前端两种请求方式）。"""
    return _do_config_save(body, uid)


def _do_config_save(body: dict, uid: str) -> dict:
    udir = user_data_dir(uid)
    try:
        raw_cfg = body.get("config") if isinstance(body, dict) and "config" in body and isinstance(body["config"], dict) else body
        cfg = save_config(raw_cfg, user_dir=udir)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    scheduler.apply_schedule(uid)
    return {"ok": True, "config": cfg}


@app.post("/api/run")
def api_run(body: RunBody, uid: str = Depends(get_current_uid)) -> dict:
    udir = user_data_dir(uid)
    targets = ledger.get_selected(udir)
    if not targets:
        cfg = load_config(udir)
        if not cfg.get("friends"):
            raise HTTPException(status_code=400, detail="未勾选任何好友！请先在「好友与消息」中勾选好友后再执行。")
    _start_run(uid, bool(body.dry or body.dry_run))
    return {"ok": True, "started": True}


@app.post("/api/reset-running")
def api_reset_running(uid: str = Depends(get_current_uid)) -> dict:
    """强制重置运行锁与 running 状态，避免卡死。"""
    udir = user_data_dir(uid)
    set_running(udir, False)
    if worker.user_lock(uid).locked():
        worker.release_user(uid)
    logger.info("[%s] 已强制重置后台运行状态", uid)
    return {"ok": True, "message": "运行状态已强制重置"}


_SAMESITE_MAP = {
    "strict": "Strict",
    "lax": "Lax",
    "none": "None",
    "no_restriction": "None",
    "unspecified": "Lax",
}


def _normalize_cookie(c: dict) -> dict:
    """归一化单个 cookie，使其能被 Playwright storage_state 接受。

    - sameSite 只接受 Strict/Lax/None；null / no_restriction / 其它非法值会被
      转成合法值或移除（Playwright 缺省为 Lax）。
    - expirationDate 转成 Playwright 的 expires。
    """
    nc = {k: v for k, v in c.items() if k != "sameSite"}
    if "expires" not in nc and nc.get("expirationDate") is not None:
        nc["expires"] = nc.pop("expirationDate")
    else:
        nc.pop("expirationDate", None)
    ss = c.get("sameSite")
    if isinstance(ss, str) and ss:
        mapped = _SAMESITE_MAP.get(ss.lower())
        if mapped:
            nc["sameSite"] = mapped
    return nc


def _normalize_uploaded_state(raw: bytes) -> bytes:
    """把上传的登录态文件归一化为 Playwright storage_state 格式。

    兼容两种格式：
    1) 标准 Playwright storage_state：{"cookies": [...], "origins": [...]}
    2) 纯 cookies 数组：[{name, value, domain, expirationDate, ...}]（浏览器导出常见）
    """
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="不是合法的 JSON 文件")

    if isinstance(data, dict):
        raw_cookies = data.get("cookies")
        if not isinstance(raw_cookies, list) or not raw_cookies:
            raise HTTPException(status_code=400, detail="缺少 cookies 字段，请确认是 Playwright 导出的登录态文件")
        cookies = [_normalize_cookie(c) for c in raw_cookies if isinstance(c, dict) and c.get("name")]
        normalized = {"cookies": cookies, "origins": data.get("origins") or []}
        return json.dumps(normalized, ensure_ascii=False).encode("utf-8")

    if isinstance(data, list):
        cookies = [_normalize_cookie(c) for c in data if isinstance(c, dict) and c.get("name")]
        if not cookies:
            raise HTTPException(status_code=400, detail="cookies 列表为空")
        normalized = {"cookies": cookies, "origins": []}
        return json.dumps(normalized, ensure_ascii=False).encode("utf-8")

    raise HTTPException(status_code=400, detail="登录态格式不正确：应为 Playwright 导出的 state.json")


@app.post("/api/upload-state")
async def api_upload_state(
    file: UploadFile = File(...),
    uid: str = Depends(get_current_uid),
) -> dict:
    udir = user_data_dir(uid)
    raw = await file.read()
    if len(raw) > 5 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="文件过大")
    normalized = _normalize_uploaded_state(raw)
    udir.mkdir(parents=True, exist_ok=True)
    (udir / "state.json").write_bytes(normalized)
    logger.info("[%s] 已更新登录态 state.json（%s 字节）", uid, len(normalized))
    update_runtime(
        udir,
        douyin_nickname=None,
        douyin_avatar_url=None,
        douyin_account_at=None,
        douyin_account_attempt_at=None,
    )
    threading.Thread(
        target=automation.refresh_douyin_account_info,
        args=(udir, uid),
        daemon=True,
    ).start()
    warning = _find_state_conflict(uid, udir)
    return {"ok": True, "size": len(normalized), "warning": warning}


@app.get("/api/logs")
def api_logs(n: int = 300, user: dict = Depends(get_current_user)) -> dict:
    lines = recent_logs(max(10, min(n, 600)))
    if not user.get("is_admin"):
        prefix = f"[{user['id']}]"
        lines = [ln for ln in lines if prefix in ln]
    return {"logs": "\n".join(lines)}


if __name__ == "__main__":
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8000"))
    uvicorn.run(app, host=host, port=port, log_level="info")

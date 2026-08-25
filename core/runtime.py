"""运行状态与日志。运行结果持久化到 data/runtime.json，日志同时写文件与内存环形缓冲。"""

from __future__ import annotations

import json
import logging
import threading
from collections import deque
from pathlib import Path

from .config import DATA_DIR

RUNTIME_PATH = DATA_DIR / "runtime.json"
LOG_DIR = DATA_DIR / "logs"

_lock = threading.Lock()
_ring: deque[str] = deque(maxlen=600)


def _default() -> dict:
    return {"session_status": "unknown", "running": False, "last_run": None, "history": []}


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


def _save_locked(user_dir: Path, rt: dict) -> None:
    """写入 runtime 文件（调用方须已持有 _lock）。"""
    path = user_dir / "runtime.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rt, ensure_ascii=False, indent=2), encoding="utf-8")

def _save(user_dir: Path, rt: dict) -> None:
    with _lock:
        _save_locked(user_dir, rt)


def set_running(user_dir: Path, value: bool) -> None:
    with _lock:
        rt = load_runtime(user_dir)
        rt["running"] = bool(value)
        _save_locked(user_dir, rt)


def record_run(user_dir: Path, result: dict) -> None:
    with _lock:
        rt = load_runtime(user_dir)
        rt["last_run"] = result
        history = rt.get("history", [])
        history.insert(0, result)
        rt["history"] = history[:30]

        if result.get("logged_out"):
            rt["session_status"] = "expired"
        elif result.get("ok") and not result.get("failed"):
            rt["session_status"] = "ok"
        elif result.get("ok"):
            rt["session_status"] = "partial"
        elif not result.get("failed"):
            rt["session_status"] = "ok"
        else:
            rt["session_status"] = "failed"
        _save_locked(user_dir, rt)


def record_contacts(user_dir: Path, data: dict) -> None:
    with _lock:
        rt = load_runtime(user_dir)
        rt["contacts"] = data.get("names", [])
        rt["contacts_at"] = data.get("at")
        rt["contacts_error"] = data.get("error")
        _save_locked(user_dir, rt)


def update_runtime(user_dir: Path = DATA_DIR, **fields) -> None:
    with _lock:
        rt = load_runtime(user_dir)
        rt.update(fields)
        _save_locked(user_dir, rt)


def record_harvest(user_dir: Path, harvest_last: dict | None) -> None:
    """持久化最近一次 creator 采集摘要，服务重启后不丢（台账数据本身持久化不受影响）。"""
    with _lock:
        rt = load_runtime(user_dir)
        if harvest_last is None:
            rt.pop("harvest_last", None)
        else:
            rt["harvest_last"] = harvest_last
        _save_locked(user_dir, rt)


def load_harvest_last(user_dir: Path = DATA_DIR) -> dict | None:
    """读取持久化的采集摘要；无记录返回 None。"""
    return load_runtime(user_dir).get("harvest_last")


class RingHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        try:
            _ring.append(self.format(record))
        except Exception:
            pass


def setup_logging() -> logging.Logger:
    logger = logging.getLogger("douyin-cloud-streak")
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    fh = logging.FileHandler(LOG_DIR / "app.log", encoding="utf-8")
    fh.setFormatter(fmt)
    logger.addHandler(fh)

    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    logger.addHandler(sh)

    rh = RingHandler()
    rh.setFormatter(fmt)
    logger.addHandler(rh)
    return logger


def recent_logs(n: int = 300) -> list[str]:
    return list(_ring)[-n:]

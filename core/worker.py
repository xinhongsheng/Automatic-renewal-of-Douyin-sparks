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


def cleanup_user(uid: str) -> None:
    """删除用户时调用，清理对应的 lock 对象，避免内存泄漏。"""
    with _user_locks_guard:
        _user_locks.pop(uid, None)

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

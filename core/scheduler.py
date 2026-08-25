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

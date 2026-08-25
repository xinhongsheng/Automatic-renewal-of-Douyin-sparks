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

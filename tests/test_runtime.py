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

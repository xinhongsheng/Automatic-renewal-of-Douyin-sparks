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

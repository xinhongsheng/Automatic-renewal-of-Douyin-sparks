from core import automation, ledger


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

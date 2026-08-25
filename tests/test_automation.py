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


# ── 抖音账号昵称获取 ────────────────────────────────────────────────────────

import json
from datetime import datetime, timedelta
from urllib.parse import quote


def _self_info_html(encoded: bool = True) -> str:
    info = {
        "uid": "123",
        "nickname": "小明",
        "avatarUrl": "https://p3-pc.douyinpic.com/avatar.jpeg",
        "cardEntries": [{"card_data": json.dumps({"is_order_card": True})}],
    }
    payload = json.dumps({"isLogin": True, "info": info}, ensure_ascii=False, separators=(",", ":"))
    body = quote(payload) if encoded else payload
    return f"<html>RENDER_DATA={body}</html>"


def test_parse_self_info_from_encoded_html():
    info = automation._parse_self_info_from_html(_self_info_html(encoded=True))
    assert info and info.get("nickname") == "小明"
    assert info.get("avatarUrl") == "https://p3-pc.douyinpic.com/avatar.jpeg"


def test_parse_self_info_from_plain_html():
    info = automation._parse_self_info_from_html(_self_info_html(encoded=False))
    assert info and info.get("nickname") == "小明"


def test_parse_self_info_returns_none_when_logged_out_or_broken():
    assert automation._parse_self_info_from_html("") is None
    assert automation._parse_self_info_from_html("isLogin%22%3Afalse") is None
    assert automation._parse_self_info_from_html("isLogin%22%3Atrue%2C%22info%22%3A%7B%22broken") is None


def _write_state(user_dir, cookies=None):
    user_dir.mkdir(parents=True, exist_ok=True)
    (user_dir / "state.json").write_text(
        json.dumps({"cookies": cookies or [
            {"name": "uid_tt", "value": "u1", "domain": ".douyin.com"},
            {"name": "sessionid", "value": "s" * 20, "domain": ".douyin.com"},
        ]}),
        encoding="utf-8",
    )


def test_get_account_info_falls_back_to_runtime_cache(tmp_path):
    _write_state(tmp_path)
    assert automation.get_douyin_account_info(tmp_path)["nickname"] is None

    automation.update_runtime(
        tmp_path,
        douyin_nickname="小明",
        douyin_avatar_url="https://x/a.jpeg",
        douyin_account_at=datetime.now().astimezone().isoformat(timespec="seconds"),
    )
    info = automation.get_douyin_account_info(tmp_path)
    assert info["has_state"] is True
    assert info["nickname"] == "小明"
    assert info["avatar_url"] == "https://x/a.jpeg"
    assert info["uid_tt"] == "u1"


def test_nickname_needs_refresh_ttl(tmp_path):
    _write_state(tmp_path)
    assert automation.nickname_needs_refresh(tmp_path) is True

    fresh = datetime.now().astimezone().isoformat(timespec="seconds")
    automation.update_runtime(tmp_path, douyin_nickname="小明", douyin_account_at=fresh)
    assert automation.nickname_needs_refresh(tmp_path) is False

    old = (datetime.now().astimezone() - timedelta(seconds=automation.NICKNAME_CACHE_TTL + 60)).isoformat(timespec="seconds")
    automation.update_runtime(tmp_path, douyin_account_at=old)
    assert automation.nickname_needs_refresh(tmp_path) is True


def test_nickname_needs_refresh_negative_cache(tmp_path):
    _write_state(tmp_path)
    fresh = datetime.now().astimezone().isoformat(timespec="seconds")
    automation.update_runtime(tmp_path, douyin_account_attempt_at=fresh)
    assert automation.nickname_needs_refresh(tmp_path) is False

    old = (datetime.now().astimezone() - timedelta(seconds=automation.NICKNAME_CACHE_TTL + 60)).isoformat(timespec="seconds")
    automation.update_runtime(tmp_path, douyin_account_attempt_at=old)
    assert automation.nickname_needs_refresh(tmp_path) is True


def test_refresh_douyin_account_info_caches_nickname(tmp_path, monkeypatch):
    _write_state(tmp_path)

    class FakeResp:
        text = _self_info_html(encoded=True)

    monkeypatch.setattr(automation.requests, "get", lambda *a, **kw: FakeResp())
    res = automation.refresh_douyin_account_info(tmp_path, uid="u")
    assert res["ok"] is True

    rt = json.loads((tmp_path / "runtime.json").read_text(encoding="utf-8"))
    assert rt["douyin_nickname"] == "小明"
    assert rt["douyin_avatar_url"] == "https://p3-pc.douyinpic.com/avatar.jpeg"
    assert automation.nickname_needs_refresh(tmp_path) is False


def test_refresh_douyin_account_info_without_state(tmp_path):
    assert automation.refresh_douyin_account_info(tmp_path)["ok"] is False


def test_refresh_douyin_account_info_logged_out(tmp_path, monkeypatch):
    _write_state(tmp_path)

    class FakeResp:
        text = "<html>isLogin%22%3Afalse</html>"

    monkeypatch.setattr(automation.requests, "get", lambda *a, **kw: FakeResp())
    assert automation.refresh_douyin_account_info(tmp_path)["ok"] is False
    assert automation.nickname_needs_refresh(tmp_path) is False

    rt = json.loads((tmp_path / "runtime.json").read_text(encoding="utf-8"))
    assert rt.get("douyin_nickname") is None
    assert rt.get("douyin_account_attempt_at")

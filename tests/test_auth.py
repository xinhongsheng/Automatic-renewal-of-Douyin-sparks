from core import auth


def test_create_user_normalizes_and_hashes(tmp_path):
    u = auth.create_user("Alice", "secret123", data_dir=tmp_path)
    assert u["username"] == "alice"
    assert u["id"]
    assert "password_hash" in u and "salt" in u
    assert auth.verify_password(u, "secret123")
    assert not auth.verify_password(u, "wrong")


def test_duplicate_username_rejected(tmp_path):
    auth.create_user("bob", "secret123", data_dir=tmp_path)
    try:
        auth.create_user("bob", "other456", data_dir=tmp_path)
        assert False, "expected ValueError"
    except ValueError:
        pass


def test_invite_code_consume_once(tmp_path):
    code = auth.create_invite_code(data_dir=tmp_path)
    assert auth.consume_invite_code(code, "u1", data_dir=tmp_path) is True
    assert auth.consume_invite_code(code, "u2", data_dir=tmp_path) is False


def test_token_roundtrip(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "test-secret-key")
    token = auth.sign_token("uid-1", ttl_days=30)
    assert auth.verify_token(token) == "uid-1"
    assert auth.verify_token(token + "x") is None
    assert auth.verify_token("") is None


def test_token_expired(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "test-secret-key")
    token = auth.sign_token("uid-1", ttl_days=-1)  # 已过期
    assert auth.verify_token(token) is None


def test_delete_invite_code(tmp_path):
    code = auth.create_invite_code(data_dir=tmp_path)
    assert auth.delete_invite_code(code, data_dir=tmp_path) is True
    assert code not in [c["code"] for c in auth.list_invite_codes(data_dir=tmp_path)]
    assert auth.delete_invite_code(code, data_dir=tmp_path) is False


def test_change_password_success(tmp_path):
    u = auth.create_user("carol", "secret123", data_dir=tmp_path)
    res = auth.change_password(u["id"], "secret123", "newpass456", data_dir=tmp_path)
    assert res["ok"] is True
    fresh = auth.get_user(u["id"], data_dir=tmp_path)
    assert auth.verify_password(fresh, "newpass456")
    assert not auth.verify_password(fresh, "secret123")


def test_change_password_wrong_old_password(tmp_path):
    u = auth.create_user("dave", "secret123", data_dir=tmp_path)
    res = auth.change_password(u["id"], "wrong-old", "newpass456", data_dir=tmp_path)
    assert res["ok"] is False
    assert auth.verify_password(auth.get_user(u["id"], data_dir=tmp_path), "secret123")


def test_change_password_too_short_or_missing_user(tmp_path):
    u = auth.create_user("erin", "secret123", data_dir=tmp_path)
    assert auth.change_password(u["id"], "secret123", "12345", data_dir=tmp_path)["ok"] is False
    assert auth.change_password("no-such-uid", "secret123", "newpass456", data_dir=tmp_path)["ok"] is False

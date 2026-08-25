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

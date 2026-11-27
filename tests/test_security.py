import hashlib
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from Backend.database.db import MusicDB
from Backend.security import (
    decrypt_secret,
    encrypt_secret,
    hash_password,
    hash_token,
    is_hashed_password,
    password_needs_upgrade,
    verify_password,
)
from Backend.subsonic.auth import cache_user, uncache_user, verify_subsonic_auth
from Backend.web.router import api_change_profile_password


def test_password_hash_round_trip():
    stored = hash_password("correct horse battery staple")
    assert is_hashed_password(stored)
    assert password_needs_upgrade(stored) is False
    assert verify_password("correct horse battery staple", stored) is True
    assert verify_password("wrong", stored) is False


def test_legacy_plaintext_password_is_accepted_and_flagged():
    assert password_needs_upgrade("plain-secret") is True
    assert verify_password("plain-secret", "plain-secret") is True
    assert verify_password("other", "plain-secret") is False


def test_token_fingerprint_is_stable_and_opaque():
    token = "a" * 48
    assert hash_token(token) == hash_token(token)
    assert hash_token(token) != hash_token("b" * 48)
    assert token not in hash_token(token)


@pytest.mark.asyncio
async def test_create_user_hashes_password():
    mock_db = MagicMock()
    mock_db.users.update_one = AsyncMock()

    with patch("Backend.database.db._db", mock_db):
        await MusicDB.create_user({"username": "Tester", "password": "secret123"})

    update = mock_db.users.update_one.call_args
    stored = update.args[1]["$setOnInsert"]["password_hash"]
    assert is_hashed_password(stored)
    assert verify_password("secret123", stored) is True
    assert "$setOnInsert" in update.args[1]


@pytest.mark.asyncio
async def test_authenticate_user_flags_legacy_password():
    mock_db = MagicMock()
    mock_db.users.find_one = AsyncMock(return_value={
        "username": "tester",
        "password": "secret123",
    })

    with patch("Backend.database.db._db", mock_db):
        user, needs_upgrade = await MusicDB.authenticate_user("Tester", "secret123")

    assert user["username"] == "tester"
    assert needs_upgrade is True


@pytest.mark.asyncio
async def test_create_session_uses_lowercase_username():
    mock_db = MagicMock()
    mock_db.sessions.insert_one = AsyncMock()

    with patch("Backend.database.db._db", mock_db):
        session = await MusicDB.create_session("Tester", ip="127.0.0.1")

    assert session["username"] == "tester"
    assert session["session_id"]
    inserted = mock_db.sessions.insert_one.call_args.args[0]
    assert inserted["ip"] == "127.0.0.1"


@pytest.mark.asyncio
async def test_personal_token_stores_only_hash():
    mock_db = MagicMock()
    mock_db.api_tokens.insert_one = AsyncMock()

    with patch("Backend.database.db._db", mock_db), \
            patch.object(MusicDB, "get_auth_master_secret", return_value="server-key"):
        info, raw_token = await MusicDB.create_personal_token("Tester", "Phone")

    stored = mock_db.api_tokens.insert_one.call_args.args[0]
    assert "token" not in stored
    assert stored["token_hash"] == hash_token(raw_token)
    assert decrypt_secret(stored["token_secret_enc"], "server-key") == raw_token
    assert stored["is_personal"] is True
    assert info["masked"].startswith(raw_token[:8])
    assert info["masked"].endswith(raw_token[-6:])
    assert info["salt_auth_ready"] is True
    assert "token_hash" not in info
    assert "token_secret_enc" not in info


@pytest.mark.asyncio
async def test_password_change_revokes_other_sessions():
    request = MagicMock(spec=Request)
    request.session = {
        "authenticated": True,
        "username": "tester",
        "is_admin": False,
        "session_id": "current-session",
    }
    request.json = AsyncMock(return_value={
        "current_password": "old-password",
        "new_password": "new-password",
        "confirm_password": "new-password",
    })
    request.client = MagicMock(host="127.0.0.1")
    request.headers = {}

    user_doc = {
        "username": "tester",
        "password_hash": hash_password("old-password"),
    }

    with patch("Backend.web.router.MusicDB.get_user", new_callable=AsyncMock) as mock_get, \
            patch("Backend.web.router.MusicDB.set_user_password", new_callable=AsyncMock) as mock_set, \
            patch("Backend.web.router.MusicDB.delete_user_sessions", new_callable=AsyncMock) as mock_delete, \
            patch("Backend.web.router.cache_user"), \
            patch("Backend.web.router.get_effective_subsonic_creds", return_value=("admin", "admin")):
        mock_get.return_value = user_doc
        response = await api_change_profile_password(request)

    assert response["status"] == "ok"
    assert mock_set.call_args.args == ("tester", "new-password")
    assert mock_set.call_args.kwargs["create_if_missing"] is True
    assert mock_delete.call_args.kwargs["except_session_id"] == "current-session"


@pytest.mark.asyncio
async def test_password_change_rejects_bad_current_password():
    request = MagicMock(spec=Request)
    request.session = {"authenticated": True, "username": "tester"}
    request.json = AsyncMock(return_value={
        "current_password": "wrong",
        "new_password": "new-password",
        "confirm_password": "new-password",
    })

    with patch("Backend.web.router.MusicDB.get_user", new_callable=AsyncMock) as mock_get, \
            patch("Backend.web.router.get_effective_subsonic_creds", return_value=("admin", "admin")):
        mock_get.return_value = {"username": "tester", "password_hash": hash_password("old-password")}
        with pytest.raises(HTTPException) as exc_info:
            await api_change_profile_password(request)

    assert exc_info.value.status_code == 400
    assert "Current password" in exc_info.value.detail


def test_encrypted_subsonic_secret_round_trip():
    encrypted = encrypt_secret("app-password", "server-key")
    assert "app-password" not in encrypted
    assert encrypted.startswith("aesgcm1$")
    assert len(encrypted.split("$")) == 3
    assert decrypt_secret(encrypted, "server-key") == "app-password"
    assert decrypt_secret(encrypted, "wrong-key") == ""


def test_aesgcm_detects_tampering():
    from Backend.security import _b64decode, _b64encode

    prefix, nonce, ciphertext = encrypt_secret("secret", "server-key").split("$")
    raw = bytearray(_b64decode(ciphertext))
    raw[0] ^= 0x01
    tampered = "$".join([prefix, nonce, _b64encode(bytes(raw))])
    assert decrypt_secret(tampered, "server-key") == ""


def test_legacy_secretbox_values_can_still_be_read():
    """Development databases with the old custom format need no migration."""
    import hashlib
    import hmac

    from Backend.security import (
        LEGACY_SECRET_ENC_PREFIX,
        _b64encode,
        _keystream,
        _secret_key,
        _xor_bytes,
    )

    key = _secret_key("server-key")
    nonce = b"\x01" * 16
    raw = b"legacy-password"
    ciphertext = _xor_bytes(raw, _keystream(key, nonce, len(raw)))
    mac = hmac.new(
        key,
        LEGACY_SECRET_ENC_PREFIX.encode("ascii") + b"$" + nonce + ciphertext,
        hashlib.sha256,
    ).digest()
    legacy = "$".join([
        LEGACY_SECRET_ENC_PREFIX,
        _b64encode(nonce),
        _b64encode(ciphertext),
        _b64encode(mac),
    ])
    assert decrypt_secret(legacy, "server-key") == "legacy-password"


def test_subsonic_token_auth_with_hashed_password():
    username = "appuser"
    password = "hashed-app-password"
    cache_user({
        "username": username,
        "password_hash": hash_password(password),
        "subsonic_secret_enc": encrypt_secret(password, "server-key"),
    })
    salt = "client-salt"
    token = hashlib.md5((password + salt).encode("utf-8")).hexdigest()

    try:
        with patch(
            "Backend.subsonic.auth.get_effective_subsonic_creds",
            return_value=("env-admin", "env-password"),
        ), patch(
            "Backend.database.db.MusicDB.get_auth_master_secret",
            return_value="server-key",
        ):
            assert verify_subsonic_auth(u=username, p=password) is True
            assert verify_subsonic_auth(u=username, t=token, s=salt) is True
            assert verify_subsonic_auth(u=username, t="bad-token", s=salt) is False
    finally:
        uncache_user(username)


@pytest.mark.asyncio
async def test_migrate_auth_records_backfills_subsonic_secret():
    password = "server-password"

    class FakeCursor:
        def __init__(self, docs):
            self.docs = docs

        def __aiter__(self):
            async def generate():
                for doc in self.docs:
                    yield doc
            return generate()

    user_doc = {
        "_id": "user-1",
        "username": "tester",
        "password_hash": hash_password(password),
    }
    mock_db = MagicMock()
    mock_db.users.update_one = AsyncMock()
    mock_db.api_tokens.update_one = AsyncMock()

    def users_find(query, projection=None):
        if "password_hash" in query:
            return FakeCursor([user_doc])
        return FakeCursor([])

    mock_db.users.find.side_effect = users_find
    mock_db.api_tokens.find.return_value = FakeCursor([])

    with patch("Backend.database.db._db", mock_db), \
            patch.object(MusicDB, "get_cached_setting", return_value=password):
        await MusicDB.migrate_auth_records()

    updates = [call.args[1] for call in mock_db.users.update_one.call_args_list]
    assert any("subsonic_secret_enc" in update.get("$set", {}) for update in updates)


@pytest.mark.asyncio
async def test_personal_token_works_as_subsonic_password():
    from Backend.subsonic.auth import verify_subsonic_auth_async

    token_doc = {
        "username": "tokenuser",
        "is_active": True,
        "expires_at": None,
        "is_personal": True,
    }
    with patch(
        "Backend.database.db.MusicDB.get_api_token",
        new_callable=AsyncMock,
        return_value=token_doc,
    ):
        assert await verify_subsonic_auth_async(u="tokenuser", p="raw-token") is True


@pytest.mark.asyncio
async def test_open_subsonic_api_key_auth():
    from Backend.subsonic.auth import verify_api_key

    token_doc = {
        "username": "tokenuser",
        "is_active": True,
        "expires_at": None,
        "is_personal": True,
    }
    with patch(
        "Backend.database.db.MusicDB.get_api_token",
        new_callable=AsyncMock,
        return_value=token_doc,
    ):
        assert await verify_api_key("api-key-value") is True

    token_doc = dict(token_doc, expires_at=1)
    with patch(
        "Backend.database.db.MusicDB.get_api_token",
        new_callable=AsyncMock,
        return_value=token_doc,
    ):
        assert await verify_api_key("expired-key") is False


@pytest.mark.asyncio
async def test_personal_token_works_in_salted_token_mode():
    from Backend.subsonic.auth import verify_subsonic_auth_async

    raw_token = "token-secret-123456"
    salt = "client-salt"
    token = hashlib.md5((raw_token + salt).encode("utf-8")).hexdigest()
    token_entries = [{"secret": raw_token, "expires_at": None}]

    with patch.object(
        MusicDB,
        "get_token_auth_secrets",
        new_callable=AsyncMock,
        return_value=token_entries,
    ), patch.object(
        MusicDB,
        "get_user",
        new_callable=AsyncMock,
        return_value=None,
    ):
        assert await verify_subsonic_auth_async(u="tokenuser", t=token, s=salt) is True
        assert await verify_subsonic_auth_async(u="tokenuser", t="bad", s=salt) is False

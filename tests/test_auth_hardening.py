"""Regression tests for authentication/authorisation hardening."""

import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from Backend.database.db import MusicDB
from Backend.security import (
    PASSWORD_HASH_PREFIX,
    encrypt_secret,
    hash_password,
    password_needs_upgrade,
    verify_password,
)


@pytest.mark.asyncio
async def test_session_validation_fails_closed_without_db():
    with patch("Backend.database.db._db", None):
        assert await MusicDB.is_session_valid("anything", "admin") is False


@pytest.mark.asyncio
async def test_expired_session_is_rejected():
    doc = {
        "session_id": "sid",
        "username": "tester",
        "expires_at": time.time() - 1,
        "last_seen": time.time(),
    }
    with patch("Backend.database.db._db", MagicMock()), patch.object(
        MusicDB, "get_session", new_callable=AsyncMock, return_value=doc
    ):
        assert await MusicDB.is_session_valid("sid", "tester") is False


@pytest.mark.asyncio
async def test_admin_token_expiry_and_quota_are_enforced():
    expired = {"is_active": True, "is_admin": True, "expires_at": time.time() - 10}
    with patch.object(MusicDB, "get_api_token", new_callable=AsyncMock, return_value=expired):
        assert (await MusicDB.verify_token_access("tok"))["reason"] == "expired"

    over_quota = {
        "is_active": True,
        "is_admin": True,
        "expires_at": None,
        "daily_limit_gb": 1.0,
        "usage": {"daily_bytes": 2 * 1024**3, "monthly_bytes": 0},
    }
    with patch.object(MusicDB, "get_api_token", new_callable=AsyncMock, return_value=over_quota):
        assert (await MusicDB.verify_token_access("tok"))["reason"] == "daily_limit_exceeded"


@pytest.mark.asyncio
async def test_create_user_does_not_overwrite_existing_account():
    mock_db = MagicMock()
    mock_db.users.update_one = AsyncMock(return_value=MagicMock(upserted_id=None))
    with patch("Backend.database.db._db", mock_db):
        with pytest.raises(ValueError, match="already exists"):
            await MusicDB.create_user({"username": "admin", "password": "new-pass"})


@pytest.mark.asyncio
async def test_update_user_rejects_direct_hash_injection():
    mock_db = MagicMock()
    mock_db.users.update_one = AsyncMock(return_value=MagicMock(matched_count=1))
    with patch("Backend.database.db._db", mock_db):
        await MusicDB.update_user("someone", {"password_hash": "plain", "email": "x@y.test"})
    update = mock_db.users.update_one.call_args.args[1]["$set"]
    assert "password_hash" not in update
    assert update["email"] == "x@y.test"


@pytest.mark.asyncio
async def test_update_settings_cannot_overwrite_auth_secret():
    mock_db = MagicMock()
    mock_db.settings.update_one = AsyncMock()
    mock_db.settings.find_one = AsyncMock(return_value={"auth_secret": "safe"})
    with patch("Backend.database.db._db", mock_db):
        await MusicDB.update_settings({"auth_secret": "attacker", "streaming_chunk_size_kb": "256"})
    update = mock_db.settings.update_one.call_args.args[1]["$set"]
    assert "auth_secret" not in update
    assert update["streaming_chunk_size_kb"] == 256


@pytest.mark.asyncio
async def test_password_change_preserves_existing_admin_role():
    mock_db = MagicMock()
    mock_db.users.update_one = AsyncMock()
    with patch("Backend.database.db._db", mock_db):
        await MusicDB.set_user_password("admin", "new-pass", is_admin=False)
    payload = mock_db.users.update_one.call_args.args[1]
    assert "adminRole" not in payload["$set"]
    assert payload["$setOnInsert"]["adminRole"] is False


def test_password_hash_iterations_are_bounded():
    weak = f"{PASSWORD_HASH_PREFIX}$1$c2FsdA$aGFzaA"
    assert verify_password("anything", weak) is False
    assert password_needs_upgrade(weak) is True
    strong = hash_password("long-enough-passphrase")
    assert verify_password("long-enough-passphrase", strong) is True
    assert password_needs_upgrade(strong) is False


@pytest.mark.asyncio
async def test_admin_tokens_are_not_stored_in_plaintext():
    mock_db = MagicMock()
    mock_db.api_tokens.insert_one = AsyncMock()
    with patch("Backend.database.db._db", mock_db), patch.object(
        MusicDB, "get_auth_master_secret", return_value="server-key"
    ):
        await MusicDB.create_personal_token("Tester", "Phone")
        await MusicDB.create_api_token("Admin key", "admin", is_admin=True)

        for call in mock_db.api_tokens.insert_one.call_args_list:
            assert "token" not in call.args[0]

        # The admin console can still decrypt the secret from the encrypted copy.
        encrypted = encrypt_secret("recoverable-token", "server-key")
        public = MusicDB._public_token({
            "id": "t1",
            "username": "admin",
            "token_prefix": "recove",
            "token_suffix": "token",
            "token_secret_enc": encrypted,
            "is_personal": False,
        })
        assert public["token"] == "recoverable-token"
        assert public["has_secret"] is True

        personal = MusicDB._public_token({
            "id": "t2",
            "username": "tester",
            "token_secret_enc": encrypted,
            "is_personal": True,
        })
        assert "token" not in personal

import hashlib
from unittest.mock import AsyncMock, patch

import pytest
from Backend.config import Config
from Backend.database.db import MusicDB
from Backend.security import hash_password
from Backend.subsonic import auth as auth_module
from Backend.subsonic.auth import (
    verify_subsonic_auth,
    safe_str_compare,
    _FAILED_ATTEMPTS,
)


def test_safe_str_compare():
    assert safe_str_compare("secret123", "secret123") is True
    assert safe_str_compare("secret123", "secret124") is False
    assert safe_str_compare("", "") is True
    assert safe_str_compare("abc", "abcd") is False


def test_plain_password_auth():
    Config.SUBSONIC_USER = "admin"
    Config.SUBSONIC_PASS = "hunter2"

    assert verify_subsonic_auth(u="admin", p="hunter2") is True
    assert verify_subsonic_auth(u="admin", p="wrong") is False
    assert verify_subsonic_auth(u="wrong", p="hunter2") is False


def test_hex_encoded_password_auth():
    Config.SUBSONIC_USER = "admin"
    Config.SUBSONIC_PASS = "hunter2"

    hex_pass = "enc:" + "hunter2".encode("utf-8").hex()
    assert verify_subsonic_auth(u="admin", p=hex_pass) is True


def test_token_and_salt_auth():
    Config.SUBSONIC_USER = "admin"
    Config.SUBSONIC_PASS = "hunter2"

    salt = "somesalt123"
    token = hashlib.md5(f"hunter2{salt}".encode("utf-8")).hexdigest()

    assert verify_subsonic_auth(u="admin", t=token, s=salt) is True
    assert verify_subsonic_auth(u="admin", t="wrongtoken", s=salt) is False


def test_auth_rate_limiting():
    Config.SUBSONIC_USER = "admin"
    Config.SUBSONIC_PASS = "hunter2"
    client_ip = "192.0.2.42"

    # Reset test IP state
    _FAILED_ATTEMPTS.pop(client_ip, None)

    # Trigger 10 failures to reach _MAX_FAILURES
    for _ in range(10):
        verify_subsonic_auth(u="admin", p="badpass", client_ip=client_ip)

    # 11th attempt should be blocked by rate limit
    blocked = verify_subsonic_auth(u="admin", p="hunter2", client_ip=client_ip)
    assert blocked is False

    # Clean up
    _FAILED_ATTEMPTS.pop(client_ip, None)


def test_docker_private_ip_rate_limiting():
    Config.SUBSONIC_USER = "admin"
    Config.SUBSONIC_PASS = "hunter2"
    container_ip = "172.20.0.10"
    _FAILED_ATTEMPTS.pop(container_ip, None)

    for _ in range(10):
        verify_subsonic_auth(u="admin", p="badpass", client_ip=container_ip)

    assert verify_subsonic_auth(u="admin", p="hunter2", client_ip=container_ip) is False
    _FAILED_ATTEMPTS.pop(container_ip, None)


def test_failure_map_prunes_stale_ips_at_most_once_per_interval(monkeypatch):
    monkeypatch.setattr(auth_module, "_last_failure_prune", None)
    monkeypatch.setattr(auth_module.time, "time", lambda: 1000.0)
    auth_module._FAILED_ATTEMPTS.clear()
    stale_ip = "198.51.100.200"
    recent_ip = "198.51.100.201"
    auth_module._FAILED_ATTEMPTS[stale_ip] = [700.0, 705.0]
    auth_module._FAILED_ATTEMPTS[recent_ip] = [990.0]

    assert auth_module.is_ip_rate_limited("192.0.2.99") is False
    assert stale_ip not in auth_module._FAILED_ATTEMPTS
    assert auth_module._FAILED_ATTEMPTS[recent_ip] == [990.0]

    # A second stale IP must wait for the next sweep rather than being scanned
    # on every request.
    another_stale_ip = "198.51.100.202"
    auth_module._FAILED_ATTEMPTS[another_stale_ip] = [700.0]
    assert auth_module.is_ip_rate_limited("192.0.2.98") is False
    assert another_stale_ip in auth_module._FAILED_ATTEMPTS
    auth_module._FAILED_ATTEMPTS.clear()


def test_pruning_keeps_per_ip_rate_limit_and_success_reset(monkeypatch):
    monkeypatch.setattr(auth_module, "_last_failure_prune", None)
    monkeypatch.setattr(auth_module.time, "time", lambda: 2000.0)
    ip = "192.0.2.44"
    auth_module._FAILED_ATTEMPTS.clear()
    try:
        for _ in range(auth_module._MAX_FAILURES):
            auth_module.record_auth_failure(ip)
        assert auth_module.is_ip_rate_limited(ip) is True
        auth_module.record_auth_success(ip)
        assert ip not in auth_module._FAILED_ATTEMPTS
        assert auth_module.is_ip_rate_limited(ip) is False
    finally:
        auth_module._FAILED_ATTEMPTS.clear()


def test_failure_map_is_bounded_and_evicts_least_recently_used(monkeypatch):
    monkeypatch.setattr(auth_module.time, "time", lambda: 3000.0)
    auth_module._FAILED_ATTEMPTS.clear()
    try:
        for index in range(auth_module._MAX_TRACKED_IPS + 10):
            auth_module.record_auth_failure(f"192.0.2.{index}")

        assert len(auth_module._FAILED_ATTEMPTS) == auth_module._MAX_TRACKED_IPS
        assert "192.0.2.0" not in auth_module._FAILED_ATTEMPTS
        newest = f"192.0.2.{auth_module._MAX_TRACKED_IPS + 9}"
        assert newest in auth_module._FAILED_ATTEMPTS

        # Touching an older retained entry makes it the most recently used one,
        # so the next eviction drops a different IP.
        survivor = "192.0.2.11"
        assert survivor in auth_module._FAILED_ATTEMPTS
        auth_module.record_auth_failure(survivor)
        auth_module.record_auth_failure("198.51.100.1")
        assert len(auth_module._FAILED_ATTEMPTS) == auth_module._MAX_TRACKED_IPS
        assert survivor in auth_module._FAILED_ATTEMPTS
        assert "192.0.2.10" not in auth_module._FAILED_ATTEMPTS
    finally:
        auth_module._FAILED_ATTEMPTS.clear()


@pytest.mark.asyncio
async def test_token_as_password_requires_matching_owned_token(monkeypatch):
    """A blank or mismatched token owner must never authenticate as ``u``."""
    monkeypatch.setattr(MusicDB, "_settings_cache", {})
    monkeypatch.setattr(Config, "SUBSONIC_USER", "admin")
    monkeypatch.setattr(Config, "SUBSONIC_PASS", "strong-env-password")
    blank_owner = {"username": "  ", "is_admin": True, "is_active": True}
    with patch.object(
        MusicDB, "get_api_token", new_callable=AsyncMock, return_value=blank_owner
    ):
        assert await auth_module.verify_subsonic_auth_async(
            u="admin", p="blank-owner-token"
        ) is False
        assert await auth_module.verify_subsonic_auth_async(
            p="blank-owner-token"
        ) is False

    other_owner = {"username": "bob", "is_admin": True, "is_active": True}
    with patch.object(
        MusicDB, "get_api_token", new_callable=AsyncMock, return_value=other_owner
    ):
        assert await auth_module.verify_subsonic_auth_async(
            u="admin", p="bobs-token"
        ) is False
        assert await auth_module.verify_subsonic_auth_async(
            u="bob", p="bobs-token"
        ) is True


@pytest.mark.asyncio
async def test_user_lookup_outage_fails_closed(monkeypatch):
    """DB errors must not let the rotated-out env password back in."""
    monkeypatch.setattr(MusicDB, "_settings_cache", {})
    monkeypatch.setattr(Config, "SUBSONIC_USER", "admin")
    monkeypatch.setattr(Config, "SUBSONIC_PASS", "old-env-password")
    auth_module._USERS_CACHE.clear()
    with patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, side_effect=OSError("db down")
    ), patch(
        "Backend.subsonic.auth.verify_subsonic_auth", new_callable=AsyncMock, return_value=True
    ) as sync_verify:
        assert await auth_module.verify_subsonic_auth_async(
            u="admin", p="old-env-password"
        ) is False
    sync_verify.assert_not_awaited()


@pytest.mark.asyncio
async def test_warm_user_cache_cannot_keep_a_revoked_password_valid(monkeypatch):
    """A cached account must be re-read before every password authentication."""
    monkeypatch.setattr(MusicDB, "_settings_cache", {})
    monkeypatch.setattr(Config, "SUBSONIC_USER", "admin")
    monkeypatch.setattr(Config, "SUBSONIC_PASS", "env-password")
    auth_module._USERS_CACHE.clear()
    auth_module.cache_user(
        {"username": "bob", "password": "revoked-password", "password_source": "db"}
    )

    with patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, return_value=None
    ) as get_user:
        assert await auth_module.verify_subsonic_auth_async(
            u="bob", p="revoked-password"
        ) is False
    get_user.assert_awaited_once_with("bob")
    assert "bob" not in auth_module._USERS_CACHE


@pytest.mark.asyncio
async def test_warm_user_cache_is_refreshed_from_live_document(monkeypatch):
    """A rotated password must replace, not join, the stale cached credential."""
    monkeypatch.setattr(MusicDB, "_settings_cache", {})
    monkeypatch.setattr(Config, "SUBSONIC_USER", "admin")
    monkeypatch.setattr(Config, "SUBSONIC_PASS", "env-password")
    auth_module._USERS_CACHE.clear()
    auth_module.cache_user(
        {"username": "bob", "password": "old-password", "password_source": "db"}
    )
    fresh_doc = {
        "username": "bob",
        "password_hash": hash_password("new-password"),
        "password_source": "db",
    }

    with patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, return_value=fresh_doc
    ) as get_user:
        assert await auth_module.verify_subsonic_auth_async(
            u="bob", p="old-password"
        ) is False
        assert await auth_module.verify_subsonic_auth_async(
            u="bob", p="new-password"
        ) is True
    assert get_user.await_count == 2
    cached = auth_module._USERS_CACHE["bob"]
    assert cached["password_hash"] == fresh_doc["password_hash"]


@pytest.mark.asyncio
async def test_missing_user_document_preserves_env_fallback(monkeypatch):
    """The env credential still works when no user document exists at all."""
    monkeypatch.setattr(MusicDB, "_settings_cache", {})
    monkeypatch.setattr(Config, "SUBSONIC_USER", "admin")
    monkeypatch.setattr(Config, "SUBSONIC_PASS", "env-password")
    auth_module._USERS_CACHE.clear()
    auth_module.cache_user(
        {"username": "admin", "password": "deleted-password", "password_source": "db"}
    )

    with patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, return_value=None
    ) as get_user:
        assert await auth_module.verify_subsonic_auth_async(
            u="admin", p="deleted-password"
        ) is False
        assert await auth_module.verify_subsonic_auth_async(
            u="admin", p="env-password"
        ) is True
    get_user.assert_awaited()
    assert "admin" not in auth_module._USERS_CACHE

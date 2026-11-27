"""Regression tests for Subsonic authentication/authorization hardening."""

import json
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from starlette.datastructures import QueryParams

from Backend.config import Config
from Backend.database.db import MusicDB
from Backend.streaming.analytics import extract_client_ip
from Backend.subsonic import auth as auth_module
from Backend.subsonic import router as router_module
from Backend.subsonic.router import (
    COVER_ART_RESERVE_BYTES,
    FALLBACK_RESERVE_BYTES,
    MAX_LIST_COUNT,
    MAX_PARAM_BODY_BYTES,
    _cache_bounded_param_body,
    _deactivate_tokens_for_username,
    _id_param,
    authenticate_subsonic,
    change_password,
    check_auth,
    create_playlist,
    create_user,
    delete_playlist,
    delete_user,
    get_album,
    get_artist,
    get_cover_art,
    get_license,
    get_params,
    get_playlist,
    get_playlists,
    get_similar_songs2,
    get_song,
    get_songs_by_genre,
    get_starred,
    get_top_songs,
    get_user,
    get_users,
    ping,
    search,
    star,
    stream_song,
    unstar,
    update_playlist,
    update_user,
)

STRONG_PASSWORD = "s3cret-long-passphrase"


def make_request(
    params=None,
    method="GET",
    headers=None,
    client_host="192.0.2.77",
    json_body=None,
):
    # A plain MagicMock is used because MagicMock(spec=Request) is falsy with
    # this Starlette version, which short-circuits extract_client_ip().
    req = MagicMock()
    req.query_params = QueryParams(params or {})
    req.method = method
    req.headers = headers or {}
    req.client = SimpleNamespace(host=client_host)
    if json_body is not None:
        req.json = AsyncMock(return_value=json_body)
    return req


def error_code(response):
    payload = json.loads(response.body)["subsonic-response"]
    return payload.get("error", {}).get("code"), payload.get("status")


@pytest.fixture(autouse=True)
def clear_user_cache():
    auth_module._USERS_CACHE.clear()
    router_module._COVER_CACHE.clear()
    yield
    auth_module._USERS_CACHE.clear()
    router_module._COVER_CACHE.clear()


@pytest.fixture(autouse=True)
def deactivate_tokens_spy():
    """Observe token revocation on every password change under test."""
    with patch.object(
        MusicDB,
        "deactivate_tokens_for_username",
        new_callable=AsyncMock,
        create=True,
    ) as deactivate:
        yield deactivate


@pytest.mark.asyncio
async def test_get_params_attaches_client_ip_and_ignores_spoofed_value():
    req = make_request(
        {"_client_ip": "198.51.100.99", "u": "bob"},
        headers={"x-forwarded-for": "203.0.113.5"},
    )
    params = await get_params(req)
    assert params["_client_ip"] == "192.0.2.77"


@pytest.mark.asyncio
async def test_get_params_rejects_oversized_unauthenticated_body():
    oversized = "x" * (1048576 + 1)
    req = make_request(
        method="POST",
        headers={"content-type": "application/json"},
        json_body={"data": oversized},
    )
    result = await get_params(req)
    assert error_code(result) == (413, "failed")
    assert result.status_code == 413

    # Endpoints surface the Subsonic error before authentication runs.
    with patch(
        "Backend.subsonic.router.check_auth", new_callable=AsyncMock, return_value=False
    ) as check:
        response = await ping(req)
    assert error_code(response) == (413, "failed")
    check.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_params_rejects_oversized_declared_form_body():
    req = make_request(
        method="POST",
        headers={
            "content-type": "application/x-www-form-urlencoded",
            "content-length": str(1048576 + 1),
        },
    )
    req.form = AsyncMock(return_value={})
    result = await get_params(req)
    assert error_code(result) == (413, "failed")
    req.form.assert_not_awaited()


@pytest.mark.asyncio
async def test_check_auth_uses_request_ip_and_still_accepts_plain_dicts():
    with patch(
        "Backend.subsonic.auth.verify_subsonic_auth_async",
        new_callable=AsyncMock,
        return_value=True,
    ) as verify:
        assert await check_auth({"u": "bob", "p": "pw", "_client_ip": "203.0.113.7"}) is True
        assert verify.call_args.kwargs["client_ip"] == "203.0.113.7"
        assert await check_auth({"u": "bob", "p": "pw"}) is True
        assert verify.call_args.kwargs["client_ip"] is None

    with patch(
        "Backend.subsonic.auth.verify_api_key",
        new_callable=AsyncMock,
        return_value=True,
    ) as verify_key:
        assert await check_auth({"apiKey": "key", "_client_ip": "203.0.113.8"}) is True
        assert verify_key.call_args.kwargs["client_ip"] == "203.0.113.8"


def test_auth_failure_uses_api_key_error_code():
    response = router_module._auth_failure({"apiKey": "bad"})
    assert error_code(response) == (44, "failed")
    message = json.loads(response.body)["subsonic-response"]["error"]["message"]
    assert "API key" in message


def test_auth_failure_explains_rate_limiting():
    with patch.object(auth_module, "is_ip_rate_limited", return_value=True):
        response = router_module._auth_failure(
            {"u": "bob", "p": "wrong", "_client_ip": "203.0.113.9"}
        )
    assert error_code(response) == (40, "failed")
    message = json.loads(response.body)["subsonic-response"]["error"]["message"]
    assert "Too many failed attempts" in message


@pytest.mark.asyncio
async def test_ping_invalid_api_key_uses_code_44():
    response = await ping(make_request({"apiKey": "bad"}))
    assert error_code(response) == (44, "failed")


@pytest.mark.asyncio
async def test_ping_rate_limited_request_has_actionable_message():
    with patch.object(auth_module, "is_ip_rate_limited", return_value=True):
        response = await ping(make_request({"u": "bob", "p": "wrong"}))
    message = json.loads(response.body)["subsonic-response"]["error"]["message"]
    assert "Too many failed attempts" in message


@pytest.mark.parametrize(
    "ip, trusted_proxies, expected",
    [
        ("", set(), True),
        ("   ", set(), False),
        ("testclient", set(), True),
        ("testclient", {"127.0.0.1"}, True),
        # Loopback cannot prove a local caller: a proxy may be hiding behind it.
        ("127.0.0.1", set(), False),
        ("::1", set(), False),
        ("localhost", set(), False),
        ("127.0.0.1", {"127.0.0.1"}, False),
        ("::1", {"127.0.0.1"}, False),
        ("localhost", {"127.0.0.1"}, False),
        ("192.0.2.10", set(), False),
        ("192.0.2.10", {"192.0.2.10"}, False),
    ],
)
def test_subsonic_ip_exemption_respects_trusted_proxies(monkeypatch, ip, trusted_proxies, expected):
    monkeypatch.setattr(Config, "TRUSTED_PROXY_IPS", trusted_proxies)
    assert auth_module.is_exempt_ip(ip) is expected


@pytest.mark.parametrize("trusted_proxies", [set(), {"127.0.0.1"}])
def test_loopback_rate_limiting_fails_closed(monkeypatch, trusted_proxies):
    monkeypatch.setattr(Config, "TRUSTED_PROXY_IPS", trusted_proxies)
    ip = "127.0.0.1"
    auth_module.reset_ip_rate_limit(ip)
    try:
        for _ in range(auth_module._MAX_FAILURES):
            auth_module.record_auth_failure(ip)
        assert auth_module.is_ip_rate_limited(ip) is True
    finally:
        auth_module.reset_ip_rate_limit(ip)


def test_untrusted_proxy_fallback_identity_is_not_exempt(monkeypatch):
    monkeypatch.setattr(Config, "TRUSTED_PROXY_IPS", set())
    request = make_request(
        headers={"x-forwarded-for": "203.0.113.5"}, client_host="127.0.0.1"
    )
    identity = extract_client_ip(request)
    assert identity != "127.0.0.1"
    assert auth_module.is_exempt_ip(identity) is False


@pytest.mark.asyncio
async def test_authenticate_subsonic_api_key_identity_comes_from_token(monkeypatch):
    token_doc = {"username": "bob", "is_admin": False, "is_active": True, "expires_at": None}
    with patch(
        "Backend.subsonic.auth.verify_api_key", new_callable=AsyncMock, return_value=True
    ), patch.object(MusicDB, "get_api_token", new_callable=AsyncMock, return_value=token_doc), patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, return_value=None
    ):
        identity = await authenticate_subsonic({"apiKey": "key", "u": "admin"})

    assert identity["username"] == "bob"
    assert identity["is_admin"] is False
    assert identity["token_value"] == "key"

    # A docless owner may only inherit the environment admin role when it is
    # the effective Subsonic username.
    monkeypatch.setattr(MusicDB, "_settings_cache", {})
    monkeypatch.setattr(Config, "SUBSONIC_USER", "carol")
    admin_doc = dict(token_doc, username="carol", is_admin=True)
    with patch(
        "Backend.subsonic.auth.verify_api_key", new_callable=AsyncMock, return_value=True
    ), patch.object(MusicDB, "get_api_token", new_callable=AsyncMock, return_value=admin_doc), patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, return_value=None
    ):
        admin_identity = await authenticate_subsonic({"apiKey": "key2", "u": "bob"})
    assert admin_identity["username"] == "carol"
    assert admin_identity["is_admin"] is True


@pytest.mark.asyncio
async def test_password_admin_shortcut_loses_to_local_non_admin_role(monkeypatch):
    monkeypatch.setattr(MusicDB, "_settings_cache", {})
    monkeypatch.setattr(Config, "SUBSONIC_USER", "admin")
    monkeypatch.setattr(Config, "SUBSONIC_PASS", "hunter2")
    # A stale cache that still says "admin" must not win over the live role.
    auth_module.cache_user({"username": "admin", "adminRole": True})

    with patch(
        "Backend.subsonic.auth.verify_subsonic_auth_async",
        new_callable=AsyncMock,
        return_value=True,
    ), patch.object(
        MusicDB,
        "get_user",
        new_callable=AsyncMock,
        return_value={"username": "admin", "adminRole": False},
    ) as get_user:
        identity = await authenticate_subsonic({"u": "admin", "p": "hunter2"})

    assert identity["username"] == "admin"
    assert identity["is_admin"] is False
    get_user.assert_awaited_once_with("admin")


@pytest.mark.asyncio
async def test_admin_credentials_without_a_user_doc_keep_the_env_shortcut(monkeypatch):
    monkeypatch.setattr(MusicDB, "_settings_cache", {})
    monkeypatch.setattr(Config, "SUBSONIC_USER", "admin")
    monkeypatch.setattr(Config, "SUBSONIC_PASS", "hunter2")
    with patch(
        "Backend.subsonic.auth.verify_subsonic_auth_async",
        new_callable=AsyncMock,
        return_value=True,
    ), patch.object(MusicDB, "get_user", new_callable=AsyncMock, return_value=None):
        identity = await authenticate_subsonic({"u": "admin", "p": "hunter2"})
    assert identity["is_admin"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("auth_params", [{"apiKey": "tok"}, {"u": "carol", "p": "tok"}])
async def test_stale_admin_token_cannot_outlive_a_local_demotion(auth_params):
    token_doc = {"username": "carol", "is_admin": True, "is_active": True, "expires_at": None}
    # The cache is deliberately stale; the live document is authoritative.
    auth_module.cache_user({"username": "carol", "adminRole": True})
    with patch(
        "Backend.subsonic.auth.verify_api_key", new_callable=AsyncMock, return_value=True
    ), patch(
        "Backend.subsonic.auth.verify_subsonic_auth_async",
        new_callable=AsyncMock,
        return_value=True,
    ), patch.object(
        MusicDB, "get_api_token", new_callable=AsyncMock, return_value=token_doc
    ), patch.object(
        MusicDB,
        "get_user",
        new_callable=AsyncMock,
        return_value={"username": "carol", "adminRole": False},
    ) as get_user:
        identity = await authenticate_subsonic(auth_params)

    assert identity["username"] == "carol"
    assert identity["is_admin"] is False
    get_user.assert_awaited_once_with("carol")


@pytest.mark.asyncio
@pytest.mark.parametrize("auth_params", [{"apiKey": "tok"}, {"u": "carol", "p": "tok"}])
async def test_docless_admin_token_is_denied_for_non_effective_owner(monkeypatch, auth_params):
    """A stale admin claim cannot survive a missing user doc for other users."""
    monkeypatch.setattr(MusicDB, "_settings_cache", {})
    monkeypatch.setattr(Config, "SUBSONIC_USER", "Admin")
    token_doc = {"username": "carol", "is_admin": True, "is_active": True, "expires_at": None}
    with patch(
        "Backend.subsonic.auth.verify_api_key", new_callable=AsyncMock, return_value=True
    ), patch(
        "Backend.subsonic.auth.verify_subsonic_auth_async",
        new_callable=AsyncMock,
        return_value=True,
    ), patch.object(
        MusicDB, "get_api_token", new_callable=AsyncMock, return_value=token_doc
    ), patch.object(MusicDB, "get_user", new_callable=AsyncMock, return_value=None):
        identity = await authenticate_subsonic(auth_params)
    assert identity is not None
    assert identity["username"] == "carol"
    assert identity["is_admin"] is False


@pytest.mark.asyncio
async def test_docless_admin_token_follows_effective_username_case_insensitively(monkeypatch):
    monkeypatch.setattr(
        MusicDB, "_settings_cache", {"subsonic_user": " ADMIN ", "subsonic_pass": "pw"}
    )
    monkeypatch.setattr(Config, "SUBSONIC_USER", "ignored")
    token_doc = {"username": "admin", "is_admin": True, "is_active": True, "expires_at": None}
    with patch(
        "Backend.subsonic.auth.verify_api_key", new_callable=AsyncMock, return_value=True
    ), patch.object(
        MusicDB, "get_api_token", new_callable=AsyncMock, return_value=token_doc
    ), patch.object(MusicDB, "get_user", new_callable=AsyncMock, return_value=None):
        identity = await authenticate_subsonic({"apiKey": "tok"})
    assert identity is not None
    assert identity["is_admin"] is True


@pytest.mark.asyncio
async def test_admin_role_lookup_failure_fails_closed_for_tokens():
    token_doc = {"username": "carol", "is_admin": True, "is_active": True, "expires_at": None}
    with patch(
        "Backend.subsonic.auth.verify_api_key", new_callable=AsyncMock, return_value=True
    ), patch.object(
        MusicDB, "get_api_token", new_callable=AsyncMock, return_value=token_doc
    ), patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, side_effect=RuntimeError("db down")
    ):
        identity = await authenticate_subsonic({"apiKey": "tok"})

    assert identity is not None
    assert identity["is_admin"] is False


@pytest.mark.asyncio
async def test_authenticate_subsonic_password_identity(monkeypatch):
    monkeypatch.setattr(Config, "SUBSONIC_USER", "admin")
    monkeypatch.setattr(Config, "SUBSONIC_PASS", "hunter2")
    with patch(
        "Backend.subsonic.auth.verify_subsonic_auth_async",
        new_callable=AsyncMock,
        return_value=True,
    ), patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, return_value=None
    ) as get_user:
        admin = await authenticate_subsonic({"u": "admin", "p": "hunter2"})
        get_user.assert_awaited_with("admin")
        with patch.object(
            MusicDB,
            "get_user",
            new_callable=AsyncMock,
            return_value={"username": "bob", "adminRole": False},
        ):
            bob = await authenticate_subsonic({"u": "bob", "p": "bobpw"})
        with patch.object(
            MusicDB,
            "get_user",
            new_callable=AsyncMock,
            return_value={"username": "alice", "adminRole": True},
        ):
            alice = await authenticate_subsonic({"u": "alice", "p": "alicepw"})

    assert admin["username"] == "admin" and admin["is_admin"] is True
    assert bob["username"] == "bob" and bob["is_admin"] is False
    assert alice["username"] == "alice" and alice["is_admin"] is True


@pytest.mark.asyncio
async def test_token_as_password_uses_owner_not_spoofed_u():
    token_doc = {"username": "bob", "is_admin": False, "is_active": True, "expires_at": None}
    with patch(
        "Backend.subsonic.auth.verify_subsonic_auth_async",
        new_callable=AsyncMock,
        return_value=True,
    ), patch.object(MusicDB, "get_api_token", new_callable=AsyncMock, return_value=token_doc), patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, return_value=None
    ):
        identity = await authenticate_subsonic({"u": "bob", "p": "token-secret"})
        spoofed = await authenticate_subsonic({"u": "admin", "p": "token-secret"})

    assert identity["username"] == "bob"
    assert identity["token_value"] == "token-secret"
    assert spoofed is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "endpoint, params",
    [
        (get_users, {}),
        (create_user, {"username": "new", "password": STRONG_PASSWORD}),
        (delete_user, {"username": "bob"}),
        (update_user, {"username": "bob", "adminRole": "true"}),
    ],
)
async def test_user_admin_endpoints_require_admin(endpoint, params):
    with patch(
        "Backend.subsonic.router.authenticate_subsonic",
        new_callable=AsyncMock,
        return_value={"username": "bob", "is_admin": False},
    ):
        response = await endpoint(make_request(params))
    assert error_code(response) == (50, "failed")

    with patch(
        "Backend.subsonic.router.authenticate_subsonic",
        new_callable=AsyncMock,
        return_value=None,
    ):
        response = await endpoint(make_request(params))
    assert error_code(response) == (40, "failed")


@pytest.mark.asyncio
async def test_create_user_existing_username_returns_subsonic_error():
    identity = {"username": "admin", "is_admin": True, "auth_method": "password"}
    with patch(
        "Backend.subsonic.router.authenticate_subsonic",
        new_callable=AsyncMock,
        return_value=identity,
    ), patch.object(
        MusicDB,
        "create_user",
        new_callable=AsyncMock,
        side_effect=ValueError("User 'bob' already exists"),
    ):
        response = await create_user(make_request({"username": "bob", "password": STRONG_PASSWORD}))
    assert error_code(response)[0] == 70


def test_rest_password_validator_uses_shared_policy(monkeypatch):
    seen = []

    def fake_validator(value):
        seen.append(str(value))
        return str(value) == "allowed-by-shared-policy", "unacceptable"

    monkeypatch.setattr(
        router_module, "validate_subsonic_password_strength", fake_validator
    )

    assert router_module._strong_rest_password("allowed-by-shared-policy") is True
    assert router_module._strong_rest_password("Password123") is False
    assert seen == ["allowed-by-shared-policy", "Password123"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("role", "expected"),
    [("false", False), ("maybe", False), ("yes", True), ("1", True)],
)
async def test_create_user_normalizes_admin_role(role, expected):
    identity = {"username": "admin", "is_admin": True, "auth_method": "password"}
    with patch(
        "Backend.subsonic.router.authenticate_subsonic",
        new_callable=AsyncMock,
        return_value=identity,
    ), patch.object(MusicDB, "create_user", new_callable=AsyncMock) as create, patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, return_value=None
    ):
        response = await create_user(
            make_request(
                {"username": "new", "password": STRONG_PASSWORD, "adminRole": role}
            )
        )

    assert error_code(response)[1] == "ok"
    user_data = create.await_args.args[0]
    assert user_data["adminRole"] is expected


@pytest.mark.asyncio
async def test_update_user_does_not_forward_internal_fields(deactivate_tokens_spy):
    identity = {"username": "admin", "is_admin": True, "auth_method": "password"}
    with patch(
        "Backend.subsonic.router.authenticate_subsonic",
        new_callable=AsyncMock,
        return_value=identity,
    ), patch.object(MusicDB, "update_user", new_callable=AsyncMock) as update, patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, return_value=None
    ), patch.object(
        MusicDB, "delete_user_sessions", new_callable=AsyncMock, create=True
    ) as revoke:
        response = await update_user(
            make_request({"username": "bob", "email": "b@example.com", "password_hash": "evil"})
        )
    assert error_code(response)[1] == "ok"
    update.assert_awaited_once_with("bob", {"email": "b@example.com"})
    revoke.assert_not_awaited()
    deactivate_tokens_spy.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("username, role", [("bob", "false"), ("BOB", "0")])
async def test_update_user_demotion_revokes_admin_tokens(username, role):
    identity = {"username": "admin", "is_admin": True, "auth_method": "password"}
    with patch(
        "Backend.subsonic.router.authenticate_subsonic",
        new_callable=AsyncMock,
        return_value=identity,
    ), patch.object(
        MusicDB, "update_user", new_callable=AsyncMock, return_value=True
    ) as update, patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, return_value=None
    ), patch.object(
        MusicDB, "ensure_local_user_document", new_callable=AsyncMock, return_value=True
    ) as ensure, patch.object(
        MusicDB, "revoke_admin_tokens", new_callable=AsyncMock, create=True
    ) as revoke_tokens:
        response = await update_user(make_request({"username": username, "adminRole": role}))
    assert error_code(response)[1] == "ok"
    ensure.assert_awaited_once_with(username, {"adminRole": False, "settingsRole": False})
    update.assert_awaited_once_with(username, {"adminRole": False})
    # Case-insensitive ownership matching belongs to the MusicDB API.
    revoke_tokens.assert_awaited_once_with(username)


@pytest.mark.asyncio
async def test_update_user_admin_grant_keeps_admin_tokens():
    identity = {"username": "admin", "is_admin": True, "auth_method": "password"}
    with patch(
        "Backend.subsonic.router.authenticate_subsonic",
        new_callable=AsyncMock,
        return_value=identity,
    ), patch.object(
        MusicDB, "update_user", new_callable=AsyncMock, return_value=True
    ), patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, return_value=None
    ), patch.object(
        MusicDB, "revoke_admin_tokens", new_callable=AsyncMock, create=True
    ) as revoke_tokens:
        response = await update_user(make_request({"username": "bob", "adminRole": "true"}))
    assert error_code(response)[1] == "ok"
    revoke_tokens.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_user_env_only_demotion_creates_non_admin_doc():
    """No Mongo doc must not leave an env-admin token holding admin rights."""
    identity = {"username": "admin", "is_admin": True, "auth_method": "password"}
    with patch(
        "Backend.subsonic.router.authenticate_subsonic",
        new_callable=AsyncMock,
        return_value=identity,
    ), patch.object(
        MusicDB, "update_user", new_callable=AsyncMock, return_value=True
    ) as update, patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, return_value=None
    ), patch.object(
        MusicDB, "ensure_local_user_document", new_callable=AsyncMock, return_value=True
    ) as ensure, patch.object(
        MusicDB, "revoke_admin_tokens", new_callable=AsyncMock, create=True
    ) as revoke_tokens:
        response = await update_user(make_request({"username": "Bob", "adminRole": "false"}))

    assert error_code(response)[1] == "ok"
    ensure.assert_awaited_once_with("Bob", {"adminRole": False, "settingsRole": False})
    update.assert_awaited_once_with("Bob", {"adminRole": False})
    revoke_tokens.assert_awaited_once_with("Bob")


@pytest.mark.asyncio
async def test_update_user_env_only_grant_does_not_invent_account():
    """A requested admin grant must not create a user or a new admin."""
    identity = {"username": "admin", "is_admin": True, "auth_method": "password"}
    with patch(
        "Backend.subsonic.router.authenticate_subsonic",
        new_callable=AsyncMock,
        return_value=identity,
    ), patch.object(
        MusicDB, "update_user", new_callable=AsyncMock, return_value=False
    ), patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, return_value=None
    ), patch.object(
        MusicDB, "ensure_local_user_document", new_callable=AsyncMock, return_value=True
    ) as ensure, patch.object(
        MusicDB, "revoke_admin_tokens", new_callable=AsyncMock, create=True
    ) as revoke_tokens:
        response = await update_user(make_request({"username": "bob", "adminRole": "true"}))

    assert error_code(response) == (70, "failed")
    ensure.assert_not_awaited()
    revoke_tokens.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_user_role_change_without_database_fails_closed():
    identity = {"username": "admin", "is_admin": True, "auth_method": "password"}
    with patch(
        "Backend.subsonic.router.authenticate_subsonic",
        new_callable=AsyncMock,
        return_value=identity,
    ), patch.object(
        MusicDB, "update_user", new_callable=AsyncMock, return_value=False
    ), patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, return_value=None
    ), patch.object(
        MusicDB, "ensure_local_user_document", new_callable=AsyncMock, return_value=False
    ), patch.object(
        MusicDB, "revoke_admin_tokens", new_callable=AsyncMock, create=True
    ) as revoke_tokens:
        response = await update_user(make_request({"username": "bob", "adminRole": "false"}))
    assert error_code(response) == (70, "failed")
    revoke_tokens.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_hash_write_after_revocation_reports_error(deactivate_tokens_spy):
    """The hash write goes last; a failure there must be reported explicitly."""
    identity = {"username": "admin", "is_admin": True, "auth_method": "password"}
    order = []

    async def revoke_sessions(username):
        order.append("sessions")

    async def revoke_tokens(username):
        order.append("deactivate")

    async def write_user(username, updates):
        order.append("hash")
        return False

    deactivate_tokens_spy.side_effect = revoke_tokens
    with patch(
        "Backend.subsonic.router.authenticate_subsonic",
        new_callable=AsyncMock,
        return_value=identity,
    ), patch.object(
        MusicDB, "update_user", new_callable=AsyncMock, side_effect=write_user
    ) as update, patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, return_value=None
    ), patch.object(
        MusicDB, "delete_user_sessions", new_callable=AsyncMock, side_effect=revoke_sessions, create=True
    ) as revoke_sessions_mock, patch.object(
        MusicDB, "revoke_admin_tokens", new_callable=AsyncMock, create=True
    ) as revoke_tokens_mock:
        response = await update_user(make_request({"username": "bob", "password": STRONG_PASSWORD}))
    assert error_code(response) == (0, "failed")
    message = json.loads(response.body)["subsonic-response"]["error"]["message"]
    assert "after API tokens were revoked" in message
    assert "not changed" in message
    assert order == ["deactivate", "sessions", "hash"]
    update.assert_awaited_once_with("bob", {"password": STRONG_PASSWORD})
    revoke_sessions_mock.assert_awaited_once_with("bob")
    revoke_tokens_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_password_changes_revoke_existing_sessions(deactivate_tokens_spy):
    identity = {"username": "admin", "is_admin": True, "auth_method": "password"}
    with patch(
        "Backend.subsonic.router.authenticate_subsonic",
        new_callable=AsyncMock,
        return_value=identity,
    ), patch.object(
        MusicDB, "update_user", new_callable=AsyncMock, return_value=True
    ) as update, patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, return_value={"username": "bob"}
    ), patch.object(
        MusicDB, "delete_user_sessions", new_callable=AsyncMock, create=True
    ) as revoke:
        response = await update_user(make_request({"username": "bob", "password": STRONG_PASSWORD}))
        assert error_code(response)[1] == "ok"
        update.assert_awaited_once_with("bob", {"password": STRONG_PASSWORD})
        revoke.assert_awaited_once_with("bob")
        deactivate_tokens_spy.assert_awaited_once_with("bob")

        revoke.reset_mock()
        deactivate_tokens_spy.reset_mock()
        response = await change_password(make_request({"username": "bob", "password": STRONG_PASSWORD}))
        assert error_code(response)[1] == "ok"
        revoke.assert_awaited_once_with("bob")
        deactivate_tokens_spy.assert_awaited_once_with("bob")


@pytest.mark.asyncio
async def test_failed_password_change_does_not_revoke_sessions(deactivate_tokens_spy):
    identity = {"username": "bob", "is_admin": False, "auth_method": "password"}
    with patch(
        "Backend.subsonic.router.authenticate_subsonic",
        new_callable=AsyncMock,
        return_value=identity,
    ), patch.object(
        MusicDB, "update_user", new_callable=AsyncMock, return_value=False
    ), patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, return_value=None
    ), patch.object(
        MusicDB, "delete_user_sessions", new_callable=AsyncMock, create=True
    ) as revoke:
        assert error_code(
            await change_password(make_request({"username": "bob", "password": STRONG_PASSWORD}))
        ) == (70, "failed")
    revoke.assert_not_awaited()
    deactivate_tokens_spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_env_only_admin_can_rotate_password_via_change_password(
    monkeypatch, deactivate_tokens_spy
):
    monkeypatch.setattr(MusicDB, "_settings_cache", {})
    monkeypatch.setattr(Config, "SUBSONIC_USER", "Admin")
    monkeypatch.setattr(Config, "SUBSONIC_PASS", "old-password")
    identity = {"username": "admin", "is_admin": True, "auth_method": "password"}
    with patch(
        "Backend.subsonic.router.authenticate_subsonic",
        new_callable=AsyncMock,
        return_value=identity,
    ), patch.object(
        MusicDB,
        "update_user",
        new_callable=AsyncMock,
        return_value=True,
    ) as update, patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, return_value=None
    ), patch.object(
        MusicDB, "ensure_local_user_document", new_callable=AsyncMock, return_value=True
    ) as ensure, patch.object(
        MusicDB, "delete_user_sessions", new_callable=AsyncMock, create=True
    ) as revoke_sessions:
        response = await change_password(
            make_request({"username": "admin", "password": STRONG_PASSWORD})
        )
    assert error_code(response)[1] == "ok"
    ensure.assert_awaited_once_with("admin", {"adminRole": True, "settingsRole": True})
    update.assert_awaited_once_with("admin", {"password": STRONG_PASSWORD})
    revoke_sessions.assert_awaited_once_with("admin")
    deactivate_tokens_spy.assert_awaited_once_with("admin")


@pytest.mark.asyncio
async def test_non_admin_cannot_bootstrap_a_local_password_doc(
    monkeypatch, deactivate_tokens_spy
):
    monkeypatch.setattr(MusicDB, "_settings_cache", {})
    monkeypatch.setattr(Config, "SUBSONIC_USER", "admin")
    identity = {"username": "admin", "is_admin": False, "auth_method": "password"}
    with patch(
        "Backend.subsonic.router.authenticate_subsonic",
        new_callable=AsyncMock,
        return_value=identity,
    ), patch.object(
        MusicDB, "update_user", new_callable=AsyncMock, return_value=False
    ), patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, return_value=None
    ), patch.object(
        MusicDB, "ensure_local_user_document", new_callable=AsyncMock, return_value=True
    ) as ensure, patch.object(
        MusicDB, "delete_user_sessions", new_callable=AsyncMock, create=True
    ) as revoke_sessions:
        response = await change_password(
            make_request({"username": "admin", "password": STRONG_PASSWORD})
        )
    assert error_code(response) == (70, "failed")
    ensure.assert_not_awaited()
    revoke_sessions.assert_not_awaited()
    deactivate_tokens_spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_token_deactivation_retries_once_then_succeeds(deactivate_tokens_spy):
    deactivate_tokens_spy.side_effect = [RuntimeError("db down"), 2]
    assert await _deactivate_tokens_for_username("bob") is True
    assert deactivate_tokens_spy.await_count == 2


@pytest.mark.asyncio
async def test_token_deactivation_failure_is_logged_at_error(deactivate_tokens_spy):
    deactivate_tokens_spy.side_effect = RuntimeError("db down")
    with patch.object(router_module.LOGGER, "error") as error_log:
        assert await _deactivate_tokens_for_username("bob") is False
    assert deactivate_tokens_spy.await_count == 2
    assert error_log.call_count == 1
    assert "bob" in str(error_log.call_args)


@pytest.mark.asyncio
async def test_password_changes_abort_when_token_revocation_fails(deactivate_tokens_spy):
    """A failed revocation must abort before any hash/session write."""
    identity = {"username": "admin", "is_admin": True, "auth_method": "password"}
    with patch(
        "Backend.subsonic.router.authenticate_subsonic",
        new_callable=AsyncMock,
        return_value=identity,
    ), patch.object(
        MusicDB, "update_user", new_callable=AsyncMock, return_value=True
    ) as update, patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, return_value={"username": "bob"}
    ), patch.object(
        MusicDB, "delete_user_sessions", new_callable=AsyncMock, create=True
    ) as revoke_sessions:
        deactivate_tokens_spy.side_effect = RuntimeError("db down")
        response = await change_password(make_request({"username": "bob", "password": STRONG_PASSWORD}))
        assert error_code(response) == (0, "failed")
        message = json.loads(response.body)["subsonic-response"]["error"]["message"]
        assert "revocation failed" in message
        assert "no password was changed" in message
        assert deactivate_tokens_spy.await_count == 2
        update.assert_not_awaited()
        revoke_sessions.assert_not_awaited()

        update.reset_mock()
        deactivate_tokens_spy.reset_mock()
        deactivate_tokens_spy.side_effect = RuntimeError("db down")
        response = await update_user(make_request({"username": "bob", "password": STRONG_PASSWORD}))
        assert error_code(response) == (0, "failed")
        assert deactivate_tokens_spy.await_count == 2
        update.assert_not_awaited()
        revoke_sessions.assert_not_awaited()


@pytest.mark.asyncio
async def test_change_password_self_or_admin_only(deactivate_tokens_spy):
    bob = {"username": "bob", "is_admin": False, "auth_method": "password"}
    admin = {"username": "admin", "is_admin": True, "auth_method": "password"}
    with patch(
        "Backend.subsonic.router.authenticate_subsonic",
        new_callable=AsyncMock,
        return_value=bob,
    ), patch.object(MusicDB, "update_user", new_callable=AsyncMock) as update, patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, return_value={"username": "bob"}
    ), patch.object(
        MusicDB, "delete_user_sessions", new_callable=AsyncMock, create=True
    ) as revoke:
        assert error_code(await change_password(make_request({"username": "bob", "password": STRONG_PASSWORD})))[1] == "ok"
        update.assert_awaited_once_with("bob", {"password": STRONG_PASSWORD})
        revoke.assert_awaited_once_with("bob")
        deactivate_tokens_spy.assert_awaited_once_with("bob")
        denied = await change_password(make_request({"username": "admin", "password": STRONG_PASSWORD}))
        assert error_code(denied) == (50, "failed")
        revoke.assert_awaited_once_with("bob")
        deactivate_tokens_spy.assert_awaited_once_with("bob")

    deactivate_tokens_spy.reset_mock()
    with patch(
        "Backend.subsonic.router.authenticate_subsonic",
        new_callable=AsyncMock,
        return_value=admin,
    ), patch.object(MusicDB, "update_user", new_callable=AsyncMock) as update, patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, return_value={"username": "bob"}
    ), patch.object(
        MusicDB, "delete_user_sessions", new_callable=AsyncMock, create=True
    ) as revoke:
        response = await change_password(make_request({"username": "bob", "password": STRONG_PASSWORD}))
    assert error_code(response)[1] == "ok"
    update.assert_awaited_once_with("bob", {"password": STRONG_PASSWORD})
    revoke.assert_awaited_once_with("bob")
    deactivate_tokens_spy.assert_awaited_once_with("bob")


@pytest.mark.asyncio
async def test_change_password_ignores_spoofed_u_for_api_key(deactivate_tokens_spy):
    identity = {"username": "bob", "is_admin": False, "auth_method": "apiKey"}
    with patch(
        "Backend.subsonic.router.authenticate_subsonic",
        new_callable=AsyncMock,
        return_value=identity,
    ), patch.object(MusicDB, "update_user", new_callable=AsyncMock) as update, patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, return_value={"username": "bob"}
    ), patch.object(
        MusicDB, "delete_user_sessions", new_callable=AsyncMock, create=True
    ) as revoke:
        response = await change_password(make_request({"u": "admin", "password": STRONG_PASSWORD}))
    assert error_code(response)[1] == "ok"
    update.assert_awaited_once_with("bob", {"password": STRONG_PASSWORD})
    revoke.assert_awaited_once_with("bob")
    deactivate_tokens_spy.assert_awaited_once_with("bob")


@pytest.mark.asyncio
async def test_effective_credential_validation_uses_stored_settings(monkeypatch):
    monkeypatch.setattr(Config, "ALLOW_INSECURE_DEFAULTS", False)
    monkeypatch.setattr(Config, "SUBSONIC_USER", "env-owner")
    monkeypatch.setattr(Config, "SUBSONIC_PASS", "env-strong-password")
    monkeypatch.setattr(
        MusicDB,
        "_settings_cache",
        {"subsonic_user": "admin", "subsonic_pass": "changeme"},
    )

    with pytest.raises(RuntimeError) as excinfo:
        await auth_module.validate_effective_subsonic_credentials()
    message = str(excinfo.value)
    # ``admin`` is a documented username; only the weak stored password fails.
    assert "SUBSONIC_USER" not in message
    assert "SUBSONIC_PASS" in message


@pytest.mark.asyncio
async def test_effective_credential_validation_allows_admin_username(monkeypatch):
    monkeypatch.setattr(Config, "ALLOW_INSECURE_DEFAULTS", False)
    monkeypatch.setattr(Config, "SUBSONIC_USER", "admin")
    monkeypatch.setattr(Config, "SUBSONIC_PASS", "env-strong-password")
    monkeypatch.setattr(
        MusicDB,
        "_settings_cache",
        {"subsonic_user": " ADMIN ", "subsonic_pass": "stored-strong-password"},
    )
    await auth_module.validate_effective_subsonic_credentials()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "placeholder",
    [
        "admin",
        "change-me",
        "changeme",
        " ADMIN ",
        "Change-Me",
        "CHANGE_ME",
        "REPLACE_WITH_A_LONG_RANDOM_PASSWORD",
        "password!",
        "Password123",
    ],
)
async def test_effective_credential_validation_rejects_placeholder_passwords(monkeypatch, placeholder):
    monkeypatch.setattr(Config, "ALLOW_INSECURE_DEFAULTS", False)
    monkeypatch.setattr(
        MusicDB,
        "_settings_cache",
        {"subsonic_user": "owner", "subsonic_pass": placeholder},
    )
    with pytest.raises(RuntimeError, match="SUBSONIC_PASS"):
        await auth_module.validate_effective_subsonic_credentials()


@pytest.mark.asyncio
@pytest.mark.parametrize("blank", ["", "   "])
async def test_effective_credential_validation_rejects_blank_credentials(monkeypatch, blank):
    monkeypatch.setattr(Config, "ALLOW_INSECURE_DEFAULTS", False)
    monkeypatch.setattr(Config, "SUBSONIC_USER", blank)
    monkeypatch.setattr(Config, "SUBSONIC_PASS", blank)
    monkeypatch.setattr(
        MusicDB, "_settings_cache", {"subsonic_user": blank, "subsonic_pass": blank}
    )
    with pytest.raises(RuntimeError) as excinfo:
        await auth_module.validate_effective_subsonic_credentials()
    assert "SUBSONIC_USER" in str(excinfo.value)
    assert "SUBSONIC_PASS" in str(excinfo.value)


@pytest.mark.asyncio
async def test_effective_credential_validation_accepts_strong_effective_values(monkeypatch):
    monkeypatch.setattr(Config, "ALLOW_INSECURE_DEFAULTS", False)
    monkeypatch.setattr(Config, "SUBSONIC_USER", "env-owner")
    # A weak environment password is fine when a strong stored one is in effect.
    monkeypatch.setattr(Config, "SUBSONIC_PASS", "admin")
    monkeypatch.setattr(
        MusicDB,
        "_settings_cache",
        {"subsonic_user": "stored-owner", "subsonic_pass": "s3cret-phrase"},
    )
    await auth_module.validate_effective_subsonic_credentials()


@pytest.mark.asyncio
async def test_effective_credential_validation_honours_explicit_opt_in(monkeypatch):
    monkeypatch.setattr(Config, "ALLOW_INSECURE_DEFAULTS", True)
    monkeypatch.setattr(
        MusicDB, "_settings_cache", {"subsonic_user": "admin", "subsonic_pass": "admin"}
    )
    with patch.object(MusicDB, "get_settings", new_callable=AsyncMock) as get_settings:
        await auth_module.validate_effective_subsonic_credentials()
    get_settings.assert_not_awaited()


@pytest.mark.asyncio
async def test_effective_credential_validation_loads_settings_when_cache_is_empty(monkeypatch):
    monkeypatch.setattr(Config, "ALLOW_INSECURE_DEFAULTS", False)
    monkeypatch.setattr(Config, "SUBSONIC_USER", "owner")
    monkeypatch.setattr(Config, "SUBSONIC_PASS", "strong-env-password")
    monkeypatch.setattr(MusicDB, "_settings_cache", None)

    async def load_settings():
        MusicDB._settings_cache = {"subsonic_user": "owner", "subsonic_pass": "changeme"}
        return MusicDB._settings_cache

    with patch.object(
        MusicDB, "get_settings", new_callable=AsyncMock, side_effect=load_settings
    ) as get_settings:
        with pytest.raises(RuntimeError, match="SUBSONIC_PASS"):
            await auth_module.validate_effective_subsonic_credentials()
    get_settings.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_user_scoped_endpoints_use_authenticated_username():
    identity = {"username": "bob", "is_admin": False, "auth_method": "apiKey", "token_value": None}
    req = make_request({"u": "admin"})
    with patch(
        "Backend.subsonic.router.authenticate_subsonic",
        new_callable=AsyncMock,
        return_value=identity,
    ):
        with patch.object(
            MusicDB,
            "get_starred",
            new_callable=AsyncMock,
            return_value={"songs": [], "albums": [], "artists": []},
        ) as get_starred_mock:
            assert error_code(await get_starred(req))[1] == "ok"
            get_starred_mock.assert_awaited_once_with("bob")

        with patch.object(
            MusicDB, "get_playlists", new_callable=AsyncMock, return_value=[]
        ) as get_playlists_mock:
            await get_playlists(req)
            assert get_playlists_mock.call_args.kwargs["owner"] == "bob"

        with patch.object(
            MusicDB, "star_items", new_callable=AsyncMock
        ) as star_mock:
            await star(req)
            assert star_mock.call_args.kwargs["username"] == "bob"

        with patch.object(
            MusicDB, "unstar_items", new_callable=AsyncMock
        ) as unstar_mock:
            await unstar(req)
            assert unstar_mock.call_args.kwargs["username"] == "bob"

        with patch.object(
            MusicDB, "create_playlist", new_callable=AsyncMock, return_value="pl1"
        ) as create_pl_mock, patch.object(
            MusicDB, "get_playlist", new_callable=AsyncMock, return_value=None
        ), patch.object(MusicDB, "get_tracks_by_ids", new_callable=AsyncMock, return_value=[]):
            await create_playlist(make_request({"u": "admin", "name": "mine"}))
            assert create_pl_mock.call_args.kwargs["owner"] == "bob"


def _stream_mocks(identity, reserve_result=(True, ""), track=None):
    track = track or {
        "id": "t1",
        "size": 100,
        "channel_id": -100,
        "message_id": 1,
        "mime_type": "audio/mpeg",
        "file_name": "song.mp3",
    }
    return (
        patch(
            "Backend.subsonic.router.authenticate_subsonic",
            new_callable=AsyncMock,
            return_value=identity,
        ),
        patch.object(MusicDB, "get_track", new_callable=AsyncMock, return_value=track),
        patch("Backend.subsonic.router.bot.streamer", MagicMock()),
        patch(
            "Backend.subsonic.router.StreamMonitor.create_stream_session",
            return_value="stream-1",
        ),
        patch.object(
            MusicDB,
            "check_and_reserve_token_quota",
            new_callable=AsyncMock,
            return_value=reserve_result,
            create=True,
        ),
        patch.object(MusicDB, "record_token_usage", new_callable=AsyncMock),
    )


async def _consume(response):
    return b"".join([chunk async for chunk in response.body_iterator])


@pytest.mark.asyncio
async def test_stream_reserves_quota_then_records_actual_usage_once():
    identity = {"username": "bob", "is_admin": False, "auth_method": "apiKey", "token_value": "tok"}
    mocks = _stream_mocks(identity)
    with mocks[0], mocks[1], mocks[2] as streamer, mocks[3] as session, mocks[4] as reserve, mocks[5] as record:
        streamer.stream_range.return_value = iter([b"audio"])
        response = await stream_song(make_request({"id": "t1", "u": "admin"}), None)
        assert await _consume(response) == b"audio"
    assert response.status_code == 200
    assert session.call_args.kwargs["username"] == "bob"
    reserve.assert_awaited_once_with("tok", 100)
    record.assert_awaited_once_with(
        "tok", 5, reserved_bytes=100, reserved_at=ANY, settlement_id=ANY
    )


@pytest.mark.asyncio
async def test_stream_quota_settlement_retries_once_and_logs_failure():
    identity = {"username": "bob", "is_admin": False, "auth_method": "apiKey", "token_value": "tok"}
    mocks = _stream_mocks(identity)
    with mocks[0], mocks[1], mocks[2] as streamer, mocks[3], mocks[4], mocks[5] as record:
        streamer.stream_range.return_value = iter([b"audio"])
        record.side_effect = [RuntimeError("db down"), None]
        response = await stream_song(make_request({"id": "t1"}), None)
        assert await _consume(response) == b"audio"
    assert record.await_count == 2

    mocks = _stream_mocks(identity)
    with mocks[0], mocks[1], mocks[2] as streamer, mocks[3], mocks[4], mocks[5] as record:
        streamer.stream_range.return_value = iter([b"audio"])
        record.side_effect = RuntimeError("db down")
        with patch.object(router_module.LOGGER, "error") as error_log:
            response = await stream_song(make_request({"id": "t1"}), None)
            assert await _consume(response) == b"audio"
    assert record.await_count == 2
    assert error_log.call_count == 1
    logged = str(error_log.call_args)
    assert "bob" in logged and "streamed=5" in logged
    # Token values are credentials; not even a prefix may reach ERROR logs.
    assert "tok" not in logged


@pytest.mark.asyncio
async def test_stream_records_reservation_timestamp_after_quota_reserve():
    """A stale window may be reset during reserve; bill the new window only."""
    identity = {"username": "bob", "is_admin": False, "auth_method": "apiKey", "token_value": "tok"}
    mocks = _stream_mocks(identity)
    timestamps = iter([100.0, 1234.5])

    def fake_time():
        return next(timestamps, 1234.5)

    async def reserve_probe(token, reserve_bytes):
        assert fake_time() == 100.0
        return True, ""

    with patch("Backend.subsonic.router.time.time", side_effect=fake_time), mocks[0], mocks[
        1
    ], mocks[2] as streamer, mocks[3], mocks[4] as reserve, mocks[5] as record:
        reserve.side_effect = reserve_probe
        streamer.stream_range.return_value = iter([b"audio"])
        response = await stream_song(make_request({"id": "t1"}), None)
        assert await _consume(response) == b"audio"
    assert record.await_args.kwargs["reserved_at"] == 1234.5


@pytest.mark.asyncio
async def test_stream_blocks_quota_exceeded_without_recording_or_streaming():
    identity = {"username": "bob", "is_admin": False, "auth_method": "apiKey", "token_value": "tok"}
    mocks = _stream_mocks(identity, (False, "daily_limit_exceeded"))
    with mocks[0], mocks[1], mocks[2] as streamer, mocks[3], mocks[4], mocks[5] as record:
        with pytest.raises(HTTPException) as exc:
            await stream_song(make_request({"id": "t1"}), None)
    assert exc.value.status_code == 429
    streamer.stream_range.assert_not_called()
    record.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["invalid_token", "expired"])
async def test_stream_rejects_invalid_or_expired_token(reason):
    identity = {"username": "bob", "is_admin": False, "auth_method": "apiKey", "token_value": "tok"}
    mocks = _stream_mocks(identity, (False, reason))
    with mocks[0], mocks[1], mocks[2], mocks[3], mocks[4], mocks[5] as record:
        with pytest.raises(HTTPException) as exc:
            await stream_song(make_request({"id": "t1"}), None)
    assert exc.value.status_code == 403
    record.assert_not_awaited()


@pytest.mark.asyncio
async def test_stream_reserves_range_length_and_uses_fallback_for_unknown_size():
    identity = {"username": "bob", "is_admin": False, "auth_method": "apiKey", "token_value": "tok"}
    mocks = _stream_mocks(identity)
    with mocks[0], mocks[1], mocks[2] as streamer, mocks[3], mocks[4] as reserve, mocks[5]:
        streamer.stream_range.return_value = iter([b"audio"])
        response = await stream_song(make_request({"id": "t1"}), "bytes=10-19")
        assert await _consume(response) == b"audio"
    reserve.assert_awaited_once_with("tok", 10)

    unknown_track = {
        "id": "t1",
        "size": 0,
        "channel_id": -100,
        "message_id": 1,
        "mime_type": "audio/mpeg",
        "file_name": "song.mp3",
    }
    mocks = _stream_mocks(identity, track=unknown_track)
    with mocks[0], mocks[1], mocks[2] as streamer, mocks[3], mocks[4] as reserve, mocks[5]:
        streamer.stream_range.return_value = iter([b"audio"])
        response = await stream_song(make_request({"id": "t1"}), None)
        assert await _consume(response) == b"audio"
    reserve.assert_awaited_once_with("tok", FALLBACK_RESERVE_BYTES)


@pytest.mark.asyncio
async def test_stream_reservation_happens_before_stream_starts():
    identity = {"username": "bob", "is_admin": False, "auth_method": "apiKey", "token_value": "tok"}
    order = []

    async def reserve_probe(token, reserve_bytes):
        order.append("reserve")
        return True, ""

    def stream_probe(**kwargs):
        order.append("stream")
        return iter([b"audio"])

    mocks = _stream_mocks(identity)
    with mocks[0], mocks[1], mocks[2] as streamer, mocks[3], mocks[4] as reserve_mock, mocks[5] as record:
        reserve_mock.side_effect = reserve_probe
        streamer.stream_range.side_effect = stream_probe
        response = await stream_song(make_request({"id": "t1"}), None)
        assert await _consume(response) == b"audio"
    assert order == ["reserve", "stream"]
    record.assert_awaited_once_with(
        "tok", 5, reserved_bytes=100, reserved_at=ANY, settlement_id=ANY
    )


@pytest.mark.asyncio
async def test_password_stream_has_no_token_quota_or_usage():
    identity = {"username": "bob", "is_admin": False, "auth_method": "password", "token_value": None}
    mocks = _stream_mocks(identity)
    with mocks[0], mocks[1], mocks[2] as streamer, mocks[3] as session, mocks[4] as reserve, mocks[5] as record:
        streamer.stream_range.return_value = iter([b"audio"])
        response = await stream_song(make_request({"id": "t1", "u": "bob"}), None)
        assert await _consume(response) == b"audio"
    assert session.call_args.kwargs["username"] == "bob"
    reserve.assert_not_awaited()
    record.assert_not_awaited()


@pytest.mark.asyncio
async def test_cover_art_and_license_require_authentication():
    with patch(
        "Backend.subsonic.router.authenticate_subsonic",
        new_callable=AsyncMock,
        return_value=None,
    ), patch("Backend.subsonic.router.check_auth", new_callable=AsyncMock, return_value=False):
        assert error_code(await get_cover_art(make_request({"id": "tr-1"}))) == (40, "failed")
        assert error_code(await get_license(make_request())) == (40, "failed")

    with patch("Backend.subsonic.router.check_auth", new_callable=AsyncMock, return_value=True):
        assert error_code(await get_license(make_request()))[1] == "ok"

    # HEAD /rest/ping stays unauthenticated for health checks.
    with patch("Backend.subsonic.router.check_auth", new_callable=AsyncMock, return_value=False):
        assert (await ping(make_request(method="HEAD"))).status_code == 200


def _cover_mocks(identity, reserve_result=(True, "")):
    return (
        patch(
            "Backend.subsonic.router.authenticate_subsonic",
            new_callable=AsyncMock,
            return_value=identity,
        ),
        patch.object(
            MusicDB,
            "get_track",
            new_callable=AsyncMock,
            return_value={"id": "tr-1", "channel_id": -100, "message_id": 1},
        ),
        patch(
            "Backend.subsonic.router._download_thumb_from_track",
            new_callable=AsyncMock,
            return_value=b"cover-bytes",
        ),
        patch.object(
            MusicDB,
            "check_and_reserve_token_quota",
            new_callable=AsyncMock,
            return_value=reserve_result,
        ),
        patch.object(MusicDB, "record_token_usage", new_callable=AsyncMock),
    )


@pytest.mark.asyncio
async def test_cover_art_reserves_and_settles_quota_for_token_clients():
    identity = {"username": "bob", "is_admin": False, "auth_method": "apiKey", "token_value": "tok"}
    mocks = _cover_mocks(identity)
    with patch("Backend.subsonic.router.time.time", return_value=1234.5), mocks[0], mocks[
        1
    ], mocks[2], mocks[3] as reserve, mocks[4] as record:
        response = await get_cover_art(make_request({"id": "tr-1"}))
    assert response.body == b"cover-bytes"
    assert COVER_ART_RESERVE_BYTES <= 1024 * 1024
    reserve.assert_awaited_once_with("tok", COVER_ART_RESERVE_BYTES)
    record.assert_awaited_once_with(
        "tok",
        len(b"cover-bytes"),
        reserved_bytes=COVER_ART_RESERVE_BYTES,
        reserved_at=1234.5,
        settlement_id=ANY,
    )


@pytest.mark.asyncio
async def test_cover_art_quota_settlement_retries_once_and_logs_failure():
    identity = {"username": "bob", "is_admin": False, "auth_method": "apiKey", "token_value": "tok"}
    mocks = _cover_mocks(identity)
    with mocks[0], mocks[1], mocks[2], mocks[3], mocks[4] as record:
        record.side_effect = [RuntimeError("db down"), None]
        response = await get_cover_art(make_request({"id": "tr-1"}))
    assert response.body == b"cover-bytes"
    assert record.await_count == 2

    mocks = _cover_mocks(identity)
    with mocks[0], mocks[1], mocks[2], mocks[3], mocks[4] as record:
        record.side_effect = RuntimeError("db down")
        with patch.object(router_module.LOGGER, "error") as error_log:
            await get_cover_art(make_request({"id": "tr-1"}))
    assert record.await_count == 2
    assert error_log.call_count == 1
    logged = str(error_log.call_args)
    assert "bob" in logged and "streamed=11" in logged
    assert "tok" not in logged


@pytest.mark.asyncio
async def test_cover_art_reservation_timestamp_is_after_quota_reserve():
    identity = {"username": "bob", "is_admin": False, "auth_method": "apiKey", "token_value": "tok"}
    mocks = _cover_mocks(identity)
    timestamps = iter([100.0, 1234.5])

    def fake_time():
        return next(timestamps, 1234.5)

    async def reserve_probe(token, reserve_bytes):
        assert fake_time() == 100.0
        return True, ""

    with patch("Backend.subsonic.router.time.time", side_effect=fake_time), mocks[0], mocks[
        1
    ], mocks[2], mocks[3] as reserve, mocks[4] as record:
        reserve.side_effect = reserve_probe
        await get_cover_art(make_request({"id": "tr-1"}))
    assert record.await_args.kwargs["reserved_at"] == 1234.5


@pytest.mark.asyncio
async def test_cover_art_quota_denial_blocks_image_bytes():
    identity = {"username": "bob", "is_admin": False, "auth_method": "apiKey", "token_value": "tok"}
    mocks = _cover_mocks(identity, (False, "daily_limit_exceeded"))
    with mocks[0], mocks[1], mocks[2] as download, mocks[3], mocks[4] as record:
        with pytest.raises(HTTPException) as exc:
            await get_cover_art(make_request({"id": "tr-1"}))
    assert exc.value.status_code == 429
    download.assert_not_awaited()
    record.assert_not_awaited()


@pytest.mark.asyncio
async def test_password_cover_art_is_not_metered():
    identity = {"username": "bob", "is_admin": False, "auth_method": "password", "token_value": None}
    mocks = _cover_mocks(identity)
    with mocks[0], mocks[1], mocks[2], mocks[3] as reserve, mocks[4] as record:
        response = await get_cover_art(make_request({"id": "tr-1"}))
    assert response.body == b"cover-bytes"
    reserve.assert_not_awaited()
    record.assert_not_awaited()


@pytest.mark.asyncio
async def test_cover_art_settles_reservation_when_lookup_raises():
    identity = {"username": "bob", "is_admin": False, "auth_method": "apiKey", "token_value": "tok"}
    mocks = _cover_mocks(identity)
    with mocks[0], patch(
        "Backend.subsonic.router._resolve_cover_art",
        new_callable=AsyncMock,
        side_effect=RuntimeError("boom"),
    ), mocks[3] as reserve, mocks[4] as record:
        with pytest.raises(RuntimeError, match="boom"):
            await get_cover_art(make_request({"id": "tr-1"}))
    reserve.assert_awaited_once_with("tok", COVER_ART_RESERVE_BYTES)
    record.assert_awaited_once_with(
        "tok", 0, reserved_bytes=COVER_ART_RESERVE_BYTES, reserved_at=ANY, settlement_id=ANY
    )


@pytest.mark.asyncio
async def test_web_session_cookie_allows_cover_art_without_subsonic_params():
    req = Request(
        {
            "type": "http",
            "method": "GET",
            "scheme": "http",
            "server": ("testserver", 80),
            "path": "/rest/getCoverArt",
            "raw_path": b"/rest/getCoverArt",
            "query_string": b"id=tr-1",
            "headers": [],
            "session": {"authenticated": True, "username": "alice", "is_admin": False, "session_id": "sid"},
            "client": ("172.20.0.1", 12345),
        }
    )
    mocks = _cover_mocks(None)
    with patch(
        "Backend.web.router.session_is_valid", new_callable=AsyncMock, return_value=True
    ), patch(
        "Backend.web.router._session_auth_token", new_callable=AsyncMock, return_value=""
    ), mocks[0] as auth_subsonic, mocks[1], mocks[2], mocks[3] as reserve, mocks[4] as record:
        response = await get_cover_art(req)

    assert response.status_code == 200
    assert response.body == b"cover-bytes"
    auth_subsonic.assert_not_awaited()
    reserve.assert_not_awaited()
    record.assert_not_awaited()


@pytest.mark.asyncio
async def test_cover_art_explicit_subsonic_creds_override_web_session():
    req = Request(
        {
            "type": "http",
            "method": "GET",
            "scheme": "http",
            "server": ("testserver", 80),
            "path": "/rest/getCoverArt",
            "raw_path": b"/rest/getCoverArt",
            "query_string": b"id=tr-1&u=bob&p=wrong",
            "headers": [],
            "session": {"authenticated": True, "username": "alice", "is_admin": False, "session_id": "sid"},
            "client": ("172.20.0.1", 12345),
        }
    )
    with patch(
        "Backend.subsonic.router.authenticate_subsonic", new_callable=AsyncMock, return_value=None
    ) as auth_subsonic:
        response = await get_cover_art(req)

    auth_subsonic.assert_awaited_once()
    assert error_code(response) == (40, "failed")


@pytest.mark.asyncio
async def test_get_params_rejects_json_objects_and_normalizes_scalars():
    req = make_request(
        method="POST",
        headers={"content-type": "application/json"},
        json_body={
            "id": {"$ne": None},
            "albumId": ["a", "b"],
            "songCount": 50,
            "public": True,
            "name": "ok",
        },
    )
    params = await get_params(req)
    assert "id" not in params
    assert "albumId" not in params
    assert params["songCount"] == "50"
    assert params["public"] == "true"
    assert params["name"] == "ok"


def test_id_param_rejects_structured_values():
    assert _id_param({"id": {"$ne": None}}, "id") == ""
    assert _id_param({"id": ["a", "b"]}, "id") == ""
    assert _id_param({"id": 42}, "id") == "42"


@pytest.mark.asyncio
async def test_json_operator_id_cannot_read_or_delete_arbitrary_records():
    identity = {"username": "bob", "is_admin": False}
    req = make_request(
        method="POST",
        headers={"content-type": "application/json"},
        json_body={"id": {"$ne": None}},
    )
    with patch(
        "Backend.subsonic.router.authenticate_subsonic",
        new_callable=AsyncMock,
        return_value=identity,
    ), patch(
        "Backend.subsonic.router.check_auth", new_callable=AsyncMock, return_value=True
    ), patch.object(
        MusicDB, "get_track", new_callable=AsyncMock, return_value={"id": "any"}
    ) as get_track, patch.object(
        MusicDB, "get_album", new_callable=AsyncMock, return_value={"id": "any"}
    ) as get_album_mock, patch.object(
        MusicDB, "get_artist", new_callable=AsyncMock, return_value={"id": "any"}
    ) as get_artist_mock, patch.object(
        MusicDB,
        "get_playlist",
        new_callable=AsyncMock,
        return_value={"id": "any", "name": "secret"},
    ) as get_playlist_mock, patch.object(
        MusicDB,
        "delete_playlist",
        new_callable=AsyncMock,
        return_value=True,
    ) as delete_playlist_mock:
        assert error_code(await get_song(req))[0] == 10
        assert error_code(await get_album(req))[0] == 10
        assert error_code(await get_artist(req))[0] == 10
        assert error_code(await get_playlist(req))[0] == 10
        assert error_code(await delete_playlist(req))[0] == 10
    get_track.assert_not_awaited()
    get_album_mock.assert_not_awaited()
    get_artist_mock.assert_not_awaited()
    get_playlist_mock.assert_not_awaited()
    delete_playlist_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_playlist_endpoints_scope_owner_to_authenticated_user():
    bob = {"username": "bob", "is_admin": False}
    with patch(
        "Backend.subsonic.router.authenticate_subsonic",
        new_callable=AsyncMock,
        return_value=bob,
    ):
        with patch.object(
            MusicDB, "get_playlist", new_callable=AsyncMock, return_value=None
        ) as get_mock:
            await get_playlist(make_request({"id": "pl1", "u": "admin"}))
            assert get_mock.call_args.kwargs["owner"] == "bob"

        own_playlist = {"id": "pl1", "name": "mine", "owner": "bob", "tracks": []}
        with patch.object(
            MusicDB, "update_playlist", new_callable=AsyncMock, return_value=True
        ) as update_mock, patch.object(
            MusicDB, "get_playlist", new_callable=AsyncMock, return_value=own_playlist
        ):
            await update_playlist(make_request({"playlistId": "pl1"}))
            assert update_mock.call_args.kwargs["owner"] == "bob"

        with patch.object(
            MusicDB, "delete_playlist", new_callable=AsyncMock, return_value=True
        ) as delete_mock, patch.object(
            MusicDB, "get_playlist", new_callable=AsyncMock, return_value=own_playlist
        ):
            await delete_playlist(make_request({"id": "pl1"}))
            assert delete_mock.call_args.kwargs["owner"] == "bob"

        with patch.object(
            MusicDB, "get_playlists", new_callable=AsyncMock, return_value=[]
        ) as list_mock:
            await get_playlists(make_request({"u": "admin"}))
            assert list_mock.call_args.kwargs["owner"] == "bob"

        with patch.object(
            MusicDB, "update_playlist", new_callable=AsyncMock, return_value=True
        ) as update_mock, patch.object(
            MusicDB,
            "get_playlist",
            new_callable=AsyncMock,
            return_value={"id": "pl1", "name": "mine", "owner": "bob", "tracks": []},
        ), patch.object(MusicDB, "get_tracks_by_ids", new_callable=AsyncMock, return_value=[]):
            await create_playlist(make_request({"playlistId": "pl1", "name": "mine"}))
            assert update_mock.call_args.kwargs["owner"] == "bob"


@pytest.mark.asyncio
async def test_other_users_private_playlists_are_not_read_modified_or_deleted():
    bob = {"username": "bob", "is_admin": False}
    with patch(
        "Backend.subsonic.router.authenticate_subsonic",
        new_callable=AsyncMock,
        return_value=bob,
    ), patch.object(
        MusicDB, "get_playlist", new_callable=AsyncMock, return_value=None
    ), patch.object(
        MusicDB, "update_playlist", new_callable=AsyncMock, return_value=False
    ), patch.object(
        MusicDB, "delete_playlist", new_callable=AsyncMock, return_value=False
    ):
        assert error_code(await get_playlist(make_request({"id": "pl-other"}))) == (70, "failed")
        assert error_code(
            await update_playlist(make_request({"playlistId": "pl-other", "name": "hijack"}))
        ) == (70, "failed")
        assert error_code(await delete_playlist(make_request({"id": "pl-other"}))) == (70, "failed")


@pytest.mark.asyncio
async def test_other_users_public_playlist_cannot_be_modified_or_deleted():
    bob = {"username": "bob", "is_admin": False}
    other_public = {"id": "pl-other", "name": "shared", "owner": "alice", "public": True, "tracks": []}
    with patch(
        "Backend.subsonic.router.authenticate_subsonic",
        new_callable=AsyncMock,
        return_value=bob,
    ), patch.object(
        MusicDB, "get_playlist", new_callable=AsyncMock, return_value=other_public
    ), patch.object(
        MusicDB, "update_playlist", new_callable=AsyncMock, return_value=True
    ) as update_mock, patch.object(
        MusicDB, "delete_playlist", new_callable=AsyncMock, return_value=True
    ) as delete_mock:
        assert error_code(
            await update_playlist(make_request({"playlistId": "pl-other", "name": "hijack"}))
        ) == (50, "failed")
        assert error_code(await delete_playlist(make_request({"id": "pl-other"}))) == (50, "failed")
        assert error_code(
            await create_playlist(make_request({"playlistId": "pl-other", "name": "hijack"}))
        ) == (50, "failed")
    update_mock.assert_not_awaited()
    delete_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_admin_playlist_access_bypasses_owner_filter():
    admin = {"username": "admin", "is_admin": True}
    with patch(
        "Backend.subsonic.router.authenticate_subsonic",
        new_callable=AsyncMock,
        return_value=admin,
    ):
        with patch.object(
            MusicDB,
            "get_playlist",
            new_callable=AsyncMock,
            return_value={"id": "pl1", "name": "theirs", "tracks": []},
        ) as get_mock, patch.object(
            MusicDB, "get_tracks_by_ids", new_callable=AsyncMock, return_value=[]
        ):
            assert error_code(await get_playlist(make_request({"id": "pl1"})))[1] == "ok"
            assert get_mock.call_args.kwargs["owner"] is None

        with patch.object(
            MusicDB, "update_playlist", new_callable=AsyncMock, return_value=True
        ) as update_mock:
            await update_playlist(make_request({"playlistId": "pl1", "name": "renamed"}))
            assert update_mock.call_args.kwargs["owner"] is None

        with patch.object(
            MusicDB, "delete_playlist", new_callable=AsyncMock, return_value=True
        ) as delete_mock:
            await delete_playlist(make_request({"id": "pl1"}))
            assert delete_mock.call_args.kwargs["owner"] is None

        with patch.object(
            MusicDB, "get_playlists", new_callable=AsyncMock, return_value=[]
        ) as list_mock:
            await get_playlists(make_request())
            assert list_mock.call_args.kwargs["owner"] is None


@pytest.mark.asyncio
async def test_get_user_requires_admin_or_self():
    bob = {"username": "bob", "is_admin": False, "auth_method": "password"}
    admin = {"username": "admin", "is_admin": True, "auth_method": "password"}
    with patch(
        "Backend.subsonic.router.authenticate_subsonic",
        new_callable=AsyncMock,
        return_value=bob,
    ), patch.object(
        MusicDB,
        "get_user",
        new_callable=AsyncMock,
        return_value={"username": "bob", "email": "bob@example.com"},
    ) as get_user_mock:
        assert error_code(await get_user(make_request({"username": "admin"}))) == (50, "failed")
        get_user_mock.assert_not_awaited()
        response = await get_user(make_request({"username": "bob"}))
        assert error_code(response)[1] == "ok"
        assert "bob@example.com" in response.body.decode()

    with patch(
        "Backend.subsonic.router.authenticate_subsonic",
        new_callable=AsyncMock,
        return_value=admin,
    ), patch.object(
        MusicDB,
        "get_user",
        new_callable=AsyncMock,
        return_value={"username": "bob", "email": "bob@example.com"},
    ) as get_user_mock:
        assert error_code(await get_user(make_request({"username": "bob"})))[1] == "ok"
        get_user_mock.assert_awaited_once_with("bob")

    api_key_bob = {"username": "bob", "is_admin": False, "auth_method": "apiKey"}
    with patch(
        "Backend.subsonic.router.authenticate_subsonic",
        new_callable=AsyncMock,
        return_value=api_key_bob,
    ), patch.object(
        MusicDB,
        "get_user",
        new_callable=AsyncMock,
        return_value={"username": "bob", "email": "bob@example.com"},
    ) as get_user_mock:
        assert error_code(await get_user(make_request({"u": "admin"})))[1] == "ok"
        get_user_mock.assert_awaited_once_with("bob")

    with patch(
        "Backend.subsonic.router.authenticate_subsonic",
        new_callable=AsyncMock,
        return_value=None,
    ):
        assert error_code(await get_user(make_request())) == (40, "failed")


@pytest.mark.asyncio
async def test_search_and_list_counts_are_clamped():
    empty = {"artists": [], "albums": [], "tracks": []}
    with patch(
        "Backend.subsonic.router.check_auth", new_callable=AsyncMock, return_value=True
    ), patch.object(
        MusicDB, "search", new_callable=AsyncMock, return_value=empty
    ) as search_mock:
        await search(
            make_request(
                {"artistCount": "100000", "albumCount": "100000", "songCount": "100000"}
            )
        )
    kwargs = search_mock.call_args.kwargs
    assert kwargs["artist_limit"] == MAX_LIST_COUNT
    assert kwargs["album_limit"] == MAX_LIST_COUNT
    assert kwargs["song_limit"] == MAX_LIST_COUNT

    with patch(
        "Backend.subsonic.router.check_auth", new_callable=AsyncMock, return_value=True
    ), patch.object(
        MusicDB, "get_songs_by_genre", new_callable=AsyncMock, return_value=[]
    ) as genre_mock, patch.object(
        MusicDB, "get_top_songs", new_callable=AsyncMock, return_value=[]
    ) as top_mock:
        await get_songs_by_genre(make_request({"count": "100000"}))
        await get_top_songs(make_request({"count": "100000"}))
    assert genre_mock.call_args.kwargs["count"] == MAX_LIST_COUNT
    assert top_mock.call_args.kwargs["count"] == MAX_LIST_COUNT


@pytest.mark.asyncio
async def test_similar_songs_caps_candidate_scan_at_five_times_count():
    class FakeCursor:
        def __init__(self):
            self.limit_value = None
            self.to_list_length = None

        def limit(self, value):
            self.limit_value = value
            return self

        async def to_list(self, length):
            self.to_list_length = length
            return []

    cursor = FakeCursor()
    fake_db = MagicMock()
    fake_db.tracks.find.return_value = cursor
    with patch(
        "Backend.subsonic.router.check_auth", new_callable=AsyncMock, return_value=True
    ), patch.object(
        MusicDB,
        "get_track",
        new_callable=AsyncMock,
        return_value={"id": "t1", "artist_id": "a1", "genre": "Rock"},
    ), patch(
        "Backend.database.db._db", fake_db
    ), patch.object(
        MusicDB, "get_tracks_by_ids", new_callable=AsyncMock, return_value=[]
    ):
        await get_similar_songs2(make_request({"id": "t1", "count": "100000"}))
    assert cursor.limit_value == MAX_LIST_COUNT * 5
    assert cursor.to_list_length == MAX_LIST_COUNT * 5


@pytest.mark.asyncio
async def test_stream_uses_safe_audio_mime_and_drops_wildcard_cors():
    identity = {"username": "bob", "is_admin": False, "auth_method": "password"}
    unsafe_track = {
        "id": "t1",
        "size": 100,
        "channel_id": -100,
        "message_id": 1,
        "mime_type": "text/html",
        "file_name": "track.bin",
    }
    mocks = _stream_mocks(identity, track=unsafe_track)
    with mocks[0], mocks[1], mocks[2] as streamer, mocks[3], mocks[4], mocks[5]:
        streamer.stream_range.return_value = iter([b"audio"])
        response = await stream_song(make_request({"id": "t1"}), None)
        assert await _consume(response) == b"audio"
    assert response.headers["content-type"] == "application/octet-stream"
    assert "access-control-allow-origin" not in {k.lower() for k in response.headers}


@pytest.mark.asyncio
async def test_blank_owner_token_cannot_authenticate_as_admin(monkeypatch):
    """An ownerless token must not borrow the effective admin identity."""
    monkeypatch.setattr(MusicDB, "_settings_cache", {})
    monkeypatch.setattr(Config, "SUBSONIC_USER", "Admin")
    monkeypatch.setattr(Config, "SUBSONIC_PASS", "rotate-out-env-password")
    ownerless = {"username": "  ", "is_admin": True, "is_active": True}
    with patch.object(
        MusicDB, "get_api_token", new_callable=AsyncMock, return_value=ownerless
    ):
        assert await auth_module.verify_subsonic_auth_async(
            u="admin", p="ownerless-token"
        ) is False
        assert await auth_module.verify_subsonic_auth_async(
            u="admin", p="ownerless-token"
        ) is False
        identity = await authenticate_subsonic({"u": "admin", "p": "ownerless-token"})
    assert identity is None


@pytest.mark.asyncio
async def test_token_as_password_requires_exact_owner_match(monkeypatch):
    monkeypatch.setattr(MusicDB, "_settings_cache", {})
    monkeypatch.setattr(Config, "SUBSONIC_USER", "admin")
    monkeypatch.setattr(Config, "SUBSONIC_PASS", "strong-env-password")
    token_doc = {"username": "BoB", "is_admin": False, "is_active": True}
    with patch.object(MusicDB, "get_api_token", new_callable=AsyncMock, return_value=token_doc):
        assert await auth_module.verify_subsonic_auth_async(
            u="bob", p="token-secret"
        ) is True
        assert await auth_module.verify_subsonic_auth_async(
            u="admin", p="token-secret"
        ) is False
        assert await auth_module.verify_subsonic_auth_async(p="token-secret") is False


@pytest.mark.asyncio
async def test_db_lookup_failure_does_not_resurrect_env_password(monkeypatch):
    """A Mongo outage must not make a rotated-out env password valid again."""
    monkeypatch.setattr(MusicDB, "_settings_cache", {})
    monkeypatch.setattr(Config, "SUBSONIC_USER", "admin")
    monkeypatch.setattr(Config, "SUBSONIC_PASS", "rotated-out-password")
    with patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, side_effect=RuntimeError("db down")
    ), patch(
        "Backend.subsonic.auth.verify_subsonic_auth", new_callable=MagicMock, return_value=True
    ) as sync_verify:
        assert await auth_module.verify_subsonic_auth_async(
            u="admin", p="rotated-out-password"
        ) is False
    sync_verify.assert_not_called()


@pytest.mark.asyncio
async def test_change_password_revokes_tokens_before_hash_write(deactivate_tokens_spy):
    identity = {"username": "bob", "is_admin": False, "auth_method": "password"}
    order = []

    async def mark_revoke(username):
        order.append("revoke")

    async def mark_sessions(username):
        order.append("sessions")

    async def mark_write(username, updates):
        order.append("write")
        return True

    deactivate_tokens_spy.side_effect = mark_revoke
    with patch(
        "Backend.subsonic.router.authenticate_subsonic",
        new_callable=AsyncMock,
        return_value=identity,
    ), patch.object(
        MusicDB, "update_user", new_callable=AsyncMock, side_effect=mark_write
    ), patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, return_value={"username": "bob"}
    ), patch.object(
        MusicDB, "delete_user_sessions", new_callable=AsyncMock, side_effect=mark_sessions, create=True
    ):
        response = await change_password(
            make_request({"username": "bob", "password": STRONG_PASSWORD})
        )
    assert error_code(response)[1] == "ok"
    assert order == ["revoke", "sessions", "write"]


@pytest.mark.asyncio
async def test_update_user_demotion_with_password_stores_hash_in_new_doc(
    deactivate_tokens_spy,
):
    """A docless demotion plus password must not insert a passwordless doc."""
    identity = {"username": "admin", "is_admin": True, "auth_method": "password"}
    order = []

    async def mark_ensure(username, fields):
        order.append("ensure")
        return True

    async def mark_write(username, updates):
        order.append("write")
        return True

    with patch(
        "Backend.subsonic.router.authenticate_subsonic",
        new_callable=AsyncMock,
        return_value=identity,
    ), patch.object(
        MusicDB, "update_user", new_callable=AsyncMock, side_effect=mark_write
    ) as update, patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, return_value=None
    ), patch.object(
        MusicDB, "ensure_local_user_document", new_callable=AsyncMock, side_effect=mark_ensure
    ) as ensure, patch.object(
        MusicDB, "delete_user_sessions", new_callable=AsyncMock, create=True
    ) as revoke_sessions, patch.object(
        MusicDB, "revoke_admin_tokens", new_callable=AsyncMock, create=True
    ) as revoke_tokens:
        response = await update_user(
            make_request(
                {"username": "newbie", "adminRole": "false", "password": STRONG_PASSWORD}
            )
        )
    assert error_code(response)[1] == "ok"
    ensure.assert_awaited_once_with("newbie", {"adminRole": False, "settingsRole": False})
    update.assert_awaited_once_with(
        "newbie", {"password": STRONG_PASSWORD, "adminRole": False}
    )
    assert order == ["ensure", "write"]
    revoke_sessions.assert_awaited_once_with("newbie")
    deactivate_tokens_spy.assert_awaited_once_with("newbie")
    revoke_tokens.assert_awaited_once_with("newbie")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "user_doc, expected_admin",
    [
        ({"username": "admin", "display_name": "Admin"}, True),
        ({"username": "admin", "adminRole": False}, False),
        ({"username": "admin", "adminRole": "false"}, False),
        ({"username": "admin", "adminRole": "maybe"}, False),
    ],
)
async def test_missing_admin_role_key_allows_env_admin_token_inheritance(
    monkeypatch, user_doc, expected_admin
):
    """No role key means no local override; an explicit false still wins."""
    monkeypatch.setattr(MusicDB, "_settings_cache", {"subsonic_user": " ADMIN "})
    monkeypatch.setattr(Config, "SUBSONIC_USER", "ignored")
    token_doc = {"username": "admin", "is_admin": True, "is_active": True}
    with patch(
        "Backend.subsonic.auth.verify_subsonic_auth_async",
        new_callable=AsyncMock,
        return_value=True,
    ), patch(
        "Backend.subsonic.auth.verify_api_key", new_callable=AsyncMock, return_value=True
    ), patch.object(
        MusicDB, "get_api_token", new_callable=AsyncMock, return_value=token_doc
    ), patch.object(MusicDB, "get_user", new_callable=AsyncMock, return_value=user_doc):
        identity = await authenticate_subsonic({"apiKey": "tok"})
    assert identity is not None
    assert identity["is_admin"] is expected_admin


@pytest.mark.asyncio
async def test_roleless_doc_does_not_promote_non_env_token_owner(monkeypatch):
    """A roleless profile doc is not a local role grant for arbitrary tokens."""
    monkeypatch.setattr(MusicDB, "_settings_cache", {"subsonic_user": " ADMIN "})
    monkeypatch.setattr(Config, "SUBSONIC_USER", "ignored")
    token_doc = {"username": "intruder", "is_admin": True, "is_active": True}
    with patch(
        "Backend.subsonic.auth.verify_subsonic_auth_async",
        new_callable=AsyncMock,
        return_value=True,
    ), patch(
        "Backend.subsonic.auth.verify_api_key", new_callable=AsyncMock, return_value=True
    ), patch.object(
        MusicDB, "get_api_token", new_callable=AsyncMock, return_value=token_doc
    ), patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, return_value={"username": "intruder"}
    ):
        identity = await authenticate_subsonic({"apiKey": "tok"})
    assert identity is not None
    assert identity["is_admin"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "endpoint, params",
    [
        (create_user, {"username": "new", "password": "pw"}),
        (create_user, {"username": "new", "password": "Password123"}),
        (update_user, {"username": "bob", "password": "pw"}),
        (update_user, {"username": "bob", "password": "Password123"}),
        (change_password, {"username": "bob", "password": "pw"}),
        (change_password, {"username": "bob", "password": "Password123"}),
    ],
)
async def test_weak_rest_passwords_are_rejected_before_any_write(
    endpoint, params, deactivate_tokens_spy
):
    identity = {"username": "admin", "is_admin": True, "auth_method": "password"}
    with patch(
        "Backend.subsonic.router.authenticate_subsonic",
        new_callable=AsyncMock,
        return_value=identity,
    ), patch.object(
        MusicDB, "create_user", new_callable=AsyncMock
    ) as create, patch.object(
        MusicDB, "update_user", new_callable=AsyncMock
    ) as update, patch.object(
        MusicDB, "ensure_local_user_document", new_callable=AsyncMock
    ) as ensure, patch.object(
        MusicDB, "delete_user_sessions", new_callable=AsyncMock, create=True
    ) as revoke_sessions:
        response = await endpoint(make_request(params))
    assert error_code(response)[0] == 0
    message = json.loads(response.body)["subsonic-response"]["error"]["message"]
    assert "at least 8" in message or "placeholder" in message
    create.assert_not_awaited()
    update.assert_not_awaited()
    ensure.assert_not_awaited()
    revoke_sessions.assert_not_awaited()
    deactivate_tokens_spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_stream_quota_retry_reuses_one_settlement_id():
    identity = {"username": "bob", "is_admin": False, "auth_method": "apiKey", "token_value": "tok"}
    mocks = _stream_mocks(identity)
    with mocks[0], mocks[1], mocks[2] as streamer, mocks[3], mocks[4], mocks[5] as record:
        streamer.stream_range.return_value = iter([b"audio"])
        record.side_effect = [RuntimeError("db down"), None]
        response = await stream_song(make_request({"id": "t1"}), None)
        assert await _consume(response) == b"audio"
    assert record.await_count == 2
    ids = [call.kwargs["settlement_id"] for call in record.await_args_list]
    assert ids[0] and ids[0] == ids[1]


@pytest.mark.asyncio
async def test_cover_art_quota_retry_reuses_one_settlement_id():
    identity = {"username": "bob", "is_admin": False, "auth_method": "apiKey", "token_value": "tok"}
    mocks = _cover_mocks(identity)
    with mocks[0], mocks[1], mocks[2], mocks[3], mocks[4] as record:
        record.side_effect = [RuntimeError("db down"), None]
        await get_cover_art(make_request({"id": "tr-1"}))
    assert record.await_count == 2
    ids = [call.kwargs["settlement_id"] for call in record.await_args_list]
    assert ids[0] and ids[0] == ids[1]


def test_param_body_cap_is_one_mib_with_real_chunked_requests():
    assert MAX_PARAM_BODY_BYTES == 1048576
    app = FastAPI()

    @app.post("/probe")
    async def probe(request: Request):
        bounded = await _cache_bounded_param_body(request)
        if bounded is False:
            return {"bounded": False}
        data = await request.json()
        return {"bounded": bounded, "u": data.get("u")}

    client = TestClient(app)
    small = client.post("/probe", content=iter([b'{"u":', b'"bob"}']))
    assert small.status_code == 200
    assert small.json() == {"bounded": True, "u": "bob"}
    # A chunked body without content-length still hits the literal 1 MiB cap.
    oversized = client.post(
        "/probe", content=iter([b"x" * 1048576, b"x"])
    )
    assert oversized.status_code == 200
    assert oversized.json() == {"bounded": False}


@pytest.mark.asyncio
async def test_change_password_hash_write_failure_reports_clearly(deactivate_tokens_spy):
    identity = {"username": "bob", "is_admin": False, "auth_method": "password"}
    with patch(
        "Backend.subsonic.router.authenticate_subsonic",
        new_callable=AsyncMock,
        return_value=identity,
    ), patch.object(
        MusicDB, "update_user", new_callable=AsyncMock, return_value=False
    ) as update, patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, return_value={"username": "bob"}
    ), patch.object(
        MusicDB, "delete_user_sessions", new_callable=AsyncMock, create=True
    ) as revoke_sessions:
        response = await change_password(
            make_request({"username": "bob", "password": STRONG_PASSWORD})
        )
    assert error_code(response) == (0, "failed")
    message = json.loads(response.body)["subsonic-response"]["error"]["message"]
    assert "after API tokens were revoked" in message
    assert "not changed" in message
    update.assert_awaited_once_with("bob", {"password": STRONG_PASSWORD})
    revoke_sessions.assert_awaited_once_with("bob")
    deactivate_tokens_spy.assert_awaited_once_with("bob")

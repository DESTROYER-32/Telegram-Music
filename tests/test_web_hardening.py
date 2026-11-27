"""Regression tests for web-console hardening fixes."""

import inspect
import re
import time
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

from Backend import __main__ as main_module
from Backend.__main__ import app, _error_context, main, run_startup_security_checks
from Backend.config import Config
from Backend.database.db import MusicDB
from Backend.telegram import bot
from Backend.security import hash_password
from Backend.subsonic import auth as subsonic_auth
from Backend.web.router import (
    UNKNOWN_STREAM_RESERVE_BYTES,
    _allowed_cors_origin,
    _identity_allows_admin,
    _start_web_session,
    _token_owner_is_admin,
    api_change_profile_password,
    api_create_playlist,
    api_create_token,
    api_create_user,
    api_get_playlist_detail,
    api_get_settings,
    api_stream_audio,
    api_update_profile,
    api_update_settings,
    api_update_user,
    is_admin_request,
    login_post,
    options_stream_audio,
    require_admin,
    require_stream_access,
    session_is_valid,
)


def _request(session=None, headers=None, method="GET", path="/"):
    return Request(
        {
            "type": "http",
            "method": method,
            "scheme": "http",
            "server": ("testserver", 80),
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": headers or [],
            "session": session or {},
            "client": ("127.0.0.1", 1234),
        }
    )


def _json_request(payload):
    import json

    request = _request(method="POST", headers=[(b"content-type", b"application/json")])
    request._body = json.dumps(payload).encode()
    return request


def _assert_usage_recorded(record, token, streamed, reserved, *, before):
    """Settlement must carry the reservation timestamp captured at reserve time."""
    record.assert_awaited_once()
    args, kwargs = record.await_args
    assert args == (token, streamed)
    assert kwargs["reserved_bytes"] == reserved
    assert 0 < kwargs["reserved_at"] <= before
    assert re.fullmatch(r"[0-9a-f]{32}", kwargs["settlement_id"])


@pytest.mark.asyncio
async def test_playlist_detail_forbidden_for_foreign_owner():
    """Regression: is_admin() is sync; awaiting it used to raise TypeError."""
    request = _request({"authenticated": True, "username": "bob", "is_admin": False})
    playlist = {"id": "pl-1", "owner": "alice", "tracks": []}

    with patch.object(MusicDB, "get_playlist", new_callable=AsyncMock, return_value=playlist):
        with pytest.raises(HTTPException) as exc_info:
            await api_get_playlist_detail("pl-1", request)

    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_playlist_detail_allows_owner_case_insensitively_and_admin():
    playlist = {"id": "pl-1", "owner": "Alice", "tracks": []}
    with patch.object(MusicDB, "get_playlist", new_callable=AsyncMock, return_value=playlist), patch.object(
        MusicDB, "get_tracks_by_ids", new_callable=AsyncMock, return_value=[]
    ):
        owner_request = _request({"authenticated": True, "username": "alice", "is_admin": False})
        assert (await api_get_playlist_detail("pl-1", owner_request))["id"] == "pl-1"

        admin_request = _request({"authenticated": True, "username": "root", "is_admin": True})
        assert (await api_get_playlist_detail("pl-1", admin_request))["id"] == "pl-1"


@pytest.mark.asyncio
async def test_create_playlist_normalizes_mixed_case_session_owner():
    """Private playlists must be reachable by lowercased owner lookups."""
    request = _json_request({"name": "My list", "public": False})
    request.session.update({"username": "  Alice  "})
    with patch.object(
        MusicDB, "create_playlist", new_callable=AsyncMock, return_value="pl-1"
    ) as create, patch.object(
        MusicDB,
        "get_playlist",
        new_callable=AsyncMock,
        return_value={"id": "pl-1", "owner": "alice"},
    ):
        result = await api_create_playlist(request)

    assert result["status"] == "ok"
    create.assert_awaited_once()
    assert create.await_args.kwargs["owner"] == "alice"


async def _attempt_token_login(username, token_doc):
    request = _request()
    with patch("Backend.web.router.extract_client_ip", return_value="127.0.0.1"), patch(
        "Backend.web.router.is_ip_rate_limited", return_value=False
    ), patch(
        "Backend.web.router.get_effective_subsonic_creds", return_value=("admin", "env-pass")
    ), patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, return_value=None
    ), patch.object(
        MusicDB, "authenticate_user", new_callable=AsyncMock, return_value=(None, False)
    ), patch.object(
        MusicDB, "get_api_token", new_callable=AsyncMock, return_value=token_doc
    ), patch(
        "Backend.web.router.record_auth_success"
    ), patch(
        "Backend.web.router.record_auth_failure"
    ), patch(
        "Backend.web.router._start_web_session", new_callable=AsyncMock
    ) as start_session:
        response = await login_post(request, username=username, password="tok-value")
        return response, start_session.await_args


@pytest.mark.asyncio
async def test_token_login_requires_matching_owner():
    token = {"username": "bob", "is_admin": True, "is_active": True, "expires_at": None}
    response, start_session = await _attempt_token_login("alice", token)
    assert response.status_code == 401
    assert start_session is None


@pytest.mark.asyncio
async def test_token_login_rejects_expired_token():
    token = {
        "username": "alice",
        "is_admin": True,
        "is_active": True,
        "expires_at": time.time() - 60,
    }
    response, start_session = await _attempt_token_login("alice", token)
    assert response.status_code == 401
    assert start_session is None


@pytest.mark.asyncio
async def test_token_login_binds_admin_token_to_owner_case_insensitively():
    token = {
        "username": "alice",
        "is_admin": True,
        "is_active": True,
        "expires_at": time.time() + 3600,
    }
    response, start_session = await _attempt_token_login("ALICE", token)
    assert response.status_code == 302
    assert response.headers["location"] == "/"
    assert start_session.args[1] == "alice"
    assert start_session.kwargs["is_admin_user"] is True
    assert start_session.kwargs["auth_token"] == "tok-value"


@pytest.mark.asyncio
async def test_admin_token_expiry_blocks_admin_requests():
    expired = {"is_active": True, "is_admin": True, "expires_at": time.time() - 10}
    with patch.object(MusicDB, "get_api_token", new_callable=AsyncMock, return_value=expired):
        verdict = await MusicDB.verify_token_access("tok")
    assert verdict["valid"] is False
    assert verdict["reason"] == "expired"

    request = _request(headers=[(b"x-api-token", b"tok")])
    with patch.object(
        MusicDB,
        "verify_token_access",
        new_callable=AsyncMock,
        return_value={"valid": False, "reason": "expired", "token": expired},
    ):
        assert await is_admin_request(request) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("user_doc", [None, {"adminRole": False}])
async def test_stale_admin_token_denied_when_owner_demoted_or_missing(user_doc):
    """A token minted as admin must not survive its owner's demotion."""
    request = _request(headers=[(b"authorization", b"Bearer tok")])
    token_doc = {"username": "ALICE", "is_admin": True}
    with patch.object(
        MusicDB,
        "verify_token_access",
        new_callable=AsyncMock,
        return_value={"valid": True, "token": token_doc},
    ), patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, return_value=user_doc
    ) as get_user:
        assert await is_admin_request(request) is False
    get_user.assert_awaited_once_with("alice")


@pytest.mark.asyncio
async def test_admin_token_owner_is_looked_up_lowercased():
    request = _request(headers=[(b"x-api-token", b"tok")])
    token_doc = {"username": "  ALICE  ", "is_admin": True}
    with patch.object(
        MusicDB,
        "verify_token_access",
        new_callable=AsyncMock,
        return_value={"valid": True, "token": token_doc},
    ), patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, return_value={"adminRole": True}
    ) as get_user:
        assert await is_admin_request(request) is True
    get_user.assert_awaited_once_with("alice")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("owner", "expected"),
    [("admin", True), ("  ADMIN  ", True), ("other-admin", False), ("", False)],
)
async def test_env_admin_fallback_requires_exact_owner_and_no_user_doc(owner, expected):
    """The env admin has no DB document until a local password is configured."""
    with patch(
        "Backend.web.router.get_effective_subsonic_creds", return_value=(" Admin ", "pw")
    ), patch.object(MusicDB, "get_user", new_callable=AsyncMock, return_value=None) as get_user:
        assert await _token_owner_is_admin({"username": owner, "is_admin": True}) is expected

    if owner.strip():
        get_user.assert_awaited_once_with(owner.strip().lower())
    else:
        get_user.assert_not_awaited()


@pytest.mark.asyncio
async def test_env_admin_api_token_is_admin_without_user_document():
    request = _request(headers=[(b"x-api-token", b"tok")])
    with patch.object(Config, "SUBSONIC_USER", "old-admin"), patch(
        "Backend.web.router.get_effective_subsonic_creds", return_value=("Admin", "pw")
    ), patch.object(
        MusicDB,
        "verify_token_access",
        new_callable=AsyncMock,
        return_value={
            "valid": True,
            "token": {"username": "  ADMIN ", "is_admin": True},
        },
    ), patch.object(MusicDB, "get_user", new_callable=AsyncMock, return_value=None) as get_user:
        assert await is_admin_request(request) is True
        assert await require_admin(request) is True
    get_user.assert_awaited_with("admin")


@pytest.mark.asyncio
async def test_env_admin_token_denied_as_soon_as_demotion_doc_exists():
    """A Subsonic demotion writes adminRole:false and must revoke env-admin tokens."""
    request = _request(
        {"authenticated": True, "username": "admin", "is_admin": False, "session_id": "sid"},
        headers=[(b"authorization", b"Bearer tok")],
    )
    with patch.object(Config, "SUBSONIC_USER", "admin"), patch(
        "Backend.web.router.get_effective_subsonic_creds", return_value=("admin", "pw")
    ), patch(
        "Backend.web.router.session_is_valid", new_callable=AsyncMock, return_value=False
    ), patch.object(
        MusicDB,
        "verify_token_access",
        new_callable=AsyncMock,
        return_value={"valid": True, "token": {"username": "ADMIN", "is_admin": True}},
    ), patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, return_value={"adminRole": False}
    ) as get_user:
        assert await is_admin_request(request) is False
        with pytest.raises(HTTPException) as exc_info:
            await require_admin(request)
    assert exc_info.value.status_code == 403
    get_user.assert_awaited_with("admin")


@pytest.mark.asyncio
async def test_roleless_user_doc_keeps_env_admin_fallback():
    """A profile upsert creates a doc with no adminRole; that is not a demotion."""
    with patch(
        "Backend.web.router.get_effective_subsonic_creds", return_value=("admin", "pw")
    ), patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, return_value={"username": "admin"}
    ):
        assert await _token_owner_is_admin({"username": "admin", "is_admin": True}) is True
        assert await _identity_allows_admin("ADMIN") is True
        assert await _identity_allows_admin("someone-else") is False


@pytest.mark.asyncio
async def test_present_demotion_doc_still_denies_env_admin_fallback():
    with patch(
        "Backend.web.router.get_effective_subsonic_creds", return_value=("admin", "pw")
    ), patch.object(MusicDB, "get_user", new_callable=AsyncMock, return_value={"adminRole": False}):
        assert await _identity_allows_admin("admin") is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("role", "expected"),
    [("false", False), ("maybe", False), ("0", False), ("true", True), ("1", True)],
)
async def test_web_admin_role_strings_are_normalized(role, expected):
    """A legacy string role must not be treated by Python truthiness."""
    with patch(
        "Backend.web.router.get_effective_subsonic_creds", return_value=("admin", "pw")
    ), patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, return_value={"adminRole": role}
    ):
        assert await _identity_allows_admin("admin") is expected
        assert await _token_owner_is_admin(
            {"username": "  ADMIN  ", "is_admin": True}
        ) is expected


@pytest.mark.asyncio
async def test_env_admin_profile_update_retains_admin_without_role_doc():
    """Profile/avatar upserts must not silently strip the env admin role."""
    roleless_doc = {"username": "admin", "email": "new@example.test"}
    request = _json_request({"email": "new@example.test"})
    request.session.update(
        {"authenticated": True, "username": "admin", "is_admin": True, "session_id": "sid"}
    )
    with patch(
        "Backend.web.router.get_effective_subsonic_creds", return_value=("admin", "pw")
    ), patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, return_value=roleless_doc
    ), patch.object(
        MusicDB, "update_user_profile", new_callable=AsyncMock, return_value=roleless_doc
    ) as update_profile, patch.object(
        MusicDB, "get_session", new_callable=AsyncMock, return_value={"is_admin": True}
    ), patch.object(MusicDB, "is_session_valid", new_callable=AsyncMock, return_value=True):
        result = await api_update_profile(request)
        assert await session_is_valid(request) is True

    assert result["status"] == "ok"
    update_profile.assert_awaited_once_with("admin", {"email": "new@example.test"})


@pytest.mark.asyncio
async def test_renamed_env_admin_token_fallback_follows_effective_username():
    """Changing subsonic_user in settings must move, not duplicate, env admin."""
    with patch.object(Config, "SUBSONIC_USER", "old-admin"), patch(
        "Backend.web.router.get_effective_subsonic_creds", return_value=("new-admin", "pw")
    ), patch.object(MusicDB, "get_user", new_callable=AsyncMock, return_value=None) as get_user:
        assert await _token_owner_is_admin({"username": "new-admin", "is_admin": True}) is True
        assert await _token_owner_is_admin({"username": "old-admin", "is_admin": True}) is False
    assert get_user.await_args_list == [call("new-admin"), call("old-admin")]


@pytest.mark.asyncio
async def test_docless_renamed_env_admin_session_still_valid():
    """The DB still compares to Config; the router must revalidate admin itself."""
    request = _request(
        {"authenticated": True, "username": "new-admin", "is_admin": True, "session_id": "sid"}
    )
    session_doc = {"username": "new-admin", "is_admin": True}
    with patch.object(Config, "SUBSONIC_USER", "old-admin"), patch(
        "Backend.web.router.get_effective_subsonic_creds", return_value=("new-admin", "pw")
    ), patch.object(
        MusicDB, "get_session", new_callable=AsyncMock, return_value=session_doc
    ) as get_session, patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, return_value=None
    ), patch.object(
        MusicDB, "is_session_valid", new_callable=AsyncMock, return_value=True
    ) as base_valid:
        assert await session_is_valid(request) is True

    # The stale Config check is bypassed only after the router verified both
    # the effective identity and the server-side session's admin flag.
    assert get_session.await_count >= 2
    assert base_valid.await_args.kwargs["expected_admin"] is None


@pytest.mark.asyncio
async def test_stale_config_admin_loses_docless_session_admin():
    request = _request(
        {"authenticated": True, "username": "old-admin", "is_admin": True, "session_id": "sid"}
    )
    with patch.object(Config, "SUBSONIC_USER", "old-admin"), patch(
        "Backend.web.router.get_effective_subsonic_creds", return_value=("new-admin", "pw")
    ), patch.object(
        MusicDB, "get_session", new_callable=AsyncMock, return_value={"is_admin": True}
    ), patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, return_value=None
    ), patch.object(
        MusicDB, "is_session_valid", new_callable=AsyncMock, return_value=True
    ) as base_valid:
        assert await session_is_valid(request) is False
    base_valid.assert_not_awaited()


def test_cors_origin_is_only_reflected_when_trusted():
    with patch.object(Config, "ALLOWED_ORIGINS", ["https://trusted.example"]):
        trusted = _request(headers=[(b"origin", b"https://trusted.example")])
        untrusted = _request(headers=[(b"origin", b"https://evil.example")])
        assert _allowed_cors_origin(trusted) == "https://trusted.example"
        assert _allowed_cors_origin(untrusted) is None


@pytest.mark.asyncio
async def test_stream_options_does_not_reflect_untrusted_origin():
    with patch.object(Config, "ALLOWED_ORIGINS", ["https://trusted.example"]):
        trusted = await options_stream_audio(
            _request(headers=[(b"origin", b"https://trusted.example")]), "track-1"
        )
        untrusted = await options_stream_audio(
            _request(headers=[(b"origin", b"https://evil.example")]), "track-1"
        )

    assert trusted.headers["access-control-allow-origin"] == "https://trusted.example"
    assert trusted.headers["access-control-allow-credentials"] == "true"
    assert "access-control-allow-origin" not in untrusted.headers
    assert untrusted.headers.get("access-control-allow-credentials") != "true"


def test_csrf_token_is_required_for_cookie_authenticated_api_writes():
    client = TestClient(app)
    client.get("/definitely-not-a-real-page")
    token = client.cookies.get("tgmusic_csrf")
    assert token

    client.cookies.set("session", "dummy-session")
    missing = client.post("/api/tracks")
    assert missing.status_code == 403
    assert missing.json()["detail"] == "CSRF token missing or invalid"

    # A valid CSRF header clears the middleware check; routing then rejects the
    # unsupported method with 405 (not a middleware 403).
    supplied = client.post("/api/tracks", headers={"X-CSRF-Token": token})
    assert supplied.status_code == 405


@pytest.mark.asyncio
async def test_create_token_rejects_invalid_numbers_without_db_write():
    with patch.object(MusicDB, "create_api_token", new_callable=AsyncMock) as create:
        with pytest.raises(HTTPException) as bad_expiry:
            await api_create_token(_json_request({"name": "x", "expires_days": "abc"}))
        with pytest.raises(HTTPException) as bad_quota:
            await api_create_token(_json_request({"name": "x", "daily_limit_gb": "abc"}))

    assert bad_expiry.value.status_code == 400
    assert bad_quota.value.status_code == 400
    create.assert_not_called()


@pytest.mark.asyncio
async def test_settings_post_returns_same_redacted_shape_as_get():
    stored = {
        "subsonic_user": "admin",
        "subsonic_pass": "super-secret",
        "auth_secret": "signing-key",
        "encryption_key": "master-key",
        "base_url": "https://music.example",
        "streaming_chunk_size_kb": 256,
        "prefetch_chunks": 3,
        "multi_tokens": ["token-a", "token-b"],
    }
    with patch.object(
        MusicDB, "get_settings", new_callable=AsyncMock, return_value=stored
    ), patch.object(
        MusicDB, "update_settings", new_callable=AsyncMock, return_value=stored
    ):
        get_settings = await api_get_settings()
        post_settings = await api_update_settings(
            _json_request({"base_url": "https://music.example"})
        )

    assert post_settings["status"] == "ok"
    assert post_settings["settings"] == get_settings
    assert set(post_settings["settings"]) == set(get_settings)
    assert post_settings["settings"]["multi_tokens"] == ["token-a", "token-b"]
    for secret in ("subsonic_pass", "auth_secret", "encryption_key"):
        assert secret not in post_settings["settings"]


@pytest.mark.asyncio
async def test_create_user_conflict_returns_409():
    with patch.object(
        MusicDB,
        "create_user",
        new_callable=AsyncMock,
        side_effect=ValueError("Username 'alice' already exists"),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await api_create_user(_json_request({"username": "alice", "password": "strong-password-123"}))

    assert exc_info.value.status_code == 409
    assert "already exists" in exc_info.value.detail


def test_error_context_hides_server_details_but_keeps_validation_details():
    assert "unexpected error" in _error_context(_request(), 500, "secret stack trace")[
        "error_message"
    ].lower()
    assert _error_context(_request(), 400, "Invalid expiration")["error_message"] == "Invalid expiration"


def _update_user_with(payload):
    import json

    scope = {
        "type": "http",
        "method": "PUT",
        "scheme": "http",
        "server": ("testserver", 80),
        "path": "/api/users/tester",
        "raw_path": b"/api/users/tester",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
        "session": {"authenticated": True, "username": "root", "session_id": "current"},
        "client": ("127.0.0.1", 1234),
    }
    request = Request(scope)
    request._body = json.dumps(payload).encode()
    return request


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [{"adminRole": False}, {"settingsRole": False}])
async def test_role_change_revokes_other_sessions(payload):
    before = {"username": "tester", "adminRole": True, "settingsRole": True}
    with patch.object(MusicDB, "get_user", new_callable=AsyncMock, return_value=before), patch.object(
        MusicDB, "update_user", new_callable=AsyncMock, return_value=True
    ), patch.object(
        MusicDB, "delete_user_sessions", new_callable=AsyncMock
    ) as delete_sessions, patch.object(
        MusicDB, "revoke_admin_tokens", new_callable=AsyncMock
    ) as revoke_tokens, patch("Backend.web.router.cache_user"):
        response = await api_update_user("tester", _update_user_with(payload))

    assert response["status"] == "ok"
    delete_sessions.assert_awaited_once_with("tester", except_session_id="current")
    if payload == {"adminRole": False}:
        revoke_tokens.assert_awaited_once_with("tester")
    else:
        revoke_tokens.assert_not_awaited()


@pytest.mark.asyncio
async def test_unrelated_user_update_keeps_sessions():
    before = {"username": "tester", "adminRole": True, "settingsRole": True}
    with patch.object(MusicDB, "get_user", new_callable=AsyncMock, return_value=before), patch.object(
        MusicDB, "update_user", new_callable=AsyncMock, return_value=True
    ), patch.object(
        MusicDB, "delete_user_sessions", new_callable=AsyncMock
    ) as delete_sessions, patch("Backend.web.router.cache_user"):
        await api_update_user("tester", _update_user_with({"email": "new@example.test"}))

    delete_sessions.assert_not_called()


@pytest.mark.asyncio
async def test_profile_password_change_deactivates_api_tokens():
    request = _json_request(
        {
            "current_password": "old-password",
            "new_password": "new-password",
            "confirm_password": "new-password",
        }
    )
    request.session.update({"authenticated": True, "username": "tester", "session_id": "sid"})
    user_doc = {"username": "tester", "password_hash": hash_password("old-password")}
    with patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, return_value=user_doc
    ), patch.object(MusicDB, "set_user_password", new_callable=AsyncMock) as set_password, patch.object(
        MusicDB, "delete_user_sessions", new_callable=AsyncMock
    ) as delete_sessions, patch.object(
        MusicDB, "deactivate_tokens_for_username", new_callable=AsyncMock
    ) as deactivate, patch("Backend.web.router.cache_user"):
        result = await api_change_profile_password(request)

    assert result["status"] == "ok"
    set_password.assert_awaited_once()
    delete_sessions.assert_awaited_once()
    deactivate.assert_awaited_once_with("tester")


def _profile_password_request(password="new-password", confirm=None):
    request = _json_request(
        {
            "current_password": "old-password",
            "new_password": password,
            "confirm_password": confirm or password,
        }
    )
    request.session.update({"authenticated": True, "username": "tester", "session_id": "sid"})
    return request


@pytest.mark.asyncio
async def test_profile_password_change_revokes_before_writing_password():
    events = []
    user_doc = {"username": "tester", "password_hash": hash_password("old-password")}

    async def deactivate(username):
        events.append(f"tokens:{username}")

    async def delete_sessions(username, *, except_session_id):
        events.append(f"sessions:{username}:{except_session_id}")

    async def set_password(*args, **kwargs):
        events.append("password")

    with patch.object(MusicDB, "get_user", new_callable=AsyncMock, return_value=user_doc), patch.object(
        MusicDB, "deactivate_tokens_for_username", side_effect=deactivate
    ), patch.object(
        MusicDB, "delete_user_sessions", side_effect=delete_sessions
    ), patch.object(
        MusicDB, "set_user_password", side_effect=set_password
    ), patch("Backend.web.router.cache_user"):
        result = await api_change_profile_password(_profile_password_request())

    assert result["status"] == "ok"
    assert events == ["tokens:tester", "sessions:tester:sid", "password"]


@pytest.mark.asyncio
async def test_profile_password_change_aborts_when_deactivation_fails():
    with patch.object(
        MusicDB, "get_user", new_callable=AsyncMock,
        return_value={"password_hash": hash_password("old-password")},
    ), patch.object(
        MusicDB, "deactivate_tokens_for_username", new_callable=AsyncMock,
        side_effect=RuntimeError("db unavailable"),
    ), patch.object(
        MusicDB, "delete_user_sessions", new_callable=AsyncMock
    ) as delete_sessions, patch.object(
        MusicDB, "set_user_password", new_callable=AsyncMock
    ) as set_password:
        with pytest.raises(HTTPException) as exc_info:
            await api_change_profile_password(_profile_password_request())

    assert exc_info.value.status_code == 500
    assert "tokens" in exc_info.value.detail
    assert "not changed" in exc_info.value.detail
    set_password.assert_not_awaited()
    delete_sessions.assert_not_awaited()


@pytest.mark.asyncio
async def test_profile_password_write_failure_reports_revoked_tokens():
    with patch.object(
        MusicDB, "get_user", new_callable=AsyncMock,
        return_value={"password_hash": hash_password("old-password")},
    ), patch.object(
        MusicDB, "deactivate_tokens_for_username", new_callable=AsyncMock
    ) as deactivate, patch.object(
        MusicDB, "delete_user_sessions", new_callable=AsyncMock
    ) as delete_sessions, patch.object(
        MusicDB, "set_user_password", new_callable=AsyncMock,
        side_effect=RuntimeError("write failed"),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await api_change_profile_password(_profile_password_request())

    assert exc_info.value.status_code == 500
    assert "revoked" in exc_info.value.detail
    deactivate.assert_awaited_once_with("tester")
    delete_sessions.assert_awaited_once()


@pytest.mark.asyncio
async def test_profile_unchanged_password_keeps_api_tokens():
    request = _json_request(
        {
            "current_password": "same-password",
            "new_password": "same-password",
            "confirm_password": "same-password",
        }
    )
    request.session.update({"authenticated": True, "username": "tester"})
    with patch.object(MusicDB, "get_user", new_callable=AsyncMock, return_value={}), patch.object(
        MusicDB, "deactivate_tokens_for_username", new_callable=AsyncMock
    ) as deactivate:
        with pytest.raises(HTTPException) as exc_info:
            await api_change_profile_password(request)

    assert exc_info.value.status_code == 400
    deactivate.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "expect_deactivation"),
    [
        ({"password": "new-password"}, True),
        ({"password": ""}, False),
        ({"password": "same-password"}, False),
    ],
)
async def test_admin_password_reset_deactivates_tokens_only_on_change(
    payload, expect_deactivation
):
    before = {
        "username": "tester",
        "password_hash": hash_password("same-password"),
    }
    with patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, return_value=before
    ), patch.object(MusicDB, "update_user", new_callable=AsyncMock, return_value=True), patch.object(
        MusicDB, "delete_user_sessions", new_callable=AsyncMock
    ), patch.object(
        MusicDB, "deactivate_tokens_for_username", new_callable=AsyncMock
    ) as deactivate, patch("Backend.web.router.cache_user"):
        await api_update_user("tester", _update_user_with(payload))

    if expect_deactivation:
        deactivate.assert_awaited_once_with("tester")
    else:
        deactivate.assert_not_awaited()


@pytest.mark.asyncio
async def test_admin_demotion_creates_passwordless_doc_for_env_only_account():
    with patch.object(MusicDB, "get_user", new_callable=AsyncMock, return_value=None), patch.object(
        MusicDB, "update_user", new_callable=AsyncMock, return_value=False
    ) as update_user, patch.object(
        MusicDB, "ensure_local_user_document", new_callable=AsyncMock, return_value=True
    ) as ensure, patch.object(
        MusicDB, "delete_user_sessions", new_callable=AsyncMock
    ) as delete_sessions, patch.object(
        MusicDB, "revoke_admin_tokens", new_callable=AsyncMock
    ) as revoke, patch("Backend.web.router.cache_user"):
        response = await api_update_user("Env-Admin", _update_user_with({"adminRole": False}))

    assert response["status"] == "ok"
    ensure.assert_awaited_once_with(
        "Env-Admin", {"adminRole": False, "username": "Env-Admin"}
    )
    # No password was requested, so no second write (and no invented password).
    assert update_user.await_count == 1
    delete_sessions.assert_awaited_once_with("Env-Admin", except_session_id="current")
    revoke.assert_awaited_once_with("Env-Admin")


@pytest.mark.asyncio
async def test_admin_password_reset_revokes_before_writing_password():
    events = []
    before = {"username": "tester", "password_hash": hash_password("old-password")}

    async def deactivate(username):
        events.append(f"tokens:{username}")

    async def delete_sessions(username, *, except_session_id):
        events.append(f"sessions:{username}")

    async def update_user(username, payload):
        events.append(f"password:{payload['password']}")
        return True

    with patch.object(MusicDB, "get_user", new_callable=AsyncMock, return_value=before), patch.object(
        MusicDB, "deactivate_tokens_for_username", side_effect=deactivate
    ), patch.object(
        MusicDB, "delete_user_sessions", side_effect=delete_sessions
    ), patch.object(
        MusicDB, "update_user", side_effect=update_user
    ), patch("Backend.web.router.cache_user"):
        response = await api_update_user("tester", _update_user_with({"password": "new-password"}))

    assert response["status"] == "ok"
    assert events == ["tokens:tester", "sessions:tester", "password:new-password"]


@pytest.mark.asyncio
async def test_admin_password_reset_aborts_when_deactivation_fails():
    before = {"username": "tester", "password_hash": hash_password("old-password")}
    with patch.object(MusicDB, "get_user", new_callable=AsyncMock, return_value=before), patch.object(
        MusicDB, "deactivate_tokens_for_username", new_callable=AsyncMock,
        side_effect=RuntimeError("db unavailable"),
    ), patch.object(
        MusicDB, "update_user", new_callable=AsyncMock
    ) as update_user, patch.object(
        MusicDB, "delete_user_sessions", new_callable=AsyncMock
    ) as delete_sessions:
        with pytest.raises(HTTPException) as exc_info:
            await api_update_user("tester", _update_user_with({"password": "new-password"}))

    assert exc_info.value.status_code == 500
    assert "tokens" in exc_info.value.detail
    assert "not changed" in exc_info.value.detail
    update_user.assert_not_awaited()
    delete_sessions.assert_not_awaited()


@pytest.mark.asyncio
async def test_admin_password_write_failure_reports_revoked_tokens():
    before = {"username": "tester", "password_hash": hash_password("old-password")}
    with patch.object(MusicDB, "get_user", new_callable=AsyncMock, return_value=before), patch.object(
        MusicDB, "deactivate_tokens_for_username", new_callable=AsyncMock
    ) as deactivate, patch.object(
        MusicDB, "delete_user_sessions", new_callable=AsyncMock
    ), patch.object(
        MusicDB, "update_user", new_callable=AsyncMock, side_effect=RuntimeError("write failed")
    ):
        with pytest.raises(HTTPException) as exc_info:
            await api_update_user("tester", _update_user_with({"password": "new-password"}))

    assert exc_info.value.status_code == 500
    assert "revoked" in exc_info.value.detail
    deactivate.assert_awaited_once_with("tester")


@pytest.mark.asyncio
async def test_docless_demotion_with_password_stores_password_after_ensure():
    events = []
    payload = {"adminRole": False, "password": "new-password"}

    async def update_user(username, data):
        events.append("update")
        return len([e for e in events if e == "update"]) > 1

    async def deactivate(username):
        events.append(f"tokens:{username}")

    async def delete_sessions(username, *, except_session_id):
        events.append("sessions")

    async def revoke_admin(username):
        events.append("admin-tokens")

    with patch.object(MusicDB, "get_user", new_callable=AsyncMock, return_value=None), patch.object(
        MusicDB, "update_user", side_effect=update_user
    ) as update, patch.object(
        MusicDB, "ensure_local_user_document", new_callable=AsyncMock, return_value=True
    ) as ensure, patch.object(
        MusicDB, "deactivate_tokens_for_username", side_effect=deactivate
    ), patch.object(
        MusicDB, "delete_user_sessions", side_effect=delete_sessions
    ), patch.object(
        MusicDB, "revoke_admin_tokens", side_effect=revoke_admin
    ), patch("Backend.web.router.cache_user"):
        response = await api_update_user("Env-Admin", _update_user_with(payload))

    assert response["status"] == "ok"
    ensure.assert_awaited_once_with("Env-Admin", {"adminRole": False, "username": "Env-Admin"})
    assert update.await_count == 2
    assert update.await_args_list[1].args[1]["password"] == "new-password"
    assert update.await_args_list[1].args[1]["adminRole"] is False
    assert events == ["update", "tokens:Env-Admin", "sessions", "admin-tokens", "update"]


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [{"email": "new@example.test"}, {"adminRole": True}])
async def test_unknown_user_update_still_404_without_demotion(payload):
    with patch.object(MusicDB, "get_user", new_callable=AsyncMock, return_value=None), patch.object(
        MusicDB, "update_user", new_callable=AsyncMock, return_value=False
    ), patch.object(
        MusicDB, "ensure_local_user_document", new_callable=AsyncMock, return_value=True
    ) as ensure, patch.object(
        MusicDB, "revoke_admin_tokens", new_callable=AsyncMock
    ) as revoke:
        with pytest.raises(HTTPException) as exc_info:
            await api_update_user("nobody", _update_user_with(payload))

    assert exc_info.value.status_code == 404
    ensure.assert_not_awaited()
    revoke.assert_not_awaited()


@pytest.mark.asyncio
async def test_demoted_admin_cookie_cannot_pass_require_admin():
    session = {
        "session_id": "sid",
        "username": "admin",
        "is_admin": True,
        "expires_at": time.time() + 600,
        "last_seen": time.time(),
    }
    request = _request(
        {"authenticated": True, "username": "admin", "is_admin": True, "session_id": "sid"}
    )
    with patch.object(MusicDB, "get_session", new_callable=AsyncMock, return_value=session), patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, return_value={"adminRole": False}
    ):
        assert await is_admin_request(request) is False
        with pytest.raises(HTTPException) as exc_info:
            await require_admin(request)
    assert exc_info.value.status_code == 403


async def _stream_request(method="GET"):
    scope = {
        "type": "http",
        "method": method,
        "scheme": "http",
        "server": ("testserver", 80),
        "path": "/api/stream/track-1",
        "raw_path": b"/api/stream/track-1",
        "query_string": b"",
        "headers": [],
        "session": {},
        "client": ("127.0.0.1", 1234),
        "state": {"token": {"username": "tester"}, "token_value": "tok"},
    }
    return Request(scope)


@pytest.mark.asyncio
async def test_token_stream_reserves_quota_and_charges_only_excess():
    async def chunks(**_kwargs):
        yield b"ab"
        yield b"cd"

    fake_streamer = MagicMock()
    fake_streamer.stream_range = MagicMock(return_value=chunks())

    with patch.object(bot, "streamer", fake_streamer, create=True), patch.object(
        MusicDB,
        "get_track",
        new_callable=AsyncMock,
        return_value={
            "id": "track-1",
            "channel_id": 1,
            "message_id": 2,
            "size": 100,
            "file_name": "song.mp3",
        },
    ), patch.object(
        MusicDB, "check_and_reserve_token_quota", new_callable=AsyncMock, return_value=(True, "")
    ) as reserve, patch.object(
        MusicDB, "record_token_usage", new_callable=AsyncMock
    ) as record, patch(
        "Backend.web.router.StreamMonitor.create_stream_session", return_value="stream-id"
    ):
        response = await api_stream_audio(await _stream_request(), "track-1", range_header=None)
        body = b"".join([chunk async for chunk in response.body_iterator])
    settled_at = time.time()

    assert body == b"abcd"
    reserve.assert_awaited_once_with("tok", 100)
    _assert_usage_recorded(record, "tok", 4, 100, before=settled_at)


@pytest.mark.asyncio
async def test_unknown_track_size_uses_conservative_reservation():
    async def chunks(**_kwargs):
        yield b"x"

    fake_streamer = MagicMock()
    fake_streamer.stream_range = MagicMock(return_value=chunks())

    with patch.object(bot, "streamer", fake_streamer, create=True), patch.object(
        MusicDB,
        "get_track",
        new_callable=AsyncMock,
        return_value={"id": "track-1", "channel_id": 1, "message_id": 2, "size": 0},
    ), patch.object(
        MusicDB, "check_and_reserve_token_quota", new_callable=AsyncMock, return_value=(True, "")
    ) as reserve, patch.object(
        MusicDB, "record_token_usage", new_callable=AsyncMock
    ) as record, patch(
        "Backend.web.router.StreamMonitor.create_stream_session", return_value="stream-id"
    ):
        response = await api_stream_audio(await _stream_request(), "track-1", range_header=None)
        assert b"".join([chunk async for chunk in response.body_iterator]) == b"x"
    settled_at = time.time()

    reserve.assert_awaited_once_with("tok", UNKNOWN_STREAM_RESERVE_BYTES)
    _assert_usage_recorded(record, "tok", 1, UNKNOWN_STREAM_RESERVE_BYTES, before=settled_at)


@pytest.mark.asyncio
async def test_exhausted_quota_blocks_stream_before_it_starts():
    fake_streamer = MagicMock()
    with patch.object(bot, "streamer", fake_streamer, create=True), patch.object(
        MusicDB,
        "get_track",
        new_callable=AsyncMock,
        return_value={"id": "track-1", "channel_id": 1, "message_id": 2, "size": 100},
    ), patch.object(
        MusicDB,
        "check_and_reserve_token_quota",
        new_callable=AsyncMock,
        return_value=(False, "daily_limit_exceeded"),
    ), patch(
        "Backend.web.router.StreamMonitor.create_stream_session", return_value="stream-id"
    ) as create_stream:
        with pytest.raises(HTTPException) as exc_info:
            await api_stream_audio(await _stream_request(), "track-1", range_header=None)

    assert exc_info.value.status_code == 429
    fake_streamer.stream_range.assert_not_called()
    create_stream.assert_not_called()


@pytest.mark.asyncio
async def test_missing_stream_engine_does_not_reserve_quota():
    with patch.object(bot, "streamer", None, create=True), patch.object(
        MusicDB, "get_track", new_callable=AsyncMock
    ) as get_track, patch.object(
        MusicDB, "check_and_reserve_token_quota", new_callable=AsyncMock
    ) as reserve:
        with pytest.raises(HTTPException) as exc_info:
            await api_stream_audio(await _stream_request(), "track-1", range_header=None)

    assert exc_info.value.status_code == 503
    get_track.assert_not_awaited()
    reserve.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_track_does_not_reserve_quota():
    fake_streamer = MagicMock()
    with patch.object(bot, "streamer", fake_streamer, create=True), patch.object(
        MusicDB, "get_track", new_callable=AsyncMock, return_value=None
    ), patch.object(
        MusicDB, "check_and_reserve_token_quota", new_callable=AsyncMock
    ) as reserve:
        with pytest.raises(HTTPException) as exc_info:
            await api_stream_audio(await _stream_request(), "track-1", range_header=None)

    assert exc_info.value.status_code == 404
    reserve.assert_not_awaited()
    fake_streamer.stream_range.assert_not_called()


@pytest.mark.asyncio
async def test_head_and_options_stream_never_reserve_quota():
    head_session = _request(
        {"authenticated": True, "username": "alice", "is_admin": False, "session_id": "sid"},
        method="HEAD",
        path="/api/stream/track-1",
    )
    track = {"id": "track-1", "channel_id": 1, "message_id": 2, "size": 100}
    with patch.object(
        MusicDB, "is_session_valid", new_callable=AsyncMock, return_value=True
    ), patch.object(
        MusicDB, "get_session", new_callable=AsyncMock, return_value={"auth_token": "tok"}
    ), patch.object(
        MusicDB,
        "verify_token_access",
        new_callable=AsyncMock,
        return_value={"valid": True, "token": {"username": "alice"}},
    ), patch.object(
        MusicDB, "check_and_reserve_token_quota", new_callable=AsyncMock
    ) as reserve, patch.object(
        bot, "streamer", MagicMock(), create=True
    ), patch.object(
        MusicDB, "get_track", new_callable=AsyncMock, return_value=track
    ):
        assert await require_stream_access(head_session) is True
        head_response = await api_stream_audio(
            await _stream_request("HEAD"), "track-1", range_header=None
        )
        options_response = await options_stream_audio(
            await _stream_request("OPTIONS"), "track-1"
        )

    assert head_response.status_code == 200
    assert options_response.status_code == 200
    reserve.assert_not_awaited()


def test_csrf_protects_login_and_logout_and_nosniff_is_global():
    client = TestClient(app, follow_redirects=False)
    login_page = client.get("/login")
    assert login_page.headers["x-content-type-options"] == "nosniff"
    token = client.cookies.get("tgmusic_csrf")
    assert token

    form = {"username": "tester", "password": "wrong"}
    with patch.object(MusicDB, "get_user", new_callable=AsyncMock, return_value=None), patch.object(
        MusicDB, "authenticate_user", new_callable=AsyncMock, return_value=(None, False)
    ), patch("Backend.web.router.get_effective_subsonic_creds", return_value=("admin", "env")), patch(
        "Backend.web.router.is_ip_rate_limited", return_value=False
    ), patch.object(MusicDB, "get_api_token", new_callable=AsyncMock, return_value=None), patch(
        "Backend.web.router.record_auth_failure"
    ):
        rejected = client.post("/login", data=form)
        accepted = client.post("/login", data=form, headers={"X-CSRF-Token": token})

    assert rejected.status_code == 403
    assert rejected.json()["detail"] == "CSRF token missing or invalid"
    assert rejected.headers["x-content-type-options"] == "nosniff"
    # The CSRF check passed; the bad credentials produce the login form (401).
    assert accepted.status_code == 401

    client.cookies.set("session", "dummy-session")
    logout_denied = client.post("/logout")
    assert logout_denied.status_code == 403
    assert logout_denied.headers["x-content-type-options"] == "nosniff"

    with patch.object(MusicDB, "delete_session", new_callable=AsyncMock) as delete_session:
        logout_allowed = client.post("/logout", headers={"X-CSRF-Token": token})
        assert logout_allowed.status_code == 302
        delete_session.assert_awaited_once_with("")

        get_logout = client.get("/logout", headers={"X-CSRF-Token": token})
        assert get_logout.status_code == 302
        delete_session.assert_awaited_once()


def test_secure_cookie_flags_follow_https_request_and_base_url():
    # TestClient must use an HTTPS base URL: a Secure CSRF cookie is not sent
    # over plain HTTP, and POST /login now always requires the double-submit.
    client = TestClient(app, follow_redirects=False, base_url="https://music.example")
    with patch.object(Config, "BASE_URL", "https://music.example"):
        page = client.get("/login")
        assert "Secure" in page.headers["set-cookie"]
        csrf_token = client.cookies.get("tgmusic_csrf")
        user = {"username": "admin", "adminRole": True}
        with patch.object(MusicDB, "get_user", new_callable=AsyncMock, return_value=user), patch.object(
            MusicDB, "authenticate_user", new_callable=AsyncMock, return_value=(user, False)
        ), patch.object(
            MusicDB, "create_session", new_callable=AsyncMock, return_value={"session_id": "sid"}
        ), patch("Backend.web.router.get_effective_subsonic_creds", return_value=("admin", "env")), patch(
            "Backend.web.router.record_auth_success"
        ), patch("Backend.web.router.cache_user"):
            response = client.post(
                "/login",
                data={"username": "admin", "password": "pw"},
                headers={"X-CSRF-Token": csrf_token},
            )

        cookies = response.headers.get_list("set-cookie")
        assert any(cookie.startswith("session=") and "Secure" in cookie for cookie in cookies)

    # A trusted proxy may assert HTTPS via X-Forwarded-Proto; untrusted peers
    # must not be able to force Secure cookies on an HTTP deployment.
    proxy_client = TestClient(app, follow_redirects=False, client=("10.0.0.5", 1234))
    with patch.object(Config, "BASE_URL", "http://localhost"), patch.object(
        Config, "TRUSTED_PROXY_IPS", {"10.0.0.5"}
    ):
        trusted = proxy_client.get("/login", headers={"X-Forwarded-Proto": "https"})
        assert "Secure" in trusted.headers["set-cookie"]

    untrusted_client = TestClient(app, follow_redirects=False, client=("10.0.0.6", 1234))
    with patch.object(Config, "BASE_URL", "http://localhost"), patch.object(
        Config, "TRUSTED_PROXY_IPS", {"10.0.0.5"}
    ):
        untrusted = untrusted_client.get("/login", headers={"X-Forwarded-Proto": "https"})
        assert "Secure" not in untrusted.headers["set-cookie"]


def _post_native_login(client, form, headers=None):
    """Submit the native form with DB/auth side effects stubbed out."""
    with patch.object(MusicDB, "get_user", new_callable=AsyncMock, return_value=None), patch.object(
        MusicDB, "authenticate_user", new_callable=AsyncMock, return_value=(None, False)
    ), patch("Backend.web.router.get_effective_subsonic_creds", return_value=("admin", "env")), patch(
        "Backend.web.router.is_ip_rate_limited", return_value=False
    ), patch.object(MusicDB, "get_api_token", new_callable=AsyncMock, return_value=None), patch(
        "Backend.web.router.record_auth_failure"
    ):
        return client.post("/login", data=form, headers=headers)


def test_native_login_form_csrf_field_is_accepted_and_body_is_replayed():
    client = TestClient(app, follow_redirects=False)
    client.get("/login")
    token = client.cookies.get("tgmusic_csrf")
    assert token

    response = _post_native_login(
        client,
        {"username": "tester", "password": "wrong", "csrf_token": token},
    )

    # 401 (not 403 or 422) proves both the CSRF check passed and the buffered
    # form body still reached FastAPI's Form(...) parameters downstream.
    assert response.status_code == 401
    assert "Invalid username or password" in response.text


@pytest.mark.parametrize("csrf_field", [None, "attacker-token"])
def test_native_login_form_rejects_wrong_or_missing_csrf_field(csrf_field):
    client = TestClient(app, follow_redirects=False)
    client.get("/login")
    assert client.cookies.get("tgmusic_csrf")

    form = {"username": "tester", "password": "wrong"}
    if csrf_field is not None:
        form["csrf_token"] = csrf_field

    response = _post_native_login(client, form)
    assert response.status_code == 403
    assert response.json()["detail"] == "CSRF token missing or invalid"


def test_cross_site_login_post_cannot_use_a_form_field_it_cannot_read():
    victim = TestClient(app, follow_redirects=False)
    victim.get("/login")
    token = victim.cookies.get("tgmusic_csrf")
    assert token

    # The attacker's page can trigger this POST with the victim's cookie but
    # cannot read the cookie value to populate a matching hidden field.
    response = _post_native_login(
        victim,
        {"username": "tester", "password": "wrong"},
        headers={"Origin": "https://evil.example"},
    )
    assert response.status_code == 403

    # The form fallback must not weaken /logout or API writes.
    victim.cookies.set("session", "dummy-session")
    logout = victim.post("/logout", data={"csrf_token": token})
    assert logout.status_code == 403
    api_write = victim.post("/api/tracks", data={"csrf_token": token})
    assert api_write.status_code == 403


def test_first_login_get_plants_hidden_csrf_token_and_post_uses_it():
    """The hidden field must be populated on the very first GET /login."""
    client = TestClient(app, follow_redirects=False)
    page = client.get("/login")
    token = client.cookies.get("tgmusic_csrf")
    assert token
    match = re.search(r'name="csrf_token" value="([^"]+)"', page.text)
    assert match is not None
    assert match.group(1) == token

    admin = {"username": "admin", "adminRole": True}
    with patch.object(MusicDB, "get_user", new_callable=AsyncMock, return_value=admin), patch.object(
        MusicDB, "authenticate_user", new_callable=AsyncMock, return_value=(admin, False)
    ), patch.object(
        MusicDB, "create_session", new_callable=AsyncMock, return_value={"session_id": "sid"}
    ) as create_session, patch(
        "Backend.web.router.get_effective_subsonic_creds", return_value=("admin", "env")
    ), patch(
        "Backend.web.router.record_auth_success"
    ), patch(
        "Backend.web.router.cache_user"
    ):
        response = client.post(
            "/login",
            data={"username": "admin", "password": "pw", "csrf_token": match.group(1)},
        )

    assert response.status_code == 302
    assert response.headers["location"] == "/"
    create_session.assert_awaited_once()
    assert create_session.await_args.kwargs["auth_token"] == ""


def test_cross_site_login_post_without_csrf_token_is_rejected():
    """No GET means no CSRF cookie; a direct POST must not log anyone in."""
    client = TestClient(app, follow_redirects=False)
    assert client.cookies.get("tgmusic_csrf") is None
    admin = {"username": "admin", "adminRole": True}
    with patch.object(MusicDB, "get_user", new_callable=AsyncMock, return_value=admin), patch.object(
        MusicDB, "authenticate_user", new_callable=AsyncMock, return_value=(admin, False)
    ), patch.object(
        MusicDB, "create_session", new_callable=AsyncMock, return_value={"session_id": "sid"}
    ) as create_session, patch(
        "Backend.web.router.get_effective_subsonic_creds", return_value=("admin", "env")
    ), patch(
        "Backend.web.router.record_auth_success"
    ), patch(
        "Backend.web.router.cache_user"
    ):
        response = client.post(
            "/login",
            data={"username": "admin", "password": "pw"},
            headers={"Origin": "https://evil.example"},
        )

    assert response.status_code == 403
    assert response.json()["detail"] == "CSRF token missing or invalid"
    create_session.assert_not_awaited()


def test_login_post_without_cookie_rejects_before_reading_body():
    client = TestClient(app, follow_redirects=False)
    assert client.cookies.get("tgmusic_csrf") is None
    with patch("starlette.requests.Request.body", new_callable=AsyncMock) as body, patch(
        "starlette.requests.Request.form", new_callable=AsyncMock
    ) as form:
        response = client.post("/login", data={"username": "admin", "password": "pw"})

    assert response.status_code == 403
    assert response.json()["detail"] == "CSRF token missing or invalid"
    body.assert_not_awaited()
    form.assert_not_awaited()


def test_oversized_login_form_is_rejected_413_before_parsing():
    client = TestClient(app, follow_redirects=False)
    client.get("/login")
    token = client.cookies.get("tgmusic_csrf")
    assert token

    with patch("starlette.requests.Request.form", new_callable=AsyncMock) as form, patch(
        "starlette.requests.Request.body", new_callable=AsyncMock
    ) as body:
        response = client.post(
            "/login",
            files={"blob": ("blob.bin", b"x" * (64 * 1024 + 1))},
            data={"username": "admin", "password": "pw", "csrf_token": token},
        )

    assert response.status_code == 413
    assert response.json()["detail"] == "Login form is too large"
    assert response.headers["x-content-type-options"] == "nosniff"
    body.assert_not_awaited()
    form.assert_not_awaited()


def test_valid_login_csrf_header_skips_form_fallback():
    client = TestClient(app, follow_redirects=False)
    client.get("/login")
    token = client.cookies.get("tgmusic_csrf")
    assert token

    with patch(
        "Backend.__main__._login_form_csrf_token", new_callable=AsyncMock
    ) as form_fallback:
        response = _post_native_login(
            client,
            {"username": "tester", "password": "wrong"},
            headers={"X-CSRF-Token": token},
        )

    assert response.status_code == 401
    form_fallback.assert_not_awaited()


def test_csrf_form_field_never_works_for_api_writes_or_logout():
    client = TestClient(app, follow_redirects=False)
    client.get("/login")
    token = client.cookies.get("tgmusic_csrf")
    assert token
    client.cookies.set("session", "dummy-session")

    assert client.post("/api/tracks", data={"csrf_token": token}).status_code == 403
    assert client.post("/logout", data={"csrf_token": token}).status_code == 403
    # Header double-submit is accepted by the middleware; routing then returns
    # 405 for the unsupported method rather than a middleware 403.
    assert client.post("/api/tracks", headers={"X-CSRF-Token": token}).status_code == 405


@pytest.mark.asyncio
async def test_start_web_session_persists_raw_token_for_revalidation():
    request = _request()
    with patch.object(
        MusicDB, "create_session", new_callable=AsyncMock, return_value={"session_id": "sid"}
    ) as create_session:
        await _start_web_session(
            request, "alice", is_admin_user=True, auth_method="token", auth_token="tok"
        )

    create_session.assert_awaited_once()
    assert create_session.await_args.kwargs["auth_token"] == "tok"
    assert request.session["session_id"] == "sid"


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["invalid_token", "expired", "daily_limit_exceeded"])
async def test_token_backed_session_rejects_invalid_tokens(reason):
    request = _request(
        {"authenticated": True, "username": "alice", "is_admin": False, "session_id": "sid"}
    )
    with patch.object(
        MusicDB, "get_session", new_callable=AsyncMock, return_value={"auth_token": "tok"}
    ), patch.object(
        MusicDB,
        "verify_token_access",
        new_callable=AsyncMock,
        return_value={"valid": False, "reason": reason},
    ), patch.object(
        MusicDB, "is_session_valid", new_callable=AsyncMock, return_value=True
    ) as base_valid:
        assert await session_is_valid(request) is False

    base_valid.assert_not_awaited()


@pytest.mark.asyncio
async def test_token_session_admin_flag_follows_token_not_cookie():
    request = _request(
        {"authenticated": True, "username": "alice", "is_admin": True, "session_id": "sid"}
    )
    with patch.object(
        MusicDB, "get_session", new_callable=AsyncMock, return_value={"auth_token": "tok"}
    ), patch.object(
        MusicDB,
        "verify_token_access",
        new_callable=AsyncMock,
        return_value={"valid": True, "token": {"username": "alice", "is_admin": False}},
    ), patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, return_value={"adminRole": True}
    ) as get_user, patch.object(
        MusicDB, "is_session_valid", new_callable=AsyncMock, return_value=True
    ) as base_valid:
        assert await session_is_valid(request) is True
    assert request.session["is_admin"] is False
    assert base_valid.await_args.kwargs["expected_admin"] is None
    get_user.assert_not_awaited()

    with patch.object(
        MusicDB, "get_session", new_callable=AsyncMock, return_value={"auth_token": "tok"}
    ), patch.object(
        MusicDB,
        "verify_token_access",
        new_callable=AsyncMock,
        return_value={"valid": True, "token": {"username": "ALICE", "is_admin": True}},
    ), patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, return_value={"adminRole": True}
    ) as get_user, patch.object(
        MusicDB, "is_session_valid", new_callable=AsyncMock, return_value=True
    ) as base_valid:
        assert await session_is_valid(request) is True
    assert request.session["is_admin"] is True
    assert base_valid.await_args.kwargs["expected_admin"] is True
    # Once for the token owner and once for the session identity.
    assert get_user.await_count == 2
    get_user.assert_awaited_with("alice")


@pytest.mark.asyncio
async def test_stale_admin_cookie_on_token_session_cannot_pass_admin():
    request = _request(
        {"authenticated": True, "username": "alice", "is_admin": True, "session_id": "sid"}
    )
    with patch.object(
        MusicDB, "get_session", new_callable=AsyncMock, return_value={"auth_token": "tok"}
    ), patch.object(
        MusicDB,
        "verify_token_access",
        new_callable=AsyncMock,
        return_value={"valid": True, "token": {"username": "alice", "is_admin": False}},
    ), patch.object(MusicDB, "is_session_valid", new_callable=AsyncMock, return_value=True):
        assert await is_admin_request(request) is False


@pytest.mark.asyncio
async def test_token_session_is_revalidated_without_early_reservation():
    request = _request(
        {"authenticated": True, "username": "alice", "is_admin": False, "session_id": "sid"},
        method="GET",
        path="/api/stream/track-1",
    )
    with patch.object(
        MusicDB, "is_session_valid", new_callable=AsyncMock, return_value=True
    ) as base_valid, patch.object(
        MusicDB, "get_session", new_callable=AsyncMock, return_value={"auth_token": "tok"}
    ), patch.object(
        MusicDB,
        "verify_token_access",
        new_callable=AsyncMock,
        return_value={"valid": True, "token": {"username": "alice"}},
    ), patch.object(
        MusicDB, "check_and_reserve_token_quota", new_callable=AsyncMock
    ) as reserve:
        assert await require_stream_access(request) is True

    base_valid.assert_awaited_once()
    reserve.assert_not_awaited()
    assert request.state.token_value == "tok"
    assert not hasattr(request.state, "token_reserved_bytes")


@pytest.mark.asyncio
async def test_token_session_quota_denial_happens_in_stream_route():
    request = _request(
        {"authenticated": True, "username": "alice", "is_admin": False, "session_id": "sid"},
        method="GET",
        path="/api/stream/track-1",
    )
    track = {"id": "track-1", "channel_id": 1, "message_id": 2, "size": 100}
    with patch.object(
        MusicDB, "is_session_valid", new_callable=AsyncMock, return_value=True
    ), patch.object(
        MusicDB, "get_session", new_callable=AsyncMock, return_value={"auth_token": "tok"}
    ), patch.object(
        MusicDB,
        "verify_token_access",
        new_callable=AsyncMock,
        return_value={"valid": True, "token": {"username": "alice"}},
    ), patch.object(
        MusicDB, "check_and_reserve_token_quota", new_callable=AsyncMock
    ) as dependency_reserve:
        assert await require_stream_access(request) is True

    dependency_reserve.assert_not_awaited()
    assert request.state.token_value == "tok"

    fake_streamer = MagicMock()
    with patch.object(bot, "streamer", fake_streamer, create=True), patch.object(
        MusicDB, "get_track", new_callable=AsyncMock, return_value=track
    ), patch.object(
        MusicDB,
        "check_and_reserve_token_quota",
        new_callable=AsyncMock,
        return_value=(False, "monthly_limit_exceeded"),
    ) as route_reserve, patch(
        "Backend.web.router.StreamMonitor.create_stream_session", return_value="stream-id"
    ) as create_stream:
        with pytest.raises(HTTPException) as exc_info:
            await api_stream_audio(request, "track-1", range_header=None)

    assert exc_info.value.status_code == 429
    route_reserve.assert_awaited_once_with("tok", 100)
    fake_streamer.stream_range.assert_not_called()
    create_stream.assert_not_called()


@pytest.mark.asyncio
async def test_stream_route_does_not_reserve_twice_for_session_token():
    async def chunks(**_kwargs):
        yield b"ok"

    fake_streamer = MagicMock()
    fake_streamer.stream_range = MagicMock(return_value=chunks())
    request = await _stream_request()
    request.state.token_reserved_bytes = UNKNOWN_STREAM_RESERVE_BYTES
    request.state.token_reserved_at = 123.5

    with patch.object(bot, "streamer", fake_streamer, create=True), patch.object(
        MusicDB,
        "get_track",
        new_callable=AsyncMock,
        return_value={
            "id": "track-1",
            "channel_id": 1,
            "message_id": 2,
            "size": 100,
            "file_name": "song.mp3",
        },
    ), patch.object(
        MusicDB, "check_and_reserve_token_quota", new_callable=AsyncMock
    ) as reserve, patch.object(
        MusicDB, "record_token_usage", new_callable=AsyncMock
    ) as record, patch(
        "Backend.web.router.StreamMonitor.create_stream_session", return_value="stream-id"
    ):
        response = await api_stream_audio(request, "track-1", range_header=None)
        body = b"".join([chunk async for chunk in response.body_iterator])

    assert body == b"ok"
    reserve.assert_not_awaited()
    record.assert_awaited_once()
    assert record.await_args.args == ("tok", 2)
    kwargs = record.await_args.kwargs
    assert re.fullmatch(r"[0-9a-f]{32}", kwargs.pop("settlement_id"))
    assert kwargs == {
        "reserved_bytes": UNKNOWN_STREAM_RESERVE_BYTES,
        "reserved_at": 123.5,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_point", ["monitor", "streamer", "response"])
async def test_setup_failure_after_reservation_settles_quota_once(failure_point):
    """A failed setup must not strand bytes reserved before the failure."""

    async def chunks(**_kwargs):
        yield b"never-sent"

    fake_streamer = MagicMock()
    stream_range = MagicMock(return_value=chunks())
    if failure_point == "streamer":
        stream_range = MagicMock(side_effect=RuntimeError("streamer down"))
    fake_streamer.stream_range = stream_range

    with patch.object(bot, "streamer", fake_streamer, create=True), patch.object(
        MusicDB,
        "get_track",
        new_callable=AsyncMock,
        return_value={
            "id": "track-1",
            "channel_id": 1,
            "message_id": 2,
            "size": 100,
            "file_name": "song.mp3",
        },
    ), patch.object(
        MusicDB,
        "check_and_reserve_token_quota",
        new_callable=AsyncMock,
        return_value=(True, ""),
    ) as reserve, patch.object(
        MusicDB, "record_token_usage", new_callable=AsyncMock
    ) as record, patch(
        "Backend.web.router.StreamMonitor.create_stream_session"
    ) as create_stream, patch(
        "Backend.web.router.StreamingResponse"
    ) as streaming_response:
        if failure_point == "monitor":
            create_stream.side_effect = RuntimeError("monitor down")
        else:
            create_stream.return_value = "stream-id"
        if failure_point == "response":
            streaming_response.side_effect = RuntimeError("response down")
        else:
            streaming_response.return_value = MagicMock()

        with pytest.raises(RuntimeError, match=f"{failure_point} down"):
            await api_stream_audio(await _stream_request(), "track-1", range_header=None)
    settled_at = time.time()

    reserve.assert_awaited_once_with("tok", 100)
    _assert_usage_recorded(record, "tok", 0, 100, before=settled_at)
    if failure_point == "monitor":
        stream_range.assert_not_called()


@pytest.mark.asyncio
async def test_transient_settlement_failure_retries_once_and_settles_once():
    """A retry must not double-charge a reservation that failed the first time."""

    async def chunks(**_kwargs):
        yield b"ab"
        yield b"cd"

    fake_streamer = MagicMock()
    fake_streamer.stream_range = MagicMock(return_value=chunks())

    with patch.object(bot, "streamer", fake_streamer, create=True), patch.object(
        MusicDB,
        "get_track",
        new_callable=AsyncMock,
        return_value={
            "id": "track-1",
            "channel_id": 1,
            "message_id": 2,
            "size": 100,
            "file_name": "song.mp3",
        },
    ), patch.object(
        MusicDB,
        "check_and_reserve_token_quota",
        new_callable=AsyncMock,
        return_value=(True, ""),
    ), patch.object(
        MusicDB,
        "record_token_usage",
        new_callable=AsyncMock,
        side_effect=[RuntimeError("db unavailable"), None],
    ) as record, patch(
        "Backend.web.router.StreamMonitor.create_stream_session", return_value="stream-id"
    ), patch("Backend.web.router.LOGGER.error") as error:
        response = await api_stream_audio(await _stream_request(), "track-1", range_header=None)
        body = b"".join([chunk async for chunk in response.body_iterator])
    settled_at = time.time()

    assert body == b"abcd"
    assert record.await_count == 2  # first attempt failed; only the retry settled
    assert record.await_args.args == ("tok", 4)
    assert record.await_args.kwargs["reserved_bytes"] == 100
    assert 0 < record.await_args.kwargs["reserved_at"] <= settled_at
    error.assert_not_called()


@pytest.mark.asyncio
async def test_ambiguous_settlement_retry_reuses_one_idempotency_key():
    """A commit that landed before the error must not be applied twice."""
    attempts = []
    applied = set()

    async def chunks(**_kwargs):
        yield b"ab"
        yield b"cd"

    raw_token = "RAW-SECRET-TOKEN-XYZ"

    async def record_usage(token, streamed, *, reserved_bytes, reserved_at, settlement_id):
        attempts.append(settlement_id)
        assert token == raw_token
        assert streamed == 4
        assert reserved_bytes == 100
        assert reserved_at > 0
        # The first attempt committed, then the acknowledgement was lost.
        applied.add(settlement_id)
        # The retry uses the same key; a dedupe-aware DB applies it only once
        # even though this acknowledgement is lost too.
        raise RuntimeError("ambiguous commit")

    fake_streamer = MagicMock()
    fake_streamer.stream_range = MagicMock(return_value=chunks())

    with patch.object(bot, "streamer", fake_streamer, create=True), patch.object(
        MusicDB,
        "get_track",
        new_callable=AsyncMock,
        return_value={
            "id": "track-1",
            "channel_id": 1,
            "message_id": 2,
            "size": 100,
            "file_name": "song.mp3",
        },
    ), patch.object(
        MusicDB,
        "check_and_reserve_token_quota",
        new_callable=AsyncMock,
        return_value=(True, ""),
    ), patch.object(
        MusicDB, "record_token_usage", side_effect=record_usage
    ), patch(
        "Backend.web.router.StreamMonitor.create_stream_session", return_value="stream-id"
    ), patch("Backend.web.router.LOGGER.error") as error:
        request = await _stream_request()
        request.state.token_value = raw_token
        response = await api_stream_audio(request, "track-1", range_header=None)
        assert b"".join([chunk async for chunk in response.body_iterator]) == b"abcd"

    assert len(attempts) == 2
    assert attempts[0] == attempts[1]
    assert re.fullmatch(r"[0-9a-f]{32}", attempts[0])
    assert applied == {attempts[0]}
    error.assert_called_once()
    # The raw token is a credential and must never reach the logs.
    assert raw_token not in error.call_args.args[0]


@pytest.mark.asyncio
async def test_settlement_db_error_does_not_break_completed_stream():
    """A transient accounting failure must not truncate a finished response."""

    async def chunks(**_kwargs):
        yield b"ab"
        yield b"cd"

    fake_streamer = MagicMock()
    fake_streamer.stream_range = MagicMock(return_value=chunks())

    with patch.object(bot, "streamer", fake_streamer, create=True), patch.object(
        MusicDB,
        "get_track",
        new_callable=AsyncMock,
        return_value={
            "id": "track-1",
            "channel_id": 1,
            "message_id": 2,
            "size": 100,
            "file_name": "song.mp3",
        },
    ), patch.object(
        MusicDB,
        "check_and_reserve_token_quota",
        new_callable=AsyncMock,
        return_value=(True, ""),
    ), patch.object(
        MusicDB,
        "record_token_usage",
        new_callable=AsyncMock,
        side_effect=RuntimeError("db unavailable"),
    ) as record, patch(
        "Backend.web.router.StreamMonitor.create_stream_session", return_value="stream-id"
    ), patch("Backend.web.router.LOGGER.error") as error:
        response = await api_stream_audio(await _stream_request(), "track-1", range_header=None)
        body = b"".join([chunk async for chunk in response.body_iterator])

    assert response.status_code == 200
    assert body == b"abcd"
    assert record.await_count == 2
    assert record.await_args.args == ("tok", 4)
    error.assert_called_once()
    message = error.call_args.args[0]
    assert "Failed to settle stream token quota after retry" in message
    assert "token_owner=tester" in message
    assert "streamed_bytes=4" in message


@pytest.mark.asyncio
async def test_setup_failure_keeps_original_error_when_settlement_fails():
    """Settlement logging must not mask the setup exception it was called for."""
    with patch.object(bot, "streamer", MagicMock(), create=True), patch.object(
        MusicDB,
        "get_track",
        new_callable=AsyncMock,
        return_value={"id": "track-1", "channel_id": 1, "message_id": 2, "size": 100},
    ), patch.object(
        MusicDB,
        "check_and_reserve_token_quota",
        new_callable=AsyncMock,
        return_value=(True, ""),
    ), patch.object(
        MusicDB,
        "record_token_usage",
        new_callable=AsyncMock,
        side_effect=RuntimeError("db unavailable"),
    ) as record, patch(
        "Backend.web.router.StreamMonitor.create_stream_session",
        side_effect=RuntimeError("monitor down"),
    ), patch("Backend.web.router.LOGGER.error") as error:
        with pytest.raises(RuntimeError, match="monitor down"):
            await api_stream_audio(await _stream_request(), "track-1", range_header=None)

    assert record.await_count == 2
    assert record.await_args.args == ("tok", 0)
    error.assert_called_once()
    assert "token_owner=tester" in error.call_args.args[0]


def test_subsonic_validator_is_imported_directly():
    """No optional fallback may hide a missing startup validator."""
    assert (
        main_module.validate_effective_subsonic_credentials
        is subsonic_auth.validate_effective_subsonic_credentials
    )
    assert inspect.iscoroutinefunction(main_module.validate_effective_subsonic_credentials)


@pytest.mark.asyncio
async def test_run_startup_security_checks_calls_both_validators():
    with patch.object(Config, "validate_runtime_security") as validate_config, patch(
        "Backend.__main__.validate_effective_subsonic_credentials",
        new_callable=AsyncMock,
    ) as validate_subsonic:
        await run_startup_security_checks()

    validate_config.assert_called_once_with()
    validate_subsonic.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_startup_validator_failure_is_not_swallowed():
    with patch.object(Config, "validate_runtime_security"), patch(
        "Backend.__main__.validate_effective_subsonic_credentials",
        new_callable=AsyncMock,
        side_effect=RuntimeError("weak stored credentials"),
    ):
        with pytest.raises(RuntimeError, match="weak stored credentials"):
            await run_startup_security_checks()


@pytest.mark.asyncio
async def test_main_runs_security_checks_after_db_init():
    calls = []

    async def fake_init_db():
        calls.append("db")

    async def fake_checks():
        calls.append("checks")

    async def fake_services():
        calls.append("services")

    with patch("Backend.__main__.init_db", new_callable=AsyncMock, side_effect=fake_init_db), patch(
        "Backend.__main__.run_startup_security_checks", new_callable=AsyncMock, side_effect=fake_checks
    ), patch(
        "Backend.__main__.start_services", new_callable=AsyncMock, side_effect=fake_services
    ), patch(
        "Backend.__main__.stop_services", new_callable=AsyncMock
    ), patch(
        "Backend.__main__._install_shutdown_handlers"
    ):
        await main()

    assert calls == ["db", "checks", "services"]

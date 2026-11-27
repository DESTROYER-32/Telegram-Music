"""Regression tests for deployment and CI hardening."""

import asyncio
import logging
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from Backend.config import Config, normalize_admin_role, validate_runtime_security
from Backend.database.db import MusicDB
from Backend.subsonic.auth import validate_effective_subsonic_credentials

ROOT = Path(__file__).resolve().parents[1]
STRONG_PASSWORD = "a-long-random-unique-password-for-tests"


def _strong_config(monkeypatch, *, password: str = STRONG_PASSWORD) -> None:
    """Set a hardened runtime that keeps the shipped ``admin`` username."""
    monkeypatch.setattr(Config, "SUBSONIC_USER", "admin")
    monkeypatch.setattr(Config, "SUBSONIC_PASS", password)
    monkeypatch.setattr(Config, "SESSION_SECRET", "explicit-random-secret")
    monkeypatch.setattr(Config, "_SESSION_SECRET_CONFIGURED", True)
    monkeypatch.setattr(Config, "ALLOW_INSECURE_DEFAULTS", False)


def test_dev_requirements_pin_lint_and_type_tools():
    dev = (ROOT / "requirements-dev.txt").read_text()
    assert "ruff==0.15.22" in dev
    assert "mypy==2.3.0" in dev
    assert "ruff>=" not in dev
    assert "mypy>=" not in dev


def test_runtime_requirements_do_not_include_unused_aiofiles():
    assert "aiofiles" not in (ROOT / "requirements.txt").read_text()


def test_ruff_config_selects_stable_rules():
    assert 'select = ["E4", "E7", "E9", "F"]' in (ROOT / "ruff.toml").read_text()


def test_default_port_matches_container_and_sample_config():
    script = """
import os
import dotenv

dotenv.load_dotenv = lambda *args, **kwargs: None
os.environ.pop("PORT", None)
from Backend.config import Config
assert Config.PORT == 8087, Config.PORT
print("OK")
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert "EXPOSE 8087" in dockerfile
    assert "localhost:8087" in dockerfile
    assert "PORT=8087" in (ROOT / "sample_config.env").read_text()


def test_validate_runtime_security_rejects_insecure_defaults(monkeypatch):
    monkeypatch.setattr(Config, "SUBSONIC_PASS", "admin")
    monkeypatch.setattr(Config, "SESSION_SECRET", "generated-secret")
    monkeypatch.setattr(Config, "_SESSION_SECRET_CONFIGURED", False)
    monkeypatch.setattr(Config, "ALLOW_INSECURE_DEFAULTS", False)

    with pytest.raises(RuntimeError) as excinfo:
        Config.validate_runtime_security()
    assert "SUBSONIC_PASS" in str(excinfo.value)
    assert "SESSION_SECRET" in str(excinfo.value)


def test_validate_runtime_security_rejects_unset_session_secret(monkeypatch):
    monkeypatch.setattr(Config, "SUBSONIC_PASS", "strong-unique-password")
    monkeypatch.setattr(Config, "SESSION_SECRET", "")
    monkeypatch.setattr(Config, "_SESSION_SECRET_CONFIGURED", True)
    monkeypatch.setattr(Config, "ALLOW_INSECURE_DEFAULTS", False)

    with pytest.raises(RuntimeError, match="SESSION_SECRET"):
        Config.validate_runtime_security()


def test_unset_session_secret_fails_closed_from_environment():
    script = """
import os
import dotenv

dotenv.load_dotenv = lambda *args, **kwargs: None
for key in ("SESSION_SECRET", "SUBSONIC_PASS", "ALLOW_INSECURE_DEFAULTS"):
    os.environ.pop(key, None)
os.environ["SUBSONIC_PASS"] = "a-strong-random-value"
from Backend.config import Config
try:
    Config.validate_runtime_security()
except RuntimeError as exc:
    assert "SESSION_SECRET" in str(exc), str(exc)
else:
    raise AssertionError("unset SESSION_SECRET was accepted")
print("OK")
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"


@pytest.mark.parametrize("password", ["short", "your-password"])
def test_validate_runtime_security_rejects_weak_or_placeholder_passwords(monkeypatch, password):
    """Startup uses the same policy as the settings and REST write paths."""
    _strong_config(monkeypatch, password=password)

    with pytest.raises(RuntimeError, match="SUBSONIC_PASS"):
        Config.validate_runtime_security()


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (True, True),
        (False, False),
        (1, True),
        (0, False),
        (" TRUE ", True),
        ("false", False),
        ("Yes", True),
        ("off", False),
        ("maybe", False),
        ("", False),
        (None, False),
        ({"admin": True}, False),
    ],
)
def test_normalize_admin_role_fails_closed(value, expected):
    assert normalize_admin_role(value) is expected


def test_validate_runtime_security_honours_explicit_opt_in(monkeypatch):
    monkeypatch.setattr(Config, "SUBSONIC_PASS", "admin")
    monkeypatch.setattr(Config, "_SESSION_SECRET_CONFIGURED", False)
    monkeypatch.setattr(Config, "ALLOW_INSECURE_DEFAULTS", True)

    Config.validate_runtime_security()


def test_validate_runtime_security_allows_hardened_configuration(monkeypatch):
    monkeypatch.setattr(Config, "SUBSONIC_PASS", "strong-unique-password")
    monkeypatch.setattr(Config, "SESSION_SECRET", "explicit-random-secret")
    monkeypatch.setattr(Config, "_SESSION_SECRET_CONFIGURED", True)
    monkeypatch.setattr(Config, "ALLOW_INSECURE_DEFAULTS", False)

    Config.validate_runtime_security()


def test_admin_username_is_allowed_with_strong_password(monkeypatch):
    """``admin`` is the shipped username; only the password must be strong."""
    _strong_config(monkeypatch)

    Config.validate_runtime_security()


@pytest.mark.asyncio
async def test_effective_credentials_allow_admin_username_with_strong_password(monkeypatch):
    """A Mongo-stored ``admin`` username is fine behind a strong password."""
    _strong_config(monkeypatch)
    monkeypatch.setattr(
        MusicDB,
        "_settings_cache",
        {"subsonic_user": "admin", "subsonic_pass": STRONG_PASSWORD},
    )

    await validate_effective_subsonic_credentials()


@pytest.mark.asyncio
async def test_effective_credentials_allow_env_admin_username(monkeypatch):
    """The env username may also be ``admin`` when its password is strong."""
    _strong_config(monkeypatch)
    monkeypatch.setattr(MusicDB, "_settings_cache", None)

    async def database_unavailable():
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(MusicDB, "get_settings", database_unavailable)

    await validate_effective_subsonic_credentials()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "placeholder",
    ["admin", "change-me", "password", "REPLACE_WITH_A_LONG_RANDOM_PASSWORD", "short"],
)
async def test_stored_placeholder_password_is_rejected_on_effective_path(monkeypatch, placeholder):
    """Stored settings must not bypass the password placeholder check."""
    _strong_config(monkeypatch)
    # The username is deliberately valid, so the rejection is about the password.
    monkeypatch.setattr(
        MusicDB,
        "_settings_cache",
        {"subsonic_user": "admin", "subsonic_pass": placeholder},
    )

    with pytest.raises(RuntimeError, match="SUBSONIC_PASS"):
        await validate_effective_subsonic_credentials()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "password", ["REPLACE_WITH_A_LONG_RANDOM_PASSWORD", "short"]
)
async def test_env_placeholder_password_is_rejected_on_effective_path(monkeypatch, password):
    """Without usable stored settings, the env password is validated as-is."""
    _strong_config(monkeypatch, password=password)
    monkeypatch.setattr(MusicDB, "_settings_cache", None)

    async def database_unavailable():
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(MusicDB, "get_settings", database_unavailable)

    with pytest.raises(RuntimeError, match="SUBSONIC_PASS"):
        await validate_effective_subsonic_credentials()


@pytest.mark.asyncio
async def test_effective_credentials_honour_explicit_opt_in(monkeypatch):
    """The insecure-defaults opt-in also covers Mongo-stored placeholders."""
    _strong_config(monkeypatch)
    monkeypatch.setattr(Config, "ALLOW_INSECURE_DEFAULTS", True)
    monkeypatch.setattr(
        MusicDB,
        "_settings_cache",
        {"subsonic_user": "admin", "subsonic_pass": "change-me"},
    )

    await validate_effective_subsonic_credentials()


def test_module_level_validation_alias(monkeypatch):
    monkeypatch.setattr(Config, "SUBSONIC_PASS", "admin")
    monkeypatch.setattr(Config, "ALLOW_INSECURE_DEFAULTS", False)

    with pytest.raises(RuntimeError, match="SUBSONIC_PASS"):
        validate_runtime_security()


@pytest.mark.parametrize(
    "placeholder",
    [
        "admin",
        "change-me",
        "changeme",
        "CHANGE_ME",
        "password",
        "",
        "REPLACE_WITH_A_LONG_RANDOM_PASSWORD",
    ],
)
def test_validate_runtime_security_rejects_placeholder_passwords(monkeypatch, placeholder):
    monkeypatch.setattr(Config, "SUBSONIC_PASS", placeholder)
    monkeypatch.setattr(Config, "SESSION_SECRET", "explicit-random-secret")
    monkeypatch.setattr(Config, "_SESSION_SECRET_CONFIGURED", True)
    monkeypatch.setattr(Config, "ALLOW_INSECURE_DEFAULTS", False)

    with pytest.raises(RuntimeError, match="SUBSONIC_PASS"):
        Config.validate_runtime_security()


def test_sample_config_password_is_rejected(monkeypatch):
    sample = (ROOT / "sample_config.env").read_text()
    values = dict(
        line.split("=", 1)
        for line in sample.splitlines()
        if line.startswith(("SUBSONIC_USER=", "SUBSONIC_PASS="))
    )
    assert values.get("SUBSONIC_USER", "").strip().strip('"') == "admin"
    value = values.get("SUBSONIC_PASS", "").strip().strip('"')
    assert value  # Guard against an empty/removed sample value.

    _strong_config(monkeypatch, password=value)

    with pytest.raises(RuntimeError, match="SUBSONIC_PASS"):
        Config.validate_runtime_security()


@pytest.fixture
def startup_validator_spies(monkeypatch):
    """Replace both startup validators with spies, patching exact bindings."""
    import Backend.__main__ as main_module
    from Backend.subsonic import auth as subsonic_auth

    # The hook is imported directly (no getattr/skip) and both validators must
    # be real callables before they are replaced with spies.
    assert callable(main_module.run_startup_security_checks)
    assert callable(subsonic_auth.validate_effective_subsonic_credentials)

    config_validator = MagicMock()
    credentials_validator = AsyncMock()
    monkeypatch.setattr(Config, "validate_runtime_security", config_validator)
    # Patch both possible bindings: the hook may use its module-level import or
    # look the validator up on the auth module. Either way the spy must see it.
    monkeypatch.setattr(
        main_module,
        "validate_effective_subsonic_credentials",
        credentials_validator,
        raising=False,
    )
    monkeypatch.setattr(
        subsonic_auth,
        "validate_effective_subsonic_credentials",
        credentials_validator,
    )
    return main_module, config_validator, credentials_validator


@pytest.mark.asyncio
async def test_startup_security_hook_invokes_both_validators(startup_validator_spies):
    main_module, config_validator, credentials_validator = startup_validator_spies

    await main_module.run_startup_security_checks()

    config_validator.assert_called_once_with()
    credentials_validator.assert_awaited_once_with()


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", ["config", "subsonic"])
async def test_startup_security_hook_fails_when_either_validator_fails(
    startup_validator_spies, failing
):
    main_module, config_validator, credentials_validator = startup_validator_spies
    message = f"{failing} validator failed"
    if failing == "config":
        config_validator.side_effect = RuntimeError(message)
    else:
        credentials_validator.side_effect = RuntimeError(message)

    with pytest.raises(RuntimeError, match=message):
        await main_module.run_startup_security_checks()

    config_validator.assert_called_once_with()
    if failing == "config":
        credentials_validator.assert_not_awaited()
    else:
        credentials_validator.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_startup_defers_to_strong_stored_password(monkeypatch):
    """A stale sample env password is fine when Mongo holds a strong value."""
    import Backend.__main__ as main_module

    _strong_config(monkeypatch, password="change-me")
    monkeypatch.setattr(
        MusicDB,
        "_settings_cache",
        {"subsonic_user": "admin", "subsonic_pass": STRONG_PASSWORD},
    )

    await main_module.run_startup_security_checks()


@pytest.mark.asyncio
async def test_startup_rejects_weak_env_password_without_stored_override(monkeypatch):
    import Backend.__main__ as main_module

    _strong_config(monkeypatch, password="change-me")
    monkeypatch.setattr(MusicDB, "_settings_cache", {"subsonic_user": "admin"})

    with pytest.raises(RuntimeError) as excinfo:
        await main_module.run_startup_security_checks()
    message = str(excinfo.value)
    assert "SUBSONIC_PASS" in message
    assert "server settings or config.env" in message


@pytest.mark.asyncio
async def test_startup_rejects_weak_stored_password(monkeypatch):
    import Backend.__main__ as main_module

    _strong_config(monkeypatch)
    monkeypatch.setattr(
        MusicDB, "_settings_cache", {"subsonic_user": "admin", "subsonic_pass": "password"}
    )

    with pytest.raises(RuntimeError, match="SUBSONIC_PASS"):
        await main_module.run_startup_security_checks()


@pytest.mark.asyncio
async def test_startup_weak_passwords_allowed_with_explicit_opt_in(monkeypatch):
    import Backend.__main__ as main_module

    _strong_config(monkeypatch, password="change-me")
    monkeypatch.setattr(Config, "ALLOW_INSECURE_DEFAULTS", True)
    monkeypatch.setattr(
        MusicDB, "_settings_cache", {"subsonic_user": "admin", "subsonic_pass": "change-me"}
    )

    await main_module.run_startup_security_checks()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "env_password, expected_skip",
    [("REPLACE_WITH_A_LONG_RANDOM_PASSWORD", True), (STRONG_PASSWORD, False)],
)
async def test_main_skips_weak_credential_seeding_for_placeholder_env(
    monkeypatch, env_password, expected_skip
):
    import Backend.__main__ as main_module

    monkeypatch.setattr(Config, "SUBSONIC_PASS", env_password)
    calls: list[bool] = []

    async def fake_init_db(*, skip_weak_credential_seed: bool = False):
        calls.append(skip_weak_credential_seed)

    with patch("Backend.__main__.init_db", fake_init_db), patch(
        "Backend.__main__.run_startup_security_checks", new_callable=AsyncMock
    ), patch("Backend.__main__.start_services", new_callable=AsyncMock), patch(
        "Backend.__main__.stop_services", new_callable=AsyncMock
    ), patch(
        "Backend.__main__._install_shutdown_handlers"
    ):
        await main_module.main()

    assert calls == [expected_skip]


@pytest.mark.asyncio
async def test_stop_services_marks_reload_shutdown_without_orphan_watcher(monkeypatch):
    """Production shutdown must stop the deferred-reload watcher before cancellation."""
    import Backend.__main__ as main_module
    from Backend.database import db as db_module
    from Backend.telegram import clients as clients_module

    monkeypatch.setattr(clients_module, "_reload_shutdown", False)
    monkeypatch.setattr(clients_module, "_pending_token_reloads", {1: "revoked-token"})
    monkeypatch.setattr(clients_module, "_pending_reload_since", {})
    monkeypatch.setattr(clients_module, "_pending_reload_task", None)
    monkeypatch.setattr(clients_module, "_pending_reload_wakeup", None)
    monkeypatch.setattr(clients_module, "multi_clients", {0: MagicMock()})
    monkeypatch.setattr(main_module, "multi_clients", {})
    monkeypatch.setattr(db_module, "_client", None)
    bot_stub = MagicMock()
    bot_stub.is_connected = False
    monkeypatch.setattr(main_module, "StreamBot", bot_stub)
    monkeypatch.setattr(main_module, "server", MagicMock())
    server_task = asyncio.create_task(asyncio.sleep(10))
    idle_task = asyncio.create_task(asyncio.sleep(10))
    monkeypatch.setattr(main_module, "server_task", server_task)
    monkeypatch.setattr(main_module, "idle_task", idle_task)

    def orphan_watchers():
        return [
            task for task in asyncio.all_tasks()
            if task is not asyncio.current_task()
            and not task.done()
            and "wait_for_idle" in getattr(task.get_coro(), "__qualname__", "")
        ]

    watcher = None
    try:
        clients_module._schedule_pending_reload()
        watcher = clients_module._pending_reload_task
        assert watcher is not None and not watcher.done()

        await main_module.stop_services()

        assert clients_module._reload_shutdown is True
        assert watcher.done()
        assert orphan_watchers() == []
        # A final task sweep (as asyncio.run performs) must not spawn a new one.
        await asyncio.sleep(0.05)
        assert orphan_watchers() == []
    finally:
        if watcher is not None:
            await asyncio.gather(watcher, return_exceptions=True)


def test_uvicorn_access_logging_cannot_expose_query_credentials(caplog):
    """Subsonic credentials in query strings must never reach Uvicorn logs."""
    import Backend.__main__ as main_module

    config = main_module.build_uvicorn_config()
    assert config.access_log is False
    assert config.log_level == "info"  # application/error logging remains on

    access_logger = logging.getLogger("uvicorn.access")
    old_handlers, old_propagate = list(access_logger.handlers), access_logger.propagate
    config.configure_logging()
    try:
        with caplog.at_level(logging.INFO):
            access_logger.info(
                '127.0.0.1 - "GET /rest/ping.view?u=admin&p=super-secret&t=token123 HTTP/1.1" 200'
            )
        assert "super-secret" not in caplog.text
        assert "token123" not in caplog.text
    finally:
        access_logger.handlers = old_handlers
        access_logger.propagate = old_propagate


def test_uvicorn_config_never_trusts_proxy_headers():
    """XFF must not rewrite the peer seen by the app's own trust checks."""
    import Backend.__main__ as main_module
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    config = main_module.build_uvicorn_config()
    assert config.proxy_headers is False
    assert config.forwarded_allow_ips == []
    assert config.access_log is False  # credentials in query strings stay out of logs
    assert config.log_level == "info"  # application/error logging remains on

    seen_hosts = []

    async def raw_app(scope, receive, send):
        seen_hosts.append(scope["client"][0])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    # Mirror Uvicorn's server wiring: the proxy middleware is installed only
    # when proxy_headers is enabled. With it disabled the raw peer reaches us.
    asgi_app = raw_app
    if config.proxy_headers:
        asgi_app = ProxyHeadersMiddleware(
            asgi_app, trusted_hosts=config.forwarded_allow_ips
        )
    client = TestClient(asgi_app, client=("127.0.0.1", 4321))
    response = client.get("/", headers={"X-Forwarded-For": "203.0.113.9"})

    assert response.status_code == 200
    assert seen_hosts == ["127.0.0.1"]


def test_app_sees_raw_peer_with_xff_and_still_logs_errors():
    """Spoofed XFF cannot change request.client.host or silence error logging."""
    import Backend.__main__ as main_module
    from fastapi import Request

    seen = {}

    async def peer_probe(request: Request):
        seen["host"] = request.client.host if request.client else ""
        return {"host": seen["host"]}

    async def boom(_request: Request):
        raise RuntimeError("probe failure")

    main_module.app.add_api_route("/api/_peer_probe", peer_probe)
    main_module.app.add_api_route("/api/_boom", boom)
    try:
        headers = {
            "X-Forwarded-For": "203.0.113.9",
            "X-Real-IP": "198.51.100.7",
        }
        with TestClient(
            main_module.app, client=("10.1.1.1", 5555), raise_server_exceptions=False
        ) as client:
            response = client.get("/api/_peer_probe", headers=headers)
            assert response.status_code == 200
            assert response.json()["host"] == "10.1.1.1"

            with patch.object(main_module.LOGGER, "exception") as log_exception:
                error_response = client.get("/api/_boom", headers=headers)
            assert error_response.status_code == 500
            assert error_response.json()["detail"] == "Internal server error"
            log_exception.assert_called_once()
    finally:
        routes = main_module.app.router.routes
        main_module.app.router.routes[:] = [
            route for route in routes
            if getattr(route, "path", None) not in ("/api/_peer_probe", "/api/_boom")
        ]


def test_login_body_cap_applies_even_with_valid_csrf_header():
    from Backend.__main__ import app

    client = TestClient(app, follow_redirects=False)
    client.get("/login")
    token = client.cookies.get("tgmusic_csrf")
    assert token

    response = client.post(
        "/login",
        content=b"x" * (64 * 1024 + 1),
        headers={"Content-Type": "application/x-www-form-urlencoded", "X-CSRF-Token": token},
    )
    assert response.status_code == 413
    assert response.json()["detail"] == "Login form is too large"
    assert response.headers["x-content-type-options"] == "nosniff"

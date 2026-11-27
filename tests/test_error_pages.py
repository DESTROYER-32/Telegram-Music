import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient

from Backend.__main__ import (
    app,
    http_exception_handler,
    request_validation_error_handler,
    unhandled_exception_handler,
)
from Backend.database.db import MusicDB
from Backend.subsonic.router import _reserve_token_quota
from Backend.web.router import quota_denial


def test_html_404_page():
    client = TestClient(app)
    response = client.get("/definitely-not-a-real-page")
    assert response.status_code == 404
    assert "Page not found" in response.text
    assert "404" in response.text


def test_api_404_stays_json():
    client = TestClient(app)
    response = client.get("/api/definitely-not-a-real-endpoint")
    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/json")
    assert "detail" in response.json()


@pytest.mark.asyncio
async def test_unhandled_error_page_hides_exception_details():
    request = SimpleNamespace(
        method="GET",
        url=SimpleNamespace(path="/boom"),
        session={},
        headers={},
    )
    response = await unhandled_exception_handler(request, RuntimeError("secret detail"))
    body = response.body.decode()
    assert response.status_code == 500
    assert "Something went wrong" in body
    assert "secret detail" not in body


@pytest.mark.asyncio
async def test_unhandled_api_error_stays_json():
    request = SimpleNamespace(
        method="GET",
        url=SimpleNamespace(path="/api/boom"),
        session={},
        headers={},
    )
    response = await unhandled_exception_handler(request, RuntimeError("secret detail"))
    assert response.status_code == 500
    assert json.loads(response.body) == {"detail": "Internal server error"}


def _json_request(path):
    return SimpleNamespace(
        method="GET",
        url=SimpleNamespace(path=path),
        session={},
        headers={},
        cookies={},
        client=None,
    )


def _validation_error():
    return RequestValidationError(
        [{"type": "missing", "loc": ("body", "username"), "msg": "Field required"}]
    )


@pytest.mark.asyncio
async def test_rest_http_exception_uses_subsonic_envelope():
    response = await http_exception_handler(
        _json_request("/rest/stream"), HTTPException(status_code=403, detail="Authentication failed")
    )
    assert response.status_code == 200
    body = json.loads(response.body)["subsonic-response"]
    assert body["status"] == "failed"
    assert body["error"] == {"code": 40, "message": "Authentication failed"}


@pytest.mark.asyncio
async def test_rest_engine_unavailable_keeps_deliberate_message():
    response = await http_exception_handler(
        _json_request("/rest/stream"),
        HTTPException(status_code=503, detail="Telegram streaming engine is not initialized"),
    )
    body = json.loads(response.body)["subsonic-response"]
    assert body["error"]["message"] == "Telegram streaming engine is not initialized"


@pytest.mark.asyncio
async def test_rest_unhandled_error_uses_subsonic_envelope():
    response = await unhandled_exception_handler(
        _json_request("/rest/boom"), RuntimeError("secret detail")
    )
    assert response.status_code == 200
    body = json.loads(response.body)["subsonic-response"]
    assert body["error"] == {"code": 0, "message": "Internal server error"}
    assert "secret detail" not in response.body.decode()


@pytest.mark.asyncio
async def test_validation_error_is_a_readable_string():
    response = await request_validation_error_handler(
        _json_request("/api/tracks"), _validation_error()
    )
    assert response.status_code == 422
    assert json.loads(response.body) == {"detail": "Invalid request: username: Field required"}


@pytest.mark.asyncio
async def test_rest_validation_error_uses_subsonic_envelope():
    response = await request_validation_error_handler(
        _json_request("/rest/ping"), _validation_error()
    )
    assert response.status_code == 200
    body = json.loads(response.body)["subsonic-response"]
    assert body["error"]["code"] == 10
    assert "username: Field required" in body["error"]["message"]


def test_rest_stream_failure_is_a_protocol_response():
    client = TestClient(app, raise_server_exceptions=False)
    response = client.get("/rest/stream?id=x")
    assert response.status_code == 200
    body = response.json()["subsonic-response"]
    assert body["status"] == "failed"
    assert body["error"]["code"] == 40
    assert response.json().get("detail") is None


def test_native_login_csrf_rejection_renders_login_banner():
    client = TestClient(app, raise_server_exceptions=False)
    response = client.post(
        "/login",
        data={"username": "admin", "password": "pw"},
        headers={"Accept": "text/html"},
    )
    assert response.status_code == 403
    assert response.headers["content-type"].startswith("text/html")
    assert "CSRF token missing or invalid" in response.text
    assert "Sign in to console" in response.text
    assert '{"detail"' not in response.text


def test_native_login_missing_fields_render_banner():
    client = TestClient(app, raise_server_exceptions=False)
    login_page = client.get("/login")
    match = re.search(r'name="csrf_token" value="([^"]+)"', login_page.text)
    assert match is not None
    response = client.post(
        "/login", data={"csrf_token": match.group(1), "username": "", "password": ""}
    )
    assert response.status_code == 400
    assert "Username and password are required." in response.text
    assert '{"detail"' not in response.text


def test_quota_denial_hides_internal_reason_token():
    denied = quota_denial("daily_limit_exceeded")
    assert denied.status_code == 429
    assert "daily_limit_exceeded" not in str(denied.detail)
    assert "try again later" in str(denied.detail)


@pytest.mark.asyncio
async def test_subsonic_quota_denial_hides_internal_reason_token():
    with patch.object(
        MusicDB,
        "check_and_reserve_token_quota",
        new_callable=AsyncMock,
        return_value=(False, "invalid_token"),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await _reserve_token_quota("tok", 1024)
    assert exc_info.value.status_code == 403
    assert "invalid_token" not in str(exc_info.value.detail)

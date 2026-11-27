from unittest.mock import AsyncMock, patch

import pytest
from starlette.requests import Request
from fastapi import HTTPException
from Backend.web.router import is_admin, is_authenticated, require_admin


def test_is_admin_check():
    # Mock Request with session
    scope_admin = {
        "type": "http",
        "session": {"authenticated": True, "username": "admin", "is_admin": True},
        "headers": [],
        "query_string": b"",
    }
    req_admin = Request(scope_admin)
    assert is_authenticated(req_admin) is True
    assert is_admin(req_admin) is True

    scope_user = {
        "type": "http",
        "session": {"authenticated": True, "username": "destroyer32", "is_admin": False},
        "headers": [],
        "query_string": b"",
    }
    req_user = Request(scope_user)
    assert is_authenticated(req_user) is True
    assert is_admin(req_user) is False

    scope_anon = {
        "type": "http",
        "session": {},
        "headers": [],
        "query_string": b"",
    }
    req_anon = Request(scope_anon)
    assert is_authenticated(req_anon) is False
    assert is_admin(req_anon) is False


@pytest.mark.asyncio
async def test_require_admin_enforcement():
    # 1. Admin session passes
    scope_admin = {
        "type": "http",
        "session": {"authenticated": True, "username": "admin", "is_admin": True},
        "headers": [],
        "query_string": b"",
    }
    req_admin = Request(scope_admin)
    with patch("Backend.web.router.session_is_valid", new_callable=AsyncMock, return_value=True):
        assert await require_admin(req_admin) is True

    # 2. Regular user session fails with 403 Forbidden
    scope_user = {
        "type": "http",
        "session": {"authenticated": True, "username": "destroyer32", "is_admin": False},
        "headers": [],
        "query_string": b"",
    }
    req_user = Request(scope_user)
    with pytest.raises(HTTPException) as exc_info:
        await require_admin(req_user)
    assert exc_info.value.status_code == 403
    assert "Administrator" in exc_info.value.detail

    # 3. Anonymous fails with 401 Unauthorized
    scope_anon = {
        "type": "http",
        "session": {},
        "headers": [],
        "query_string": b"",
    }
    req_anon = Request(scope_anon)
    with pytest.raises(HTTPException) as exc_info:
        await require_admin(req_anon)
    assert exc_info.value.status_code == 401

import io
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from PIL import Image
from starlette.requests import Request

from Backend.database.db import MusicDB
from Backend.web.router import _prepare_avatar, api_update_profile


@pytest.mark.asyncio
async def test_get_user_profile_applies_safe_defaults():
    mock_db = MagicMock()
    mock_db.users.find_one = AsyncMock(return_value={
        "username": "tester",
        "preferences": {
            "streaming_quality": "invalid",
            "volume": "5",
            "lyrics_default": "wrong",
        },
    })
    mock_db.users.update_one = AsyncMock()

    with patch("Backend.database.db._db", mock_db):
        profile = await MusicDB.get_user_profile("Tester")

    assert profile["username"] == "tester"
    assert profile["display_name"] == "tester"
    assert profile["preferences"]["streaming_quality"] == "auto"
    assert profile["preferences"]["volume"] == 1.0
    assert profile["preferences"]["lyrics_default"] == "artwork"
    assert profile["preferences"]["replay_gain"] is True
    assert profile["preferences"]["autoplay"] is True
    assert mock_db.users.update_one.called  # user_id backfill


@pytest.mark.asyncio
async def test_update_user_profile_whitelists_changes():
    mock_db = MagicMock()
    mock_db.users.update_one = AsyncMock()

    with patch("Backend.database.db._db", mock_db), \
            patch.object(MusicDB, "get_user_profile", new_callable=AsyncMock) as mock_get:
        mock_get.return_value = {"username": "tester"}
        await MusicDB.update_user_profile("Tester", {
            "display_name": "Alex",
            "bio": "Listener",
            "preferences": {
                "streaming_quality": "lossless",
                "autoplay": False,
                "volume": "0.25",
                "adminRole": True,
            },
        })

    changes = mock_db.users.update_one.call_args.args[1]["$set"]
    assert changes["display_name"] == "Alex"
    assert changes["profile.bio"] == "Listener"
    assert changes["preferences.streaming_quality"] == "lossless"
    assert changes["preferences.autoplay"] is False
    assert changes["preferences.volume"] == 0.25
    assert not any("adminRole" in key for key in changes)


@pytest.mark.asyncio
async def test_update_user_profile_rejects_privileged_fields():
    with pytest.raises(ValueError, match="adminRole"):
        await MusicDB.update_user_profile("tester", {"adminRole": True})


@pytest.mark.asyncio
async def test_profile_patch_rejects_privileged_fields():
    request = MagicMock(spec=Request)
    request.session = {"authenticated": True, "username": "tester"}
    request.json = AsyncMock(return_value={"adminRole": True})

    with pytest.raises(HTTPException) as exc_info:
        await api_update_profile(request)
    assert exc_info.value.status_code == 400


def test_prepare_avatar_creates_square_png():
    source = io.BytesIO()
    Image.new("RGB", (120, 80), (120, 40, 180)).save(source, format="JPEG")
    result = _prepare_avatar(source.getvalue())

    image = Image.open(io.BytesIO(result))
    assert image.format == "PNG"
    assert image.size == (256, 256)


def test_prepare_avatar_rejects_non_images():
    with pytest.raises(HTTPException) as exc_info:
        _prepare_avatar(b"not an image")
    assert exc_info.value.status_code == 400


def test_prepare_avatar_reports_size_limit():
    with pytest.raises(HTTPException) as exc_info:
        _prepare_avatar(b"x" * (2 * 1024 * 1024 + 1))
    assert exc_info.value.status_code == 413
    assert "2 MB" in exc_info.value.detail
    assert "2.0 MB" in exc_info.value.detail


def test_prepare_avatar_rejects_corrupt_images():
    corrupt_png = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    with pytest.raises(HTTPException) as exc_info:
        _prepare_avatar(corrupt_png)
    assert exc_info.value.status_code == 400

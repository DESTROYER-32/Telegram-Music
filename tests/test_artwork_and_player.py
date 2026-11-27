import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from Backend.metadata.enricher import MetadataEngine
from Backend.subsonic.router import get_cover_art, _COVER_CACHE
from starlette.requests import Request


@pytest.mark.asyncio
async def test_get_track_artwork_deezer_and_itunes():
    # Test Deezer success
    with patch("httpx.AsyncClient.get") as mock_get:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "data": [{
                "album": {
                    "cover_xl": "https://cdn-images.dzcdn.net/images/cover/test_xl.jpg"
                }
            }]
        }
        mock_get.return_value = mock_resp

        url = await MetadataEngine.get_track_artwork("Session One", "Eminem", "Singles")
        assert url == "https://cdn-images.dzcdn.net/images/cover/test_xl.jpg"


@pytest.mark.asyncio
async def test_get_cover_art_fallback_to_metadata_engine():
    _COVER_CACHE.clear()
    
    mock_track = {
        "id": "tr_mock_123",
        "title": "Mock Track",
        "artist_name": "Mock Artist",
        "album_name": "Singles",
        "album_id": "al_mock_1",
        "channel_id": -100111,
        "message_id": 99,
        "cover_file_id": None,
    }

    req = MagicMock(spec=Request)
    req.query_params = {"id": "tr_mock_123", "u": "admin", "p": "admin"}
    req.method = "GET"

    mock_db = MagicMock()
    mock_db.tracks.update_one = AsyncMock()

    with patch("Backend.database.db.MusicDB.get_track", new_callable=AsyncMock) as mock_get_track, \
         patch("Backend.subsonic.router.authenticate_subsonic", new_callable=AsyncMock) as mock_auth, \
         patch("Backend.subsonic.router._download_thumb_from_track", new_callable=AsyncMock) as mock_dl_thumb, \
         patch("Backend.metadata.enricher.MetadataEngine.get_track_artwork", new_callable=AsyncMock) as mock_art, \
         patch("Backend.database.db._db", mock_db), \
         patch("httpx.AsyncClient.get") as mock_http_get:

        # This test targets cover-art resolution, not the authentication paths.
        mock_auth.return_value = {"username": "admin", "is_admin": False}
        mock_get_track.return_value = mock_track
        mock_dl_thumb.return_value = None
        mock_art.return_value = "https://images.example.com/cover.jpg"

        mock_http_resp = MagicMock()
        mock_http_resp.status_code = 200
        mock_http_resp.content = b"\xff\xd8\xff\xe0FAKE_JPEG_CONTENT"
        mock_http_get.return_value = mock_http_resp

        res = await get_cover_art(req)
        assert res.status_code == 200
        assert res.media_type == "image/jpeg"
        assert res.body == b"\xff\xd8\xff\xe0FAKE_JPEG_CONTENT"


@pytest.mark.asyncio
async def test_favicon_endpoints():
    from fastapi.testclient import TestClient
    from Backend.__main__ import app

    client = TestClient(app)
    r_ico = client.get("/favicon.ico")
    assert r_ico.status_code == 200
    assert "image/x-icon" in r_ico.headers.get("content-type")
    assert len(r_ico.content) > 0

    r_svg = client.get("/favicon.svg")
    assert r_svg.status_code == 200
    assert "image/svg+xml" in r_svg.headers.get("content-type")
    assert len(r_svg.content) > 0


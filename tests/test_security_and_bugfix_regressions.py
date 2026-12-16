import asyncio
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

from Backend.__main__ import app
from Backend.config import Config
from Backend.database.db import MusicDB
from Backend.metadata.dedupe import canonical_song_id, is_better_candidate
from Backend.metadata.enricher import MetadataEngine
from Backend.metadata.tags import extract_metadata_from_message, parse_filename_fallback
from Backend.streaming import analytics as analytics_module
from Backend.streaming.analytics import StreamMonitor, extract_client_ip
from Backend.streaming.streamer import AudioStreamer
from Backend.subsonic import auth as subsonic_auth
from Backend.subsonic import router as subsonic_router
from Backend.telegram import bot as bot_module
from Backend.telegram import clients as clients_module
from Backend.telegram import scanner as scanner_module
from Backend.telegram.scanner import ChannelScanManager, get_active_channel_ids, invalidate_channel_cache, probe_last_message_id
from Backend.web import router as web_router


def _make_request(
    path: str = "/",
    method: str = "GET",
    query: str = "",
    headers: dict[str, str] | None = None,
    session: dict | None = None,
    json_body: object = None,
) -> Request:
    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1"))
        for k, v in (headers or {}).items()
    ]
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "query_string": query.encode("latin-1"),
        "headers": raw_headers,
        "client": ("203.0.113.10", 12345),
        "session": session if session is not None else {},
    }
    req = Request(scope)
    if json_body is not None:
        async def _json():
            return json_body
        req.json = _json  # type: ignore[method-assign]
    return req


@pytest.mark.asyncio
async def test_get_user_wrap_returns_list_under_90_days():
    now = time.time()
    rows = [
        {
            "track_id": "t1",
            "title": "Song 1",
            "artist_name": "Artist 1",
            "album_name": "Album 1",
            "duration": 180,
            "timestamp": now - 60,
        },
        {
            "track_id": "t2",
            "title": "Song 2",
            "artist_name": "Artist 2",
            "album_name": "Album 2",
            "duration": 120,
            "timestamp": now - 86400,
        },
    ]
    cursor = MagicMock()
    cursor.sort.return_value = cursor
    cursor.limit.return_value = cursor
    cursor.to_list = AsyncMock(return_value=rows)
    mock_db = MagicMock()
    mock_db.playback_history.find.return_value = cursor

    with patch("Backend.database.db._db", mock_db):
        wrap = await MusicDB.get_user_wrap("alice", period="30d")

    assert isinstance(wrap["daily"], list)
    assert len(wrap["daily"]) == 2
    assert wrap["total_plays"] == 2


@pytest.mark.asyncio
async def test_get_user_avatar_reads_gridout_metadata_object():
    grid_out = SimpleNamespace(metadata={"content_type": "image/webp"})
    stream = MagicMock()
    stream.read = AsyncMock(return_value=b"WEBP_BYTES")
    bucket = MagicMock()
    find_cursor = MagicMock()
    find_cursor.to_list = AsyncMock(return_value=[grid_out])
    bucket.find.return_value = find_cursor
    bucket.open_download_stream = AsyncMock(return_value=stream)

    with patch.object(
        MusicDB,
        "get_user_profile",
        new_callable=AsyncMock,
        return_value={"avatar_file_id": "507f1f77bcf86cd799439011", "avatar_updated_at": 100},
    ), patch.object(MusicDB, "_avatar_bucket", return_value=bucket):
        avatar = await MusicDB.get_user_avatar("alice")

    assert avatar is not None
    assert avatar["content_type"] == "image/webp"


@pytest.mark.asyncio
async def test_delete_user_avatar_regex_is_anchored():
    mock_db = MagicMock()
    mock_db.users.delete_one = AsyncMock(return_value=MagicMock(deleted_count=1))
    mock_db.sessions.delete_many = AsyncMock()
    mock_db.api_tokens.delete_many = AsyncMock()
    mock_db.stars.delete_many = AsyncMock()
    mock_db.playlists.delete_many = AsyncMock()
    mock_db.playback_history.delete_many = AsyncMock()
    mock_db.user_playback.delete_many = AsyncMock()

    async def _empty_iter():
        if False:
            yield None

    bucket = MagicMock()
    bucket.find.return_value = _empty_iter()
    with patch("Backend.database.db._db", mock_db), patch.object(
        MusicDB, "_avatar_bucket", return_value=bucket
    ):
        await MusicDB.delete_user("bob")

    query = bucket.find.call_args.args[0]
    assert query["$or"][1]["filename"]["$regex"] == r"^avatar-bob-\d+$"


@pytest.mark.asyncio
async def test_set_user_password_does_not_clobber_display_name():
    mock_db = MagicMock()
    mock_db.users.update_one = AsyncMock()
    with patch("Backend.database.db._db", mock_db), patch.object(
        MusicDB, "get_auth_master_secret", return_value="secret"
    ):
        await MusicDB.set_user_password("alice", "S3curePass!123")

    update_doc = mock_db.users.update_one.call_args.args[1]
    assert "display_name" not in update_doc["$set"]
    assert update_doc["$setOnInsert"]["display_name"] == "alice"


@pytest.mark.asyncio
async def test_create_api_token_redacts_internal_secrets_and_returns_token():
    mock_db = MagicMock()
    mock_db.api_tokens.insert_one = AsyncMock()
    with patch("Backend.database.db._db", mock_db), patch.object(
        MusicDB, "get_auth_master_secret", return_value="master-secret"
    ):
        created = await MusicDB.create_api_token("Phone", "alice")

    assert "token_hash" not in created
    assert "token_secret_enc" not in created
    assert created.get("token")


@pytest.mark.asyncio
async def test_upsert_track_uses_filename_for_canonical_id_when_title_missing():
    mock_db = MagicMock()
    mock_db.tracks.update_one = AsyncMock()
    mock_db.artists.update_one = AsyncMock()
    mock_db.albums.update_one = AsyncMock()
    data1 = {
        "channel_id": -100,
        "message_id": 1,
        "title": "",
        "artist_name": "",
        "duration": 200,
        "file_name": "Alpha.mp3",
        "suffix": "mp3",
    }
    data2 = {
        "channel_id": -100,
        "message_id": 2,
        "title": "",
        "artist_name": "",
        "duration": 200,
        "file_name": "Beta.mp3",
        "suffix": "mp3",
    }
    with patch("Backend.database.db._db", mock_db), patch.object(
        MusicDB, "refresh_canonical_best", new_callable=AsyncMock
    ):
        await MusicDB.upsert_track(data1)
        await MusicDB.upsert_track(data2)

    assert data1["canonical_id"] != data2["canonical_id"]
    assert data1["canonical_id"] == canonical_song_id("", "", 200, "Alpha.mp3")


def test_is_better_candidate_handles_nan_timestamps():
    a = {"id": "a", "quality_score": 100, "updated_at": float("nan")}
    b = {"id": "b", "quality_score": 100, "updated_at": 10.0}
    assert is_better_candidate(b, a) is True
    assert is_better_candidate(a, b) is False


def test_tags_handle_none_media_attributes_and_slash_tracks():
    media = SimpleNamespace(
        file_name=None,
        mime_type="audio/mpeg",
        file_size=None,
        duration=None,
        title="Track",
        performer="Artist",
        thumbs=None,
    )
    msg = SimpleNamespace(id=1, chat=SimpleNamespace(id=-100), audio=media, document=None)
    meta = extract_metadata_from_message(msg)
    assert meta is not None
    assert meta["file_name"] == "audio.mp3"
    assert meta["size"] == 0
    assert meta["duration"] == 0

    parsed = parse_filename_fallback("Artist - Album - 03/12 Track Name.mp3")
    assert parsed["track_number"] == 3
    assert parsed["title"] == "Track Name"


@pytest.mark.asyncio
async def test_enricher_handles_null_itunes_artwork():
    class _Resp:
        def __init__(self, payload, status_code=200):
            self._payload = payload
            self.status_code = status_code

        def json(self):
            return self._payload

    async def fake_get(_client, url, **_kwargs):
        if "itunes.apple.com" in url:
            return _Resp({"results": [{"artworkUrl600": None, "artworkUrl100": None}]})
        return _Resp({})

    with patch("Backend.database.db._db", None), patch(
        "Backend.metadata.enricher._limited_get", side_effect=fake_get
    ):
        details = await MetadataEngine.get_artist_details("Coldplay")
    assert details["largeImageUrl"] == ""


@pytest.mark.asyncio
async def test_require_stream_access_enforces_token_quota_on_subsonic_query_auth():
    req = _make_request(
        "/api/stream/tr-1",
        query="u=alice&p=tok-secret",
    )
    with patch(
        "Backend.subsonic.auth.verify_subsonic_auth_async",
        new_callable=AsyncMock,
        return_value=True,
    ), patch(
        "Backend.subsonic.auth.resolve_subsonic_token",
        new_callable=AsyncMock,
        return_value=({"username": "alice"}, "tok-secret"),
    ), patch.object(
        MusicDB,
        "verify_token_access",
        new_callable=AsyncMock,
        return_value={"valid": False, "reason": "daily_limit_exceeded"},
    ):
        with pytest.raises(HTTPException) as exc:
            await web_router.require_stream_access(req)
    assert exc.value.status_code == 429


@pytest.mark.asyncio
async def test_api_create_token_normalizes_is_admin_and_rejects_bad_inputs():
    with pytest.raises(HTTPException) as bad_admin:
        await web_router.api_create_token(
            _make_request(method="POST", json_body={"name": "k", "is_admin": "maybe"})
        )
    assert bad_admin.value.status_code == 400

    with pytest.raises(HTTPException) as null_user:
        await web_router.api_create_token(
            _make_request(method="POST", json_body={"name": "k", "username": None})
        )
    assert null_user.value.status_code == 400

    with patch.object(
        MusicDB, "create_api_token", new_callable=AsyncMock, return_value={"id": "1"}
    ) as create_mock:
        await web_router.api_create_token(
            _make_request(method="POST", json_body={"name": "k", "is_admin": "false"})
        )
    assert create_mock.call_args.kwargs["is_admin"] is False


@pytest.mark.asyncio
async def test_api_unstar_rejects_nosql_operators():
    req = _make_request(
        "/api/starred",
        method="DELETE",
        session={"authenticated": True, "username": "Alice"},
        json_body={"song_id": {"$ne": None}},
    )
    with pytest.raises(HTTPException) as exc:
        await web_router.api_unstar_item(req)
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_api_update_settings_rejects_empty_credentials():
    req = _make_request(
        "/api/settings",
        method="POST",
        json_body={"subsonic_pass": ""},
    )
    with patch("Backend.web.router.get_effective_subsonic_creds", return_value=("admin", "StrongPass!1")):
        with pytest.raises(HTTPException) as exc:
            await web_router.api_update_settings(req)
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_api_stream_audio_uses_private_cache_and_vary_origin():
    track = {"id": "tr-1", "channel_id": -100, "message_id": 1, "size": None}
    req = _make_request(
        "/api/stream/tr-1",
        method="HEAD",
        headers={"origin": "https://music.example"},
    )
    with patch.object(bot_module, "streamer", MagicMock(), create=True), patch.object(
        MusicDB, "get_track", new_callable=AsyncMock, return_value=track
    ), patch.object(Config, "ALLOWED_ORIGINS", ["https://music.example"]):
        resp = await web_router.api_stream_audio(req, "tr-1", range_header=None)

    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "private, max-age=3600"
    assert resp.headers["vary"] == "Origin"


@pytest.mark.asyncio
async def test_subsonic_get_playlist_and_scrobble_pass_username_and_reject_head():
    client = TestClient(app)
    with patch(
        "Backend.subsonic.router.authenticate_subsonic", new_callable=AsyncMock
    ) as auth_mock, patch.object(
        MusicDB, "record_playback", new_callable=AsyncMock
    ) as rec_mock, patch.object(
        MusicDB, "delete_user", new_callable=AsyncMock
    ) as del_mock:
        head_scrobble = client.head("/rest/scrobble?id=t1&submission=true")
        head_delete = client.head("/rest/deleteUser?username=bob")
    assert head_scrobble.status_code == 200
    assert head_delete.status_code == 200
    auth_mock.assert_not_awaited()
    rec_mock.assert_not_awaited()
    del_mock.assert_not_awaited()

    identity = {"username": "alice", "is_admin": False, "auth_method": "password"}
    with patch(
        "Backend.subsonic.router.authenticate_subsonic",
        new_callable=AsyncMock,
        return_value=identity,
    ), patch.object(
        MusicDB, "get_smart_playlist", new_callable=AsyncMock, return_value=None
    ) as smart_mock:
        await subsonic_router.get_playlist(_make_request("/rest/getPlaylist", query="id=smart-on-repeat"))
    smart_mock.assert_awaited_once_with("smart-on-repeat", username="alice")

    with patch(
        "Backend.subsonic.router.authenticate_subsonic",
        new_callable=AsyncMock,
        return_value=identity,
    ), patch.object(
        MusicDB, "get_track", new_callable=AsyncMock, return_value={"id": "t1", "title": "Song", "duration": 100}
    ), patch.object(
        MusicDB, "record_playback", new_callable=AsyncMock
    ) as record_mock:
        await subsonic_router.scrobble(_make_request("/rest/scrobble", query="id=t1&id=t2"))
    assert record_mock.await_count == 2
    assert record_mock.await_args_list[0].args[0]["username"] == "alice"


@pytest.mark.asyncio
async def test_verify_api_key_records_failure_on_whitespace():
    subsonic_auth._FAILED_ATTEMPTS.clear()
    ok = await subsonic_auth.verify_api_key("   ", client_ip="198.51.100.7")
    assert ok is False
    assert len(subsonic_auth._FAILED_ATTEMPTS["198.51.100.7"]) == 1


def test_extract_client_ip_skips_trusted_proxies_even_with_xff_in_trusted_headers():
    req = _make_request(
        headers={"x-forwarded-for": "203.0.113.5, 10.0.0.2"},
    )
    req.scope["client"] = ("10.0.0.1", 1234)
    with patch.object(Config, "TRUSTED_PROXY_IPS", {"10.0.0.1", "10.0.0.2"}), patch.object(
        Config, "TRUSTED_PROXY_HEADERS", {"x-forwarded-for"}, create=True
    ):
        assert extract_client_ip(req) == "203.0.113.5"


@pytest.mark.asyncio
async def test_stream_range_finishes_monitor_session_on_early_error():
    analytics_module.ACTIVE_STREAMS.clear()
    sid = StreamMonitor.create_stream_session(
        track={"id": "t1", "title": "T"},
        client_ip="127.0.0.1",
        client_name="Test",
        client_device="Test",
        range_start=0,
        range_end=100,
        total_size=100,
        username="alice",
    )
    streamer = AudioStreamer(MagicMock())
    with patch.object(
        streamer, "get_file_properties", new_callable=AsyncMock, side_effect=FileNotFoundError("gone")
    ), patch.object(MusicDB, "record_playback", new_callable=AsyncMock):
        with pytest.raises(FileNotFoundError):
            async for _ in streamer.stream_range(-100, 1, 0, 10, stream_id=sid):
                pass
    assert sid not in analytics_module.ACTIVE_STREAMS


@pytest.mark.asyncio
async def test_scanner_reset_clears_failures_and_caches_empty_channels():
    mgr = ChannelScanManager()
    mgr._permanent_scan_failures[-100] = {10, 20}
    mgr._scan_failure_attempts[-100] = {10: 3}
    mgr.reset_channel_progress(-100)
    assert -100 not in mgr._permanent_scan_failures
    assert -100 not in mgr._scan_failure_attempts

    invalidate_channel_cache()
    with patch.object(MusicDB, "get_channels", new_callable=AsyncMock, return_value=[]) as get_ch, patch.object(
        Config, "MUSIC_CHANNELS", []
    ):
        assert await get_active_channel_ids() == set()
        assert await get_active_channel_ids() == set()
    assert get_ch.await_count == 1

    client = MagicMock()
    client.get_chat_history = MagicMock(return_value=None)
    client.send_message = AsyncMock(return_value=SimpleNamespace(id=777))
    client.delete_messages = AsyncMock(side_effect=RuntimeError("no delete perm"))
    assert await probe_last_message_id(client, -100) == 777


@pytest.mark.asyncio
async def test_start_client_stops_client_on_cancellation():
    fake_client = MagicMock()
    fake_client.start = AsyncMock()
    fake_client.get_me = AsyncMock(side_effect=asyncio.CancelledError())
    fake_client.stop = AsyncMock()
    with patch("Backend.telegram.clients.Client", return_value=fake_client):
        with pytest.raises(asyncio.CancelledError):
            await clients_module.start_client(1, "123:abc")
    fake_client.stop.assert_awaited_once()


def test_frontend_templates_and_js_regressions():
    root = Path(__file__).resolve().parents[1] / "Backend" / "web"
    app_js = (root / "static" / "js" / "app.js").read_text(encoding="utf-8")
    assert 'onclick="loadSmartPlaylist(' not in app_js
    assert "encodeURIComponent(smartId)" in app_js

    access_html = (root / "templates" / "access_manage.html").read_text(encoding="utf-8")
    assert "/api/users/${encodeURIComponent(username)}" in access_html

    player_html = (root / "templates" / "player.html").read_text(encoding="utf-8")
    assert 'id="modal-new-playlist" class="fixed inset-0 bg-black/80 backdrop-blur-sm z-[90] hidden flex items-center justify-center p-4"' in player_html

    dashboard_html = (root / "templates" / "dashboard.html").read_text(encoding="utf-8")
    settings_html = (root / "templates" / "settings.html").read_text(encoding="utf-8")
    assert "wasScanning" in dashboard_html
    assert "wasScanning" in settings_html


@pytest.mark.asyncio
async def test_resume_incomplete_scans_resumes_interrupted_and_stopped_channels():
    mgr = ChannelScanManager()
    channels = [
        {"channel_id": -1001, "is_active": True, "scan_status": "scanning", "last_scanned_id": 500},
        {"channel_id": -1002, "is_active": True, "scan_status": "stopped", "last_scanned_id": 200},
        {"channel_id": -1003, "is_active": True, "scan_status": "error", "last_scanned_id": 300},
        {"channel_id": -1004, "is_active": True, "scan_status": "paused", "last_scanned_id": 400},
        {"channel_id": -1005, "is_active": True, "scan_status": "cancelled", "last_scanned_id": 400},
        {"channel_id": -1006, "is_active": True, "scan_status": "completed", "last_scanned_id": 1},
        {"channel_id": -1007, "is_active": False, "scan_status": "scanning", "last_scanned_id": 100},
    ]
    with patch.object(MusicDB, "get_channels", new_callable=AsyncMock, return_value=channels), patch.object(
        mgr, "start_scan", new_callable=AsyncMock
    ) as start_mock:
        resumed = await mgr.resume_incomplete_scans()

    assert resumed == [-1001, -1002, -1003]
    assert [call.args[0] for call in start_mock.await_args_list] == [-1001, -1002, -1003]


@pytest.mark.asyncio
async def test_auto_resume_schedules_on_stop_and_cancels_on_pause():
    mgr = ChannelScanManager()
    mgr._auto_resume_channels.add(-1009)
    with patch.object(scanner_module, "AUTO_RESUME_BASE_DELAY_SECONDS", 60.0):
        mgr._schedule_auto_resume(-1009, 500)
        assert -1009 in mgr._auto_resume_tasks
        task = mgr._auto_resume_tasks[-1009]
        mgr.pause_scan(-1009)
        await asyncio.sleep(0)
        assert task.cancelled()
        assert -1009 not in mgr._auto_resume_channels


@pytest.mark.asyncio
async def test_api_stream_audio_single_byte_range_passes_end_byte_zero():
    track = {"id": "tr-1", "channel_id": -100, "message_id": 9, "size": 500000}
    req = _make_request("/api/stream/tr-1", method="GET")
    fake_streamer = MagicMock()

    async def _empty_gen(**_kwargs):
        if False:
            yield b""

    fake_streamer.stream_range = MagicMock(side_effect=lambda **kwargs: _empty_gen(**kwargs))
    with patch.object(bot_module, "streamer", fake_streamer, create=True), patch.object(
        MusicDB, "get_track", new_callable=AsyncMock, return_value=track
    ):
        resp = await web_router.api_stream_audio(req, "tr-1", range_header="bytes=0-0")

    assert resp.status_code == 206
    assert resp.headers["content-length"] == "1"
    assert fake_streamer.stream_range.call_args.kwargs["start_byte"] == 0
    assert fake_streamer.stream_range.call_args.kwargs["end_byte"] == 0


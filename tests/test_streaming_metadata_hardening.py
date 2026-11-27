"""Regression tests for streaming/metadata hardening fixes."""

import asyncio
import io
import struct
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from pyrogram.errors import AuthKeyUnregistered, FloodWait

from Backend.streaming.utils import (
    LRUCache,
    parse_range_header,
    safe_content_disposition,
)


# ---------------------------------------------------------------------------
# Streaming queue / sessions
# ---------------------------------------------------------------------------

def _streamer_with_session(session):
    from Backend.streaming.streamer import AudioStreamer

    streamer = AudioStreamer(MagicMock())
    streamer.client.media_sessions = {2: MagicMock()}
    fake_fid = MagicMock(dc_id=2)
    return streamer, fake_fid, session


@pytest.mark.asyncio
async def test_truncated_stream_wakes_consumer_when_producer_fails():
    from Backend.streaming.streamer import AudioStreamer

    chunk = b"x" * 65536
    calls = 0

    async def fake_send(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return SimpleNamespace(bytes=chunk)
        raise RuntimeError("network died")

    session = MagicMock()
    session.send = AsyncMock(side_effect=fake_send)
    streamer = AudioStreamer(MagicMock())
    streamer.client.media_sessions = {}
    fake_fid = MagicMock(dc_id=2)

    async def consume():
        return b"".join([
            part async for part in streamer.stream_range(
                chat_id=-100111, message_id=1, start_byte=0, end_byte=200000 - 1,
            )
        ])

    with patch.object(streamer, "get_file_properties", AsyncMock(return_value=fake_fid)), \
         patch.object(streamer, "_get_media_session", AsyncMock(return_value=session)), \
         patch("Backend.telegram.clients.select_best_client", return_value=(0, streamer.client)), \
         patch("Backend.telegram.clients.client_failures", {}), \
         patch("Backend.telegram.clients.work_loads", {}), \
         patch("Backend.streaming.streamer.asyncio.sleep", new_callable=AsyncMock), \
         patch("Backend.database.db.MusicDB.get_cached_setting",
               side_effect=lambda key, default=None: 64 if key == "streaming_chunk_size_kb" else default):
        with pytest.raises(IOError, match="incomplete"):
            await asyncio.wait_for(consume(), timeout=3)


@pytest.mark.asyncio
async def test_auth_error_stops_and_evicts_old_media_session():
    from Backend.streaming.streamer import AudioStreamer

    session = MagicMock()
    session.send = AsyncMock(side_effect=AuthKeyUnregistered())
    session.stop = AsyncMock()
    streamer = AudioStreamer(MagicMock())
    # The failing session is the one registered for the dc: it must be the one
    # retired, never an unrelated session another stream installed.
    streamer.client.media_sessions = {2: session}
    fake_fid = MagicMock(dc_id=2)

    async def consume():
        return b"".join([
            part async for part in streamer.stream_range(
                chat_id=-100111, message_id=1, start_byte=0, end_byte=1023,
            )
        ])

    with patch.object(streamer, "get_file_properties", AsyncMock(return_value=fake_fid)), \
         patch.object(streamer, "_get_media_session", AsyncMock(return_value=session)), \
         patch("Backend.telegram.clients.select_best_client", return_value=(0, streamer.client)), \
         patch("Backend.telegram.clients.client_failures", {}), \
         patch("Backend.telegram.clients.work_loads", {}), \
         patch("Backend.streaming.streamer.asyncio.sleep", new_callable=AsyncMock), \
         patch("Backend.database.db.MusicDB.get_cached_setting",
               side_effect=lambda key, default=None: default):
        with pytest.raises(IOError):
            await asyncio.wait_for(consume(), timeout=3)

    session.stop.assert_awaited()
    assert 2 not in streamer.client.media_sessions


@pytest.mark.asyncio
async def test_flood_wait_mentioning_401_is_not_treated_as_auth_failure():
    from Backend.streaming.streamer import AudioStreamer

    session = MagicMock()
    session.send = AsyncMock(side_effect=FloodWait(401))
    streamer = AudioStreamer(MagicMock())
    old_session = MagicMock()
    old_session.stop = AsyncMock()
    streamer.client.media_sessions = {2: old_session}
    fake_fid = MagicMock(dc_id=2)

    async def consume():
        return b"".join([
            part async for part in streamer.stream_range(
                chat_id=-100111, message_id=1, start_byte=0, end_byte=1023,
            )
        ])

    with patch.object(streamer, "get_file_properties", AsyncMock(return_value=fake_fid)), \
         patch.object(streamer, "_get_media_session", AsyncMock(return_value=session)), \
         patch("Backend.telegram.clients.select_best_client", return_value=(0, streamer.client)), \
         patch("Backend.telegram.clients.client_failures", {}), \
         patch("Backend.telegram.clients.work_loads", {}), \
         patch("Backend.streaming.streamer.asyncio.sleep", new_callable=AsyncMock), \
         patch("Backend.database.db.MusicDB.get_cached_setting",
               side_effect=lambda key, default=None: default):
        with pytest.raises(IOError):
            await asyncio.wait_for(consume(), timeout=3)

    old_session.stop.assert_not_awaited()
    assert streamer.client.media_sessions[2] is old_session


@pytest.mark.asyncio
async def test_bad_cached_settings_do_not_break_stream_generator():
    from Backend.streaming.streamer import AudioStreamer

    session = MagicMock()
    session.send = AsyncMock(return_value=SimpleNamespace(bytes=b"a" * 1024))
    streamer = AudioStreamer(MagicMock())
    streamer.client.media_sessions = {}
    fake_fid = MagicMock(dc_id=2)

    with patch.object(streamer, "get_file_properties", AsyncMock(return_value=fake_fid)), \
         patch.object(streamer, "_get_media_session", AsyncMock(return_value=session)), \
         patch("Backend.telegram.clients.select_best_client", return_value=(0, streamer.client)), \
         patch("Backend.telegram.clients.client_failures", {}), \
         patch("Backend.telegram.clients.work_loads", {}), \
         patch("Backend.database.db.MusicDB.get_cached_setting", return_value="not-an-int"):
        out = b"".join([
            part async for part in streamer.stream_range(
                chat_id=-100111, message_id=1, start_byte=0, end_byte=1023,
            )
        ])

    assert out == b"a" * 1024
    # Kurigram owns the timeout, no outer wait_for around session.send.
    assert all("timeout" in call.kwargs for call in session.send.await_args_list)


# ---------------------------------------------------------------------------
# Cache / header helpers
# ---------------------------------------------------------------------------

def test_lru_cache_none_values_membership_and_ttl_purge():
    cache = LRUCache[str, int](max_size=3)
    cache["none"] = None
    assert "none" in cache
    assert cache["none"] is None
    assert cache.get("none", "fallback") is None

    cache["a"] = 1
    cache["b"] = 2
    assert "none" in cache  # membership must not refresh recency
    cache["c"] = 3
    assert "none" not in cache
    assert cache.get("a") == 1

    expiring = LRUCache[str, int](max_size=10, ttl=0.01)
    expiring["old"] = 1
    import time
    time.sleep(0.02)
    assert len(expiring) == 0
    assert "old" not in expiring


def test_malformed_range_and_control_characters_in_disposition():
    with pytest.raises(HTTPException) as exc:
        parse_range_header("bytes=0-100-200", 1000)
    assert exc.value.status_code == 416

    header = safe_content_disposition("song\x00\x01.mp3")
    assert "\x00" not in header
    assert "\x01" not in header


# ---------------------------------------------------------------------------
# Deduplication / tag parsing
# ---------------------------------------------------------------------------

def test_lossless_outranks_high_bitrate_unknown_and_normalization_is_conservative():
    from Backend.metadata.dedupe import canonical_song_id, is_better_candidate, quality_score

    lossless = {"suffix": "flac", "size": 1_000_000, "duration": 200}
    unknown_huge = {"suffix": "", "size": 500_000_000, "duration": 200}
    lossy_huge = {"suffix": "mp3", "size": 500_000_000, "duration": 200}
    assert quality_score(lossless) > quality_score(lossy_huge) > quality_score(unknown_huge)

    assert canonical_song_id("Topic - Song", "Artist", 200) != canonical_song_id("Song", "Artist", 200)
    assert canonical_song_id("Song [FLAC 24bit]", "Artist", 200) == canonical_song_id("Song", "Artist", 200)

    good = {"quality_score": 10, "updated_at": "not-a-number"}
    bad = {"quality_score": 5, "updated_at": 100}
    assert is_better_candidate(good, bad) is True
    assert is_better_candidate({"quality_score": "bad", "updated_at": "x"}, bad) is False


def test_mp4_freeform_peak_and_flac_comments_after_id3():
    from mutagen.id3 import ID3, TIT2
    from Backend.metadata.tags import parse_peak, parse_gain_db, parse_tags_from_buffer

    assert parse_peak(SimpleNamespace(data=b"0.985\x00")) == 0.985
    assert parse_peak(SimpleNamespace(data=b"0.985 dB")) == 0.985
    assert parse_gain_db(SimpleNamespace(data=b"-6.5 dB")) == -6.5

    packed = (44100 << 44) | (1 << 41) | (15 << 36) | 100000
    streaminfo = (
        (4096).to_bytes(2, "big") + (4096).to_bytes(2, "big") + bytes(6)
        + packed.to_bytes(8, "big") + bytes(16)
    )
    entries = [b"TITLE=FlacTitle", b"ARTIST=FlacArtist", b"REPLAYGAIN_TRACK_PEAK=0.750"]
    body = struct.pack("<I", 4) + b"test" + struct.pack("<I", len(entries))
    for entry in entries:
        body += struct.pack("<I", len(entry)) + entry
    flac_bytes = (
        b"fLaC"
        + bytes([0]) + len(streaminfo).to_bytes(3, "big") + streaminfo
        + bytes([4 | 0x80]) + len(body).to_bytes(3, "big") + body
        + b"\xff\xf8" + bytes(64)
    )
    id3 = ID3()
    id3.add(TIT2(encoding=3, text="ID3Title"))
    id3_buf = io.BytesIO()
    id3.save(id3_buf)

    tags = parse_tags_from_buffer(id3_buf.getvalue() + flac_bytes + bytes(200), "song.flac")
    assert tags["title"] == "ID3Title"
    assert tags["artist_name"] == "FlacArtist"
    assert tags["replaygain_track_peak"] == 0.75


# ---------------------------------------------------------------------------
# Analytics / enrichment
# ---------------------------------------------------------------------------

def test_forwarded_headers_are_only_trusted_from_configured_proxies(monkeypatch):
    from Backend.config import Config
    from Backend.streaming.analytics import extract_client_ip

    request = MagicMock()
    request.client = SimpleNamespace(host="192.0.2.10")
    request.headers = {"x-forwarded-for": "203.0.113.5", "cf-connecting-ip": "198.51.100.9"}

    monkeypatch.setattr(Config, "TRUSTED_PROXY_IPS", set())
    assert extract_client_ip(request) == "192.0.2.10"

    monkeypatch.setattr(Config, "TRUSTED_PROXY_IPS", {"192.0.2.10"})
    monkeypatch.delattr(Config, "TRUSTED_PROXY_HEADERS", raising=False)
    # CF-Connecting-IP is ignored by default; the rightmost untrusted XFF hop
    # is the peer that the configured proxy actually saw.
    assert extract_client_ip(request) == "203.0.113.5"


def test_rightmost_untrusted_xff_hop_and_explicit_vendor_header_opt_in(monkeypatch):
    from Backend.config import Config
    from Backend.streaming.analytics import extract_client_ip

    request = MagicMock()
    request.client = SimpleNamespace(host="192.0.2.10")
    request.headers = {
        # Leftmost entries are attacker-controlled; only the rightmost hop is
        # appended by the trusted proxy and can be believed.
        "x-forwarded-for": "198.51.100.77, 203.0.113.5",
        "cf-connecting-ip": "198.51.100.9",
        "x-real-ip": "198.51.100.10",
    }
    monkeypatch.setattr(Config, "TRUSTED_PROXY_IPS", {"192.0.2.10"})
    monkeypatch.delattr(Config, "TRUSTED_PROXY_HEADERS", raising=False)
    assert extract_client_ip(request) == "203.0.113.5"

    # Chained trusted proxies are skipped; the nearest client still wins.
    request.headers["x-forwarded-for"] = "203.0.113.5, 192.0.2.10"
    assert extract_client_ip(request) == "203.0.113.5"

    # Vendor headers are usable only after an explicit operator opt-in.
    monkeypatch.setattr(Config, "TRUSTED_PROXY_HEADERS", {"cf-connecting-ip"}, raising=False)
    request.headers["x-forwarded-for"] = "198.51.100.77, 203.0.113.5"
    assert extract_client_ip(request) == "198.51.100.9"

    # The opt-in also works from the environment without other config edits.
    monkeypatch.delattr(Config, "TRUSTED_PROXY_HEADERS", raising=False)
    monkeypatch.setenv("TRUSTED_PROXY_HEADERS", "CF-Connecting-IP, X-Real-IP")
    assert extract_client_ip(request) == "198.51.100.9"


def test_local_proxy_does_not_hand_rate_limiters_an_exempt_loopback_ip(monkeypatch):
    from Backend.config import Config
    from Backend.streaming.analytics import extract_client_ip, is_loopback_exempt_ip
    from Backend.subsonic.auth import is_exempt_ip

    proxied = MagicMock()
    proxied.client = SimpleNamespace(host="127.0.0.1")
    proxied.headers = {"x-forwarded-for": "203.0.113.5"}

    monkeypatch.setattr(Config, "TRUSTED_PROXY_IPS", set())
    # No trusted proxy: the header cannot be used as an address, and the loopback
    # peer must not be presented as a verified local identity.
    ip = extract_client_ip(proxied)
    assert ip != "127.0.0.1"
    assert not is_loopback_exempt_ip(ip)
    assert not is_exempt_ip(ip)
    assert not is_loopback_exempt_ip(extract_client_ip(None))

    # No forwarding headers either: still fail closed, even from loopback.
    direct = MagicMock()
    direct.client = SimpleNamespace(host="127.0.0.1")
    direct.headers = {}
    direct_ip = extract_client_ip(direct)
    assert direct_ip != "127.0.0.1"
    assert not is_loopback_exempt_ip(direct_ip)
    assert not is_exempt_ip(direct_ip)

    # In-process test clients keep their historical exemption.
    testclient = MagicMock()
    testclient.client = SimpleNamespace(host="testclient")
    testclient.headers = {}
    assert extract_client_ip(testclient) == "testclient"
    assert is_loopback_exempt_ip("testclient")
    assert is_exempt_ip("testclient")

    # Naming the proxy enables header recovery and removes blanket exemption.
    monkeypatch.setattr(Config, "TRUSTED_PROXY_IPS", {"127.0.0.1"})
    assert extract_client_ip(proxied) == "203.0.113.5"
    assert not is_loopback_exempt_ip("127.0.0.1")


def test_untrusted_loopback_forwarding_headers_share_one_stable_bucket(monkeypatch):
    from Backend.config import Config
    from Backend.streaming.analytics import (
        _UNTRUSTED_PROXY_CLIENT,
        extract_client_ip,
        is_loopback_exempt_ip,
    )
    from Backend.subsonic.auth import is_exempt_ip

    monkeypatch.setattr(Config, "TRUSTED_PROXY_IPS", set())

    def request(headers):
        req = MagicMock()
        req.client = SimpleNamespace(host="127.0.0.1")
        req.headers = headers
        return req

    identities = {
        extract_client_ip(request({"x-forwarded-for": value}))
        for value in ("203.0.113.5", "203.0.113.6", "198.51.100.9, 203.0.113.5")
    }
    identities.add(extract_client_ip(request({"cf-connecting-ip": "198.51.100.9"})))
    identities.add(extract_client_ip(request({"X-Forwarded-For": "203.0.113.5"})))
    identities.add(extract_client_ip(request({})))

    # Without a configured proxy no header can be verified: rotating it must
    # neither evade throttling nor mint new rate-limit identities.
    assert identities == {_UNTRUSTED_PROXY_CLIENT}
    assert not is_exempt_ip(_UNTRUSTED_PROXY_CLIENT)
    assert not is_loopback_exempt_ip(_UNTRUSTED_PROXY_CLIENT)


def test_spoofed_forwarding_headers_do_not_grow_failure_map(monkeypatch):
    from Backend.config import Config
    from Backend.subsonic import auth as auth_module
    from Backend.streaming.analytics import _UNTRUSTED_PROXY_CLIENT, extract_client_ip

    monkeypatch.setattr(Config, "TRUSTED_PROXY_IPS", set())
    auth_module.reset_ip_rate_limit()
    try:
        for index in range(auth_module._MAX_FAILURES + 5):
            req = MagicMock()
            req.client = SimpleNamespace(host="127.0.0.1")
            req.headers = {"x-forwarded-for": f"203.0.113.{index}"}
            auth_module.record_auth_failure(extract_client_ip(req))

        assert list(auth_module._FAILED_ATTEMPTS) == [_UNTRUSTED_PROXY_CLIENT]
        assert len(auth_module._FAILED_ATTEMPTS[_UNTRUSTED_PROXY_CLIENT]) == auth_module._MAX_FAILURES + 5
        assert auth_module.is_ip_rate_limited(_UNTRUSTED_PROXY_CLIENT)
    finally:
        auth_module.reset_ip_rate_limit()


@pytest.mark.asyncio
async def test_history_task_keeps_strong_reference_until_done():
    from Backend.database.db import MusicDB
    from Backend.streaming import analytics

    gate = asyncio.Event()

    async def slow_record(entry):
        await gate.wait()

    with patch.object(MusicDB, "record_playback", new_callable=AsyncMock, side_effect=slow_record):
        sid = analytics.StreamMonitor.create_stream_session(
            {"id": "track-1"}, client_ip="192.0.2.1",
        )
        analytics.ACTIVE_STREAMS[sid]["bytes_streamed"] = 600 * 1024
        analytics.StreamMonitor.finish_stream(sid)
        assert analytics._HISTORY_TASKS
        gate.set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not analytics._HISTORY_TASKS


class _FakeCollection:
    def __init__(self):
        self.docs = {}

    @staticmethod
    def _key(query):
        return str(sorted((query or {}).items()))

    async def find_one(self, query):
        return self.docs.get(self._key(query))

    async def update_one(self, query, update, upsert=False):
        self.docs[self._key(query)] = dict(update.get("$set", {}))


class _FakeResponse:
    def __init__(self, payload=None, status_code=200):
        self.payload = payload
        self.status_code = status_code

    def json(self):
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload


class _FakeClient:
    def __init__(self, handler):
        self.handler = handler

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, url, **kwargs):
        return await self.handler(url, **kwargs)


def _fake_db():
    return SimpleNamespace(
        lyrics=_FakeCollection(), artists=_FakeCollection(), albums=_FakeCollection(),
    )


@pytest.mark.asyncio
async def test_lyrics_single_flight_and_cache_key_uniqueness():
    from Backend.database import db as db_module
    from Backend.metadata import enricher
    from Backend.metadata.enricher import (
        LyricsEngine,
        _legacy_lyrics_key,
        _lyrics_cache_key,
    )

    fake_db = _fake_db()
    calls = 0

    async def handler(url, **kwargs):
        nonlocal calls
        if "lrclib.net/api/get" in url:
            calls += 1
            await asyncio.sleep(0.02)
            return _FakeResponse({"plainLyrics": "hello"})
        return _FakeResponse({})

    with patch.object(db_module, "_db", fake_db), \
         patch.object(enricher.httpx, "AsyncClient", lambda *a, **kw: _FakeClient(handler)):
        first, second = await asyncio.gather(
            LyricsEngine.get_lyrics("Artist", "Title"),
            LyricsEngine.get_lyrics("Artist", "Title"),
        )

    assert calls == 1
    assert first == second
    assert first["plain_lyrics"] == "hello"
    assert not enricher._API_LOCKS
    assert _lyrics_cache_key("A_B", "C") != _lyrics_cache_key("A", "B_C")
    assert _legacy_lyrics_key("A_B", "C") == _legacy_lyrics_key("A", "B_C")


@pytest.mark.asyncio
async def test_malformed_upstream_json_does_not_raise():
    from Backend.database import db as db_module
    from Backend.metadata import enricher
    from Backend.metadata.enricher import LyricsEngine

    fake_db = _fake_db()

    async def handler(url, **kwargs):
        return _FakeResponse(ValueError("not json"))

    with patch.object(db_module, "_db", fake_db), \
         patch.object(enricher.httpx, "AsyncClient", lambda *a, **kw: _FakeClient(handler)):
        result = await LyricsEngine.get_lyrics("Artist", "Title")

    assert result["plain_lyrics"] == ""
    assert not fake_db.lyrics.docs  # malformed responses must stay retryable


@pytest.mark.asyncio
async def test_lyrics_transport_failure_is_not_cached():
    from Backend.database import db as db_module
    from Backend.metadata import enricher
    from Backend.metadata.enricher import LyricsEngine

    fake_db = _fake_db()

    async def failing(url, **kwargs):
        raise RuntimeError("upstream timeout")

    with patch.object(db_module, "_db", fake_db), \
         patch.object(enricher.httpx, "AsyncClient", lambda *a, **kw: _FakeClient(failing)):
        assert (await LyricsEngine.get_lyrics("Artist", "Title"))["plain_lyrics"] == ""
    assert not fake_db.lyrics.docs

    async def found(url, **kwargs):
        return _FakeResponse({"plainLyrics": "retried lyrics"})

    with patch.object(db_module, "_db", fake_db), \
         patch.object(enricher.httpx, "AsyncClient", lambda *a, **kw: _FakeClient(found)):
        assert (await LyricsEngine.get_lyrics("Artist", "Title"))["plain_lyrics"] == "retried lyrics"
    assert fake_db.lyrics.docs  # the retry result is cached


@pytest.mark.asyncio
async def test_lyrics_negative_cache_requires_definite_not_found():
    from Backend.database import db as db_module
    from Backend.metadata import enricher
    from Backend.metadata.enricher import LyricsEngine, _lyrics_cache_key

    fake_db = _fake_db()

    async def search_down(url, **kwargs):
        if "api/get" in url:
            return _FakeResponse(None, status_code=404)
        raise RuntimeError("search unavailable")

    with patch.object(db_module, "_db", fake_db), \
         patch.object(enricher.httpx, "AsyncClient", lambda *a, **kw: _FakeClient(search_down)):
        assert (await LyricsEngine.get_lyrics("Artist", "Title"))["plain_lyrics"] == ""
    assert not fake_db.lyrics.docs

    async def confirmed_miss(url, **kwargs):
        if "api/get" in url:
            return _FakeResponse(None, status_code=404)
        return _FakeResponse([])  # search completed, no matching candidate

    with patch.object(db_module, "_db", fake_db), \
         patch.object(enricher.httpx, "AsyncClient", lambda *a, **kw: _FakeClient(confirmed_miss)):
        await LyricsEngine.get_lyrics("Artist", "Title")
    assert _lyrics_cache_key("Artist", "Title") in str(fake_db.lyrics.docs)

    async def no_upstream(url, **kwargs):
        raise AssertionError("definite miss should be served from cache")

    with patch.object(db_module, "_db", fake_db), \
         patch.object(enricher.httpx, "AsyncClient", lambda *a, **kw: _FakeClient(no_upstream)):
        assert (await LyricsEngine.get_lyrics("Artist", "Title"))["plain_lyrics"] == ""


@pytest.mark.asyncio
async def test_api_semaphore_bounds_each_request_not_whole_fanout(monkeypatch):
    from Backend.database import db as db_module
    from Backend.metadata import enricher
    from Backend.metadata.enricher import MetadataEngine

    order = []

    class TrackingSemaphore(asyncio.Semaphore):
        def __init__(self, value):
            super().__init__(value)
            self.max_requests_per_hold = 0
            self._start_len = 0

        async def __aenter__(self):
            await super().__aenter__()
            self._start_len = len(order)
            return self

        async def __aexit__(self, *exc):
            held = len(order) - self._start_len
            self.max_requests_per_hold = max(self.max_requests_per_hold, held)
            return await super().__aexit__(*exc)

    semaphore = TrackingSemaphore(1)
    monkeypatch.setattr(enricher, "_API_SEMAPHORE", semaphore)

    async def handler(url, **kwargs):
        params = kwargs.get("params") or {}
        who = "First" if "First" in f"{url} {params}" else "Second"
        if "deezer" in url:
            provider = "deezer"
        elif "itunes" in url:
            provider = "itunes"
        elif "wikipedia" in url:
            provider = "wiki"
        else:
            provider = "mb"
        order.append(f"{who}:{provider}")
        await asyncio.sleep(0)
        return _FakeResponse({"data": [], "artists": [], "results": []})

    with patch.object(db_module, "_db", _fake_db()), \
         patch.object(enricher.httpx, "AsyncClient", lambda *a, **kw: _FakeClient(handler)):
        await asyncio.gather(
            MetadataEngine.get_artist_details("First"),
            MetadataEngine.get_artist_details("Second"),
        )

    # A permit may cover only one HTTP call, and another fan-out can use it
    # while the first one is still working through its providers.
    assert semaphore.max_requests_per_hold == 1
    assert order.index("Second:deezer") < order.index("First:mb")


@pytest.mark.asyncio
async def test_partial_artist_enrichment_is_not_marked_complete():
    from Backend.database import db as db_module
    from Backend.metadata import enricher
    from Backend.metadata.enricher import MetadataEngine

    fake_db = _fake_db()

    async def handler(url, **kwargs):
        if "wikipedia.org" in url:
            return _FakeResponse({"extract": "A short biography"})
        return _FakeResponse({"data": [], "artists": [], "results": []})

    with patch.object(db_module, "_db", fake_db), \
         patch.object(enricher.httpx, "AsyncClient", lambda *a, **kw: _FakeClient(handler)):
        result = await MetadataEngine.get_artist_details("Artist")

    assert result["biography"] == "A short biography"
    saved = fake_db.artists.docs[str(sorted({"name": "Artist"}.items()))]
    assert saved["enriched"] is False
    assert saved["enriched_failed_at"] > 0


@pytest.mark.asyncio
async def test_partial_enrichment_preserves_saved_artwork_during_cooldown():
    from Backend.database import db as db_module
    from Backend.metadata import enricher
    from Backend.metadata.enricher import MetadataEngine

    fake_db = _fake_db()

    async def handler(url, **kwargs):
        if "api.deezer.com/search/artist" in url:
            return _FakeResponse({"data": [{"picture_xl": "https://cdn.example.test/artist.jpg"}]})
        if "api.deezer.com/search/album" in url:
            return _FakeResponse({"data": [{"cover_xl": "https://cdn.example.test/album.jpg"}]})
        return _FakeResponse({"data": [], "artists": [], "releases": [], "results": []})

    with patch.object(db_module, "_db", fake_db), \
         patch.object(enricher.httpx, "AsyncClient", lambda *a, **kw: _FakeClient(handler)):
        first_artist = await MetadataEngine.get_artist_details("Indy Artist")
        second_artist = await MetadataEngine.get_artist_details("Indy Artist")
        first_album = await MetadataEngine.get_album_details("Indy Album", "Indy Artist")
        second_album = await MetadataEngine.get_album_details("Indy Album", "Indy Artist")

    assert first_artist["largeImageUrl"] == "https://cdn.example.test/artist.jpg"
    assert second_artist["largeImageUrl"] == "https://cdn.example.test/artist.jpg"
    assert first_album["largeImageUrl"] == "https://cdn.example.test/album.jpg"
    assert second_album["largeImageUrl"] == "https://cdn.example.test/album.jpg"


def test_single_flight_keys_are_collision_safe():
    from Backend.metadata.enricher import (
        _album_key,
        _artist_key,
        _artwork_key,
        _lyrics_cache_key,
    )

    assert _lyrics_cache_key("A\x1fB", "C") != _lyrics_cache_key("A", "B\x1fC")
    assert _album_key("A\x1fB", "C") != _album_key("A", "B\x1fC")
    assert _artwork_key("A", "B\x1fC", "D") != _artwork_key("A\x1fB", "C", "D")
    assert _artist_key("A\x1fB") != _artist_key("A")


@pytest.mark.asyncio
async def test_single_flight_map_is_bounded_and_releases_entries(monkeypatch):
    from Backend.database import db as db_module
    from Backend.metadata import enricher
    from Backend.metadata.enricher import LyricsEngine

    monkeypatch.setattr(enricher, "_API_LOCKS", LRUCache(maxsize=3))
    gate = asyncio.Event()
    started = asyncio.Event()
    calls = 0

    async def slow(url, **kwargs):
        nonlocal calls
        calls += 1
        if calls >= 3:
            started.set()
        await gate.wait()
        return _FakeResponse({"plainLyrics": "hello"})

    with patch.object(db_module, "_db", _fake_db()), \
         patch.object(enricher.httpx, "AsyncClient", lambda *a, **kw: _FakeClient(slow)):
        tasks = [
            asyncio.create_task(LyricsEngine.get_lyrics(f"Artist{i}", "Title"))
            for i in range(4)
        ]
        await asyncio.wait_for(started.wait(), timeout=2)
        await asyncio.sleep(0)  # let the fourth lookup try to register
        # Busy flights are never evicted, and the hard cap is never exceeded.
        assert len(enricher._API_LOCKS) <= 3
        gate.set()
        await asyncio.gather(*tasks)

    assert len(enricher._API_LOCKS) == 0


@pytest.mark.asyncio
async def test_single_flight_never_evicts_an_entry_with_callers(monkeypatch):
    from Backend.database import db as db_module
    from Backend.metadata import enricher
    from Backend.metadata.enricher import LyricsEngine

    # maxsize=1 makes the old eviction race deterministic: a second key used
    # to drop the in-flight flight, allowing a duplicate lookup for key A.
    monkeypatch.setattr(enricher, "_API_LOCKS", LRUCache(maxsize=1))
    gate = asyncio.Event()
    started = {}
    calls = {"ArtistA": 0, "ArtistB": 0}

    async def slow(url, **kwargs):
        name = kwargs.get("params", {}).get("artist_name")
        calls[name] += 1
        started[name] = True
        await gate.wait()
        return _FakeResponse({"plainLyrics": name})

    with patch.object(db_module, "_db", _fake_db()), \
         patch.object(enricher.httpx, "AsyncClient", lambda *a, **kw: _FakeClient(slow)):
        first = asyncio.create_task(LyricsEngine.get_lyrics("ArtistA", "Title"))
        for _ in range(5):
            await asyncio.sleep(0)
        assert started.get("ArtistA")

        other = asyncio.create_task(LyricsEngine.get_lyrics("ArtistB", "Title"))
        for _ in range(5):
            await asyncio.sleep(0)
        assert started.get("ArtistB")

        duplicate = asyncio.create_task(LyricsEngine.get_lyrics("ArtistA", "Title"))
        for _ in range(5):
            await asyncio.sleep(0)
        # The duplicate waits on the original flight instead of starting a new one.
        assert calls == {"ArtistA": 1, "ArtistB": 1}

        gate.set()
        results = await asyncio.gather(first, other, duplicate)

    assert calls == {"ArtistA": 1, "ArtistB": 1}
    assert results[0] == results[2]
    assert not enricher._API_LOCKS


def test_insert_flight_enforces_hard_cap_without_evicting_busy_entries(monkeypatch):
    from Backend.metadata import enricher

    monkeypatch.setattr(enricher, "_API_LOCKS", LRUCache(maxsize=1))
    busy = enricher._Flight()
    busy.users = 1
    assert enricher._insert_flight("busy", busy) is True

    # Every slot is busy: no new key may be inserted or evict the live flight.
    assert enricher._insert_flight("other", enricher._Flight()) is False
    assert len(enricher._API_LOCKS) == 1
    assert enricher._API_LOCKS.get("busy") is busy

    # An idle slot may be reused, still without exceeding the cap.
    busy.users = 0
    replacement = enricher._Flight()
    assert enricher._insert_flight("replacement", replacement) is True
    assert len(enricher._API_LOCKS) == 1
    assert enricher._API_LOCKS.get("replacement") is replacement


@pytest.mark.asyncio
async def test_burst_of_unique_busy_keys_cannot_grow_single_flight_map(monkeypatch):
    from Backend.database import db as db_module
    from Backend.metadata import enricher
    from Backend.metadata.enricher import LyricsEngine, _lyrics_key

    monkeypatch.setattr(enricher, "_API_LOCKS", LRUCache(maxsize=2))
    # Module-level asyncio primitives bind to the first loop that uses them;
    # give this test a fresh one so earlier tests' loops cannot leak in.
    monkeypatch.setattr(enricher, "_API_SEMAPHORE", asyncio.Semaphore(3))
    gate = asyncio.Event()
    two_started = asyncio.Event()
    calls = {}

    async def slow(url, **kwargs):
        name = kwargs.get("params", {}).get("artist_name")
        calls[name] = calls.get(name, 0) + 1
        if len(calls) >= 2:
            two_started.set()
        await gate.wait()
        return _FakeResponse({"plainLyrics": name})

    with patch.object(db_module, "_db", _fake_db()), \
         patch.object(enricher.httpx, "AsyncClient", lambda *a, **kw: _FakeClient(slow)):
        tasks = [
            asyncio.create_task(LyricsEngine.get_lyrics(f"Artist{i}", "Title"))
            for i in range(6)
        ]
        await asyncio.wait_for(two_started.wait(), timeout=2)
        await asyncio.sleep(0)  # let the remaining five keys try to register
        assert len(enricher._API_LOCKS) <= 2
        assert set(enricher._API_LOCKS.keys()) <= {
            _lyrics_key("Artist0", "Title"), _lyrics_key("Artist1", "Title")
        }

        # The capped flights are still shared; overflow callers still succeed.
        duplicate = asyncio.create_task(LyricsEngine.get_lyrics("Artist0", "Title"))
        first_flight = None
        for _ in range(10):
            await asyncio.sleep(0)
            first_flight = enricher._API_LOCKS.get(_lyrics_key("Artist0", "Title"))
            if first_flight is not None and first_flight.users >= 2:
                break
        assert first_flight is not None and first_flight.users >= 2
        assert set(enricher._API_LOCKS.keys()) <= {
            _lyrics_key("Artist0", "Title"), _lyrics_key("Artist1", "Title")
        }
        gate.set()
        results = await asyncio.wait_for(asyncio.gather(*tasks, duplicate), timeout=2)

    assert calls["Artist0"] == 1
    assert results[0] == results[-1]
    assert all(calls.get(f"Artist{i}") == 1 for i in range(6)), calls
    assert not enricher._API_LOCKS


def test_active_streams_are_bounded_and_finish_stays_balanced(monkeypatch):
    from Backend.streaming import analytics

    monkeypatch.setattr(analytics, "MAX_ACTIVE_STREAMS", 3)
    monkeypatch.setattr(analytics.StreamMonitor, "ensure_cleaner_started", staticmethod(lambda: None))
    analytics.ACTIVE_STREAMS.clear()
    analytics.RECENT_STREAMS.clear()
    try:
        ids = []
        for i in range(3):
            sid = analytics.StreamMonitor.create_stream_session({"id": str(i)})
            analytics.ACTIVE_STREAMS[sid]["start_time"] = float(i)
            ids.append(sid)
        newest = analytics.StreamMonitor.create_stream_session({"id": "new"})

        assert len(analytics.ACTIVE_STREAMS) == 3
        assert ids[0] not in analytics.ACTIVE_STREAMS  # oldest evicted
        assert set(ids[1:]) | {newest} == set(analytics.ACTIVE_STREAMS)

        analytics.StreamMonitor.finish_stream(newest)
        assert len(analytics.ACTIVE_STREAMS) == 2
        assert newest not in analytics.ACTIVE_STREAMS
        # A large/slow stream can pause for minutes between chunks; the hard
        # bound above, not a short idle timeout, limits abandoned sessions.
        assert analytics.STALE_THRESHOLD_SECONDS >= 600
    finally:
        analytics.ACTIVE_STREAMS.clear()
        analytics.RECENT_STREAMS.clear()


def test_evicted_stream_is_finalized_instead_of_losing_its_monitor(monkeypatch):
    from Backend.streaming import analytics

    monkeypatch.setattr(analytics, "MAX_ACTIVE_STREAMS", 2)
    monkeypatch.setattr(analytics.StreamMonitor, "ensure_cleaner_started", staticmethod(lambda: None))
    analytics.ACTIVE_STREAMS.clear()
    analytics.RECENT_STREAMS.clear()
    try:
        first = analytics.StreamMonitor.create_stream_session({"id": "first"})
        second = analytics.StreamMonitor.create_stream_session({"id": "second"})
        analytics.ACTIVE_STREAMS[first]["start_time"] = 1.0
        analytics.ACTIVE_STREAMS[second]["start_time"] = 2.0
        analytics.ACTIVE_STREAMS[first]["bytes_streamed"] = 600 * 1024

        third = analytics.StreamMonitor.create_stream_session({"id": "third"})

        assert len(analytics.ACTIVE_STREAMS) == 2
        assert first not in analytics.ACTIVE_STREAMS
        assert {second, third} == set(analytics.ACTIVE_STREAMS)
        finalized = analytics.RECENT_STREAMS[0]
        assert finalized["stream_id"] == first
        assert finalized["status"] == "evicted"
        assert "end_time" in finalized

        # finish_stream stays idempotent after an eviction.
        analytics.StreamMonitor.finish_stream(first)
        assert len(analytics.RECENT_STREAMS) == 1
    finally:
        analytics.ACTIVE_STREAMS.clear()
        analytics.RECENT_STREAMS.clear()


@pytest.mark.asyncio
async def test_head_era_hashed_lyrics_cache_entry_is_migrated():
    from Backend.database import db as db_module
    from Backend.metadata import enricher
    from Backend.metadata.enricher import (
        LyricsEngine,
        _head_era_lyrics_key,
        _lyrics_cache_key,
    )

    fake_db = _fake_db()
    old_id = _head_era_lyrics_key("Artist", "Title")
    fake_db.lyrics.docs[str(sorted({"_id": old_id}.items()))] = {
        "_id": old_id,
        "plain_lyrics": "legacy cached lyrics",
        "is_synced": False,
        "synced_lyrics": "",
        "structured_lines": [],
        "created_at": time.time(),
    }

    async def no_upstream(url, **kwargs):
        raise AssertionError("HEAD-era cache hit must not call LRCLIB")

    with patch.object(db_module, "_db", fake_db), \
         patch.object(enricher.httpx, "AsyncClient", lambda *a, **kw: _FakeClient(no_upstream)):
        result = await LyricsEngine.get_lyrics("Artist", "Title")

    assert result["plain_lyrics"] == "legacy cached lyrics"
    migrated_id = _lyrics_cache_key("Artist", "Title")
    assert str(sorted({"_id": migrated_id}.items())) in fake_db.lyrics.docs

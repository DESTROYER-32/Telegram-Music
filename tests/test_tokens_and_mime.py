import time

import pytest

from Backend.database.db import MusicDB
from Backend.streaming.utils import normalize_audio_mime


def test_normalize_audio_mime():
    # Standard extensions
    assert normalize_audio_mime("song.flac") == "audio/flac"
    assert normalize_audio_mime("track.mp3") == "audio/mpeg"
    assert normalize_audio_mime("audio.m4a") == "audio/mp4"
    assert normalize_audio_mime("sound.ogg") == "audio/ogg"
    assert normalize_audio_mime("recording.wav") == "audio/wav"

    # Non-standard Telegram document MIME types
    assert normalize_audio_mime("track.flac", raw_mime="application/octet-stream") == "audio/flac"
    assert normalize_audio_mime("track.flac", raw_mime="audio/x-flac") == "audio/flac"
    assert normalize_audio_mime("unknown_file", raw_mime="audio/x-flac") == "audio/flac"
    assert normalize_audio_mime("unknown_file", raw_mime="audio/x-m4a") == "audio/mp4"
    assert normalize_audio_mime("song.mp3", raw_mime="application/octet-stream") == "audio/mpeg"


def test_normalize_audio_mime_edges():
    # A known extension wins over a misleading Telegram MIME type.
    assert normalize_audio_mime("track.FLAC", raw_mime="audio/mpeg") == "audio/flac"
    assert normalize_audio_mime("track.mp3", raw_mime="video/mp4") == "audio/mpeg"
    # Vendor-spelled audio types are preserved when no extension matches.
    assert normalize_audio_mime("binary_blob", raw_mime="AUDIO/X-WAV") == "audio/wav"
    assert normalize_audio_mime("binary_blob", raw_mime="audio/opus") == "audio/ogg"
    assert normalize_audio_mime("binary_blob", raw_mime="audio/aac") == "audio/mp4"
    # Non-audio input must not be advertised as playable audio.
    assert normalize_audio_mime("notes.txt", raw_mime="text/plain") == "application/octet-stream"
    assert normalize_audio_mime("mystery") == "application/octet-stream"


def _token(
    *,
    daily_bytes: int = 0,
    monthly_bytes: int = 0,
    daily_limit_gb: float = 1.0,
    monthly_limit_gb: float = 2.0,
    is_active: bool = True,
    expires_at: float | None = None,
) -> dict:
    return {
        "token": "test_token_123",
        "is_active": is_active,
        "is_admin": False,
        "expires_at": expires_at,
        "daily_limit_gb": daily_limit_gb,
        "monthly_limit_gb": monthly_limit_gb,
        "usage": {"daily_bytes": daily_bytes, "monthly_bytes": monthly_bytes},
    }


def test_token_quota_reason_checks_limits_and_boundaries():
    gib = 1024**3
    now = 1_700_000_000.0

    # 500 MB used of a 1 GB daily limit still permits a 100 MB reservation.
    token = _token(daily_bytes=500 * 1024**2, monthly_bytes=gib)
    assert MusicDB._token_quota_reason(token, now, 100 * 1024**2) == ""

    # The same token cannot reserve another full gigabyte.
    assert MusicDB._token_quota_reason(token, now, gib) == "daily_limit_exceeded"

    # Monthly limits are enforced independently of daily usage.
    assert (
        MusicDB._token_quota_reason(_token(monthly_bytes=2 * gib), now, 1)
        == "monthly_limit_exceeded"
    )

    # A reservation that exactly reaches a limit is allowed; one more byte is not.
    at_boundary = _token(daily_bytes=gib - 1, monthly_bytes=2 * gib - 1)
    assert MusicDB._token_quota_reason(at_boundary, now, 1) == ""
    assert MusicDB._token_quota_reason(at_boundary, now, 2) == "daily_limit_exceeded"
    monthly_boundary = _token(daily_bytes=0, monthly_bytes=2 * gib - 1)
    assert MusicDB._token_quota_reason(monthly_boundary, now, 1) == ""
    assert (
        MusicDB._token_quota_reason(monthly_boundary, now, 2) == "monthly_limit_exceeded"
    )

    # Disabled or expired tokens fail before bandwidth is considered.
    assert MusicDB._token_quota_reason(_token(is_active=False), now, 1) == "invalid_token"
    assert (
        MusicDB._token_quota_reason(_token(expires_at=now - 1), now, 1) == "expired"
    )
    assert MusicDB._token_quota_reason(None, now, 1) == "invalid_token"

    # Negative or missing reservations cannot consume quota.
    assert MusicDB._token_quota_reason(at_boundary, now, -1) == ""
    assert MusicDB._token_quota_reason(at_boundary, now) == ""

    # Zero-valued limits mean unlimited quota.
    unlimited = _token(
        daily_bytes=10 * gib,
        monthly_bytes=10 * gib,
        daily_limit_gb=0,
        monthly_limit_gb=0,
    )
    assert MusicDB._token_quota_reason(unlimited, now, gib) == ""


@pytest.mark.asyncio
async def test_verify_token_access_enforces_expiry_and_quotas(monkeypatch):
    gib = 1024**3
    token = _token()

    async def fake_get_api_token(_token_str):
        return token

    monkeypatch.setattr(MusicDB, "get_api_token", fake_get_api_token)

    result = await MusicDB.verify_token_access("test_token_123")
    assert result["valid"] is True
    assert result["token"]["token"] == "test_token_123"

    token["usage"]["daily_bytes"] = gib
    result = await MusicDB.verify_token_access("test_token_123")
    assert result["valid"] is False
    assert result["reason"] == "daily_limit_exceeded"
    assert result["token"]["token"] == "test_token_123"

    token["usage"]["daily_bytes"] = 0
    token["usage"]["monthly_bytes"] = 2 * gib
    result = await MusicDB.verify_token_access("test_token_123")
    assert result["valid"] is False
    assert result["reason"] == "monthly_limit_exceeded"
    assert result["token"]["token"] == "test_token_123"

    token["usage"]["monthly_bytes"] = 0
    token["expires_at"] = time.time() - 1
    result = await MusicDB.verify_token_access("test_token_123")
    assert result["valid"] is False
    assert result["reason"] == "expired"
    assert result["token"]["token"] == "test_token_123"

    token["expires_at"] = None
    token["is_active"] = False
    result = await MusicDB.verify_token_access("test_token_123")
    assert result == {"valid": False, "reason": "invalid_token"}

    async def missing_token(_token_str):
        return None

    monkeypatch.setattr(MusicDB, "get_api_token", missing_token)
    result = await MusicDB.verify_token_access("absent_token")
    assert result == {"valid": False, "reason": "invalid_token"}


@pytest.mark.asyncio
async def test_verify_token_access_applies_quotas_to_admin_tokens(monkeypatch):
    """Admin tokens are not exempt from expiry or bandwidth limits."""
    gib = 1024**3
    token = _token(daily_bytes=gib)
    token["is_admin"] = True

    async def fake_get_api_token(_token_str):
        return token

    monkeypatch.setattr(MusicDB, "get_api_token", fake_get_api_token)

    result = await MusicDB.verify_token_access("test_token_123")
    assert result["valid"] is False
    assert result["reason"] == "daily_limit_exceeded"

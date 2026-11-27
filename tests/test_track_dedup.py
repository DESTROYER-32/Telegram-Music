import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from Backend.database import db as db_module
from Backend.database.db import MusicDB
from Backend.metadata.dedupe import (
    canonical_song_id,
    quality_info,
    quality_score,
)


class FakeCursor:
    def __init__(self, docs):
        self.docs = docs

    def sort(self, *args, **kwargs):
        return self

    def skip(self, *args, **kwargs):
        return self

    def limit(self, *args, **kwargs):
        return self

    async def to_list(self, length=None):
        if length is None:
            return list(self.docs)
        return list(self.docs[:length])


def make_track(track_id, suffix, size, canonical_id, **extra):
    doc = {
        "id": track_id,
        "title": "Song",
        "artist_name": "Artist",
        "duration": 200,
        "size": size,
        "suffix": suffix,
        "canonical_id": canonical_id,
        "updated_at": 100,
    }
    doc.update(extra)
    doc.update(quality_info(doc))
    return doc


def test_canonical_song_id_ignores_quality_suffixes():
    flac = canonical_song_id("Song [FLAC 24bit]", "Artist", 200, "Artist - Song [FLAC].flac")
    mp3 = canonical_song_id("Song (320kbps)", "Artist", 201, "Artist - Song.mp3")
    other = canonical_song_id("Different Song", "Artist", 200)

    assert flac == mp3
    assert flac != other


def test_non_finite_tag_numbers_do_not_break_dedupe():
    # Telegram tags are untrusted text: NaN/Inf must not raise in canonical IDs
    # or quality estimates.
    baseline = quality_score({"suffix": "mp3", "size": 0, "duration": 200})
    for value in ("nan", "inf", "-inf", float("nan")):
        assert canonical_song_id("Song", "Artist", value)
        assert quality_score({"suffix": "mp3", "size": value, "duration": 200}) == baseline
        assert quality_score({"suffix": "mp3", "size": 1000, "duration": value}) == baseline
        assert quality_info({"title": "Song", "artist_name": "Artist", "duration": value})["quality_score"] > 0


def test_quality_score_prefers_lossless_and_higher_bitrate():
    flac = {"suffix": "flac", "size": 20_000_000, "duration": 200}
    mp3_high = {"suffix": "mp3", "size": 8_000_000, "duration": 200}
    mp3_low = {"suffix": "mp3", "size": 3_000_000, "duration": 200}

    assert quality_score(flac) > quality_score(mp3_high) > quality_score(mp3_low)


def test_dedupe_docs_keeps_best_variant_in_first_position():
    canonical = "canonical-1"
    low = make_track("low", "mp3", 3_000_000, canonical, updated_at=130)
    high = make_track("high", "flac", 20_000_000, canonical, updated_at=100)
    other = make_track("other", "mp3", 4_000_000, "canonical-2")

    result = MusicDB._dedupe_docs([low, other, high])

    assert [doc["id"] for doc in result] == ["high", "other"]


def test_dedupe_docs_attaches_compact_variants_for_stream_switching():
    canonical = "canonical-1"
    low = make_track("low", "mp3", 3_000_000, canonical)
    high = make_track("high", "flac", 20_000_000, canonical)

    result = MusicDB._dedupe_docs([low, high])
    variants = result[0]["variants"]

    assert result[0]["id"] == "high"
    assert [variant["id"] for variant in variants] == ["high", "low"]
    assert variants[0]["quality_tier"] == "lossless"
    assert variants[1]["quality_tier"] == "lossy"
    assert variants[0]["estimated_bitrate"] > variants[1]["estimated_bitrate"]
    assert set(variants[0]) <= {
        "id", "suffix", "size", "duration", "estimated_bitrate",
        "quality_score", "quality_tier", "quality_label",
    }


@pytest.mark.asyncio
async def test_upsert_track_stores_canonical_identity():
    data = {
        "channel_id": -100,
        "message_id": 7,
        "title": "Song [FLAC]",
        "artist_name": "Artist",
        "album_name": "Singles",
        "duration": 200,
        "size": 20_000_000,
        "suffix": "flac",
        "file_name": "Artist - Song.flac",
    }
    mock_db = MagicMock()
    mock_db.tracks.update_one = AsyncMock()
    mock_db.artists.update_one = AsyncMock()
    mock_db.albums.update_one = AsyncMock()

    original_db = db_module._db
    db_module._db = mock_db
    try:
        with patch.object(MusicDB, "refresh_canonical_best", new_callable=AsyncMock) as refresh:
            track_id = await MusicDB.upsert_track(data)
    finally:
        db_module._db = original_db

    saved = mock_db.tracks.update_one.call_args.args[1]["$set"]
    assert saved["canonical_id"] == canonical_song_id("Song", "Artist", 200)
    assert saved["quality_tier"] == "lossless"
    assert saved["estimated_bitrate"] > 0
    assert saved["id"] == track_id
    refresh.assert_awaited_once_with(saved["canonical_id"])


@pytest.mark.asyncio
async def test_get_tracks_by_ids_resolves_to_best_quality():
    canonical = make_track("canonical", "mp3", 3_000_000, "song-1")
    low = dict(canonical, id="low", suffix="mp3", size=3_000_000)
    low.update(quality_info(low))
    high = dict(canonical, id="high", suffix="flac", size=20_000_000)
    high.update(quality_info(high))

    mock_db = MagicMock()

    def fake_find(query, projection=None):
        if query.get("is_best"):
            return FakeCursor([high])
        return FakeCursor([low])

    mock_db.tracks.find = MagicMock(side_effect=fake_find)
    original_db = db_module._db
    db_module._db = mock_db
    try:
        result = await MusicDB.get_tracks_by_ids(["low"])
    finally:
        db_module._db = original_db

    assert len(result) == 1
    assert result[0]["id"] == "high"


@pytest.mark.asyncio
async def test_resolve_track_ids_maps_legacy_id_to_best_variant():
    canonical = make_track("high", "flac", 20_000_000, "song-1")
    low = dict(canonical, id="low", suffix="mp3", size=3_000_000)
    low.update(quality_info(low))

    mock_db = MagicMock()
    mock_db.tracks.find = MagicMock(return_value=FakeCursor([low]))
    original_db = db_module._db
    db_module._db = mock_db
    try:
        with patch.object(MusicDB, "_best_docs_for", new_callable=AsyncMock, return_value=[canonical]):
            resolved = await MusicDB.resolve_track_ids(["low", "missing"])
    finally:
        db_module._db = original_db

    assert resolved == {"low": canonical}


@pytest.mark.asyncio
async def test_refresh_canonical_best_marks_single_winner():
    canonical = "song-1"
    low = make_track("low", "mp3", 3_000_000, canonical)
    high = make_track("high", "flac", 20_000_000, canonical)

    mock_db = MagicMock()
    mock_db.tracks.find = MagicMock(return_value=FakeCursor([low, high]))
    mock_db.tracks.update_one = AsyncMock()
    original_db = db_module._db
    db_module._db = mock_db
    try:
        best = await MusicDB.refresh_canonical_best(canonical)
    finally:
        db_module._db = original_db

    assert best["id"] == "high"
    updates = [call.args[1]["$set"] for call in mock_db.tracks.update_one.call_args_list]
    assert {"is_best": False, "variant_count": 2} in updates
    assert {"is_best": True, "variant_count": 2} in updates


@pytest.mark.asyncio
async def test_migration_backfills_canonical_fields_once():
    doc = {
        "id": "track-1",
        "title": "Song",
        "artist_name": "Artist",
        "duration": 200,
        "suffix": "flac",
        "size": 20_000_000,
        "updated_at": 100,
    }
    mock_db = MagicMock()
    mock_db.settings.find_one = AsyncMock(return_value={})
    mock_db.settings.update_one = AsyncMock()
    mock_db.tracks.find = MagicMock(return_value=FakeCursor([doc]))
    mock_db.tracks.update_one = AsyncMock()
    mock_db.tracks.distinct = AsyncMock(return_value=["song-1"])
    original_db = db_module._db
    db_module._db = mock_db
    try:
        with patch.object(MusicDB, "refresh_canonical_best", new_callable=AsyncMock):
            await MusicDB.migrate_canonical_tracks()
    finally:
        db_module._db = original_db

    saved = mock_db.tracks.update_one.call_args.args[1]["$set"]
    assert saved["canonical_id"]
    assert saved["quality_score"] > 0
    assert saved["created_at"] == 100
    mock_db.settings.update_one.assert_awaited_once()

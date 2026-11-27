import pytest
from unittest.mock import AsyncMock, MagicMock
from Backend.database.db import MusicDB


@pytest.mark.asyncio
async def test_clear_scan_database_channel():
    # Mock _db collections
    from Backend.database import db as db_module
    mock_db = MagicMock()
    mock_db.tracks.delete_many = AsyncMock(return_value=MagicMock(deleted_count=25))
    mock_db.tracks.distinct = AsyncMock(return_value=["tr-1", "tr-2"])
    mock_db.playback_history.delete_many = AsyncMock(return_value=MagicMock(deleted_count=2))
    mock_db.playlists.update_many = AsyncMock(return_value=MagicMock(modified_count=1))
    mock_db.channels.update_one = AsyncMock(return_value=MagicMock(matched_count=1))
    mock_db.scan_state.delete_many = AsyncMock(return_value=MagicMock(deleted_count=1))
    mock_db.tracks.count_documents = AsyncMock(return_value=0)
    mock_db.albums.delete_many = AsyncMock(return_value=MagicMock(deleted_count=5))
    mock_db.artists.delete_many = AsyncMock(return_value=MagicMock(deleted_count=3))
    mock_db.playback_history.delete_many = AsyncMock(return_value=MagicMock(deleted_count=10))

    orig_db = db_module._db
    db_module._db = mock_db

    try:
        res = await MusicDB.clear_scan_database(channel_id=12345)
        assert res["status"] == "ok"
        assert res["cleared_scope"] == "channel_12345"
        assert res["deleted_tracks"] == 25
        assert res["deleted_albums"] == 5
        assert res["deleted_artists"] == 3

        mock_db.tracks.delete_many.assert_called_with({"channel_id": 12345})
        mock_db.channels.update_one.assert_called_once()
    finally:
        db_module._db = orig_db


@pytest.mark.asyncio
async def test_clear_scan_database_all():
    from Backend.database import db as db_module
    mock_db = MagicMock()
    mock_db.tracks.delete_many = AsyncMock(return_value=MagicMock(deleted_count=100))
    mock_db.albums.delete_many = AsyncMock(return_value=MagicMock(deleted_count=20))
    mock_db.artists.delete_many = AsyncMock(return_value=MagicMock(deleted_count=15))
    mock_db.playback_history.delete_many = AsyncMock(return_value=MagicMock(deleted_count=50))
    mock_db.playlists.update_many = AsyncMock(return_value=MagicMock(modified_count=3))
    mock_db.scan_state.delete_many = AsyncMock(return_value=MagicMock(deleted_count=2))
    mock_db.channels.update_many = AsyncMock(return_value=MagicMock(matched_count=2))

    orig_db = db_module._db
    db_module._db = mock_db

    try:
        res = await MusicDB.clear_scan_database()
        assert res["status"] == "ok"
        assert res["cleared_scope"] == "all"
        assert res["deleted_tracks"] == 100
        assert res["deleted_albums"] == 20
        assert res["deleted_artists"] == 15

        mock_db.tracks.delete_many.assert_called_with({})
        mock_db.albums.delete_many.assert_called_with({})
        mock_db.artists.delete_many.assert_called_with({})
        mock_db.channels.update_many.assert_called_once()
    finally:
        db_module._db = orig_db

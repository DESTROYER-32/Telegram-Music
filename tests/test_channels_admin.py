import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from Backend.config import Config
from Backend.database.db import MusicDB
from Backend.telegram.scanner import get_active_channel_ids, invalidate_channel_cache
from Backend.web.router import _parse_channel_input, api_add_channel, api_delete_channel
from starlette.requests import Request


def test_parse_channel_input():
    # Direct negative integer ID
    cid, uname = _parse_channel_input("-1001737335544")
    assert cid == -1001737335544
    assert uname is None

    # Positive integer ID (9+ digits Telegram supergroup/channel)
    cid, uname = _parse_channel_input("1737335544")
    assert cid == -1001737335544
    assert uname is None

    # Telegram link with /c/ channel ID
    cid, uname = _parse_channel_input("https://t.me/c/1737335544/456")
    assert cid == -1001737335544
    assert uname is None

    # Telegram link with username
    cid, uname = _parse_channel_input("https://t.me/FlacMusicHub")
    assert cid is None
    assert uname == "FlacMusicHub"

    # Raw username with @
    cid, uname = _parse_channel_input("@FlacMusicHub")
    assert cid is None
    assert uname == "FlacMusicHub"

    # Plain username string
    cid, uname = _parse_channel_input("FlacMusicHub")
    assert cid is None
    assert uname == "FlacMusicHub"


@pytest.mark.asyncio
async def test_api_add_and_delete_channel():
    test_cid = -1009998887776
    
    # Mock Request
    req = MagicMock(spec=Request)
    req.json = AsyncMock(return_value={
        "channel_id": str(test_cid),
        "title": "Test Added Channel",
        "start_scan": False
    })

    with patch.object(MusicDB, "add_channel", new_callable=AsyncMock) as mock_add, \
         patch.object(MusicDB, "remove_channel", new_callable=AsyncMock) as mock_remove, \
         patch("Backend.telegram.scanner.scan_manager.start_scan", new_callable=AsyncMock), \
         patch("Backend.telegram.scanner.scan_manager.cancel_scan") as mock_cancel_scan:

        mock_add.return_value = {"channel_id": test_cid, "title": "Test Added Channel", "is_active": True}
        mock_remove.return_value = True

        # Test Add Channel
        add_res = await api_add_channel(req)
        assert add_res["status"] == "ok"
        assert add_res["channel"]["channel_id"] == test_cid
        assert mock_add.called

        # Test Delete Channel
        del_res = await api_delete_channel(test_cid)
        assert del_res["status"] == "ok"
        assert del_res["channel_id"] == test_cid
        assert mock_cancel_scan.called
        assert mock_remove.called


@pytest.mark.asyncio
async def test_get_active_channel_ids_respects_db_single_source_of_truth():
    invalidate_channel_cache()
    
    # When DB has channels, deleted channel should not be re-added from Config.MUSIC_CHANNELS
    db_channels = [{"channel_id": -100111222333, "is_active": True}]
    
    with patch.object(MusicDB, "get_channels", new_callable=AsyncMock) as mock_get_channels, \
         patch.object(Config, "MUSIC_CHANNELS", [-100999999999]):
        
        mock_get_channels.return_value = db_channels
        active_cids = await get_active_channel_ids()
        
        assert -100111222333 in active_cids
        assert -100999999999 not in active_cids

    # When DB is empty, fall back to Config.MUSIC_CHANNELS for bootstrap
    invalidate_channel_cache()
    with patch.object(MusicDB, "get_channels", new_callable=AsyncMock) as mock_get_channels, \
         patch.object(Config, "MUSIC_CHANNELS", [-100999999999]):
        
        mock_get_channels.return_value = []
        active_cids = await get_active_channel_ids()
        
        assert -100999999999 in active_cids

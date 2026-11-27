import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from Backend.database.db import MusicDB
from Backend.telegram.scanner import get_scan_clients, ChannelScanManager


def test_get_scan_clients():
    clients = get_scan_clients()
    assert isinstance(clients, list)
    assert len(clients) >= 1


@pytest.mark.asyncio
async def test_multi_bot_scan_worker_dispatch():
    manager = ChannelScanManager()

    # Create mock clients
    bot0 = MagicMock()
    bot0.is_connected = True
    bot0.me.username = "bot_0"
    bot0.get_messages = AsyncMock(return_value=[])

    bot1 = MagicMock()
    bot1.is_connected = True
    bot1.me.username = "bot_1"
    bot1.get_messages = AsyncMock(return_value=[])

    # Mock DB functions to avoid real Mongo connection in unit test
    from Backend.database.db import MusicDB
    original_update = MusicDB.update_channel
    original_get = MusicDB.get_channel

    MusicDB.update_channel = AsyncMock(return_value=True)
    MusicDB.get_channel = AsyncMock(return_value={"last_scanned_id": 50, "latest_msg_id": 100})

    try:
        import Backend.telegram.scanner as scanner_mod
        orig_get_scan_clients = scanner_mod.get_scan_clients
        orig_probe = scanner_mod.probe_last_message_id

        scanner_mod.get_scan_clients = lambda: [bot0, bot1]
        scanner_mod.probe_last_message_id = AsyncMock(return_value=100)

        # Run scan worker on a test channel
        await manager._scan_worker(channel_id=999999, resume=False)

        # Verify that both bots participated in get_messages
        assert bot0.get_messages.called or bot1.get_messages.called

        progress = manager.get_progress(999999)
        assert progress["status"] in ("completed", "stopped")
        assert progress["active_bots"] == 2

    finally:
        MusicDB.update_channel = original_update
        MusicDB.get_channel = original_get
        scanner_mod.get_scan_clients = orig_get_scan_clients
        scanner_mod.probe_last_message_id = orig_probe


@pytest.mark.asyncio
async def test_multi_bot_checkpoint_reaches_one_after_three_full_slices():
    """With several bots, three full slices must advance the watermark to 1."""
    import Backend.telegram.scanner as scanner_mod

    size = scanner_mod.SCAN_BATCH_SIZE
    latest = size * 3
    bots = []
    for name in ("bot_0", "bot_1"):
        bot = MagicMock()
        bot.is_connected = True
        bot.me.username = name
        bot.get_messages = AsyncMock(return_value=[])
        bots.append(bot)

    manager = ChannelScanManager()
    with patch.object(scanner_mod, "get_scan_clients", lambda: bots), patch.object(
        scanner_mod, "probe_last_message_id", new_callable=AsyncMock, return_value=latest
    ), patch.object(
        MusicDB, "get_channel", new_callable=AsyncMock,
        return_value={"last_scanned_id": 0, "latest_msg_id": latest},
    ), patch.object(
        MusicDB, "update_channel", new_callable=AsyncMock
    ) as update_channel:
        await manager._scan_worker(
            999998, resume=False, generation=manager._new_generation(999998)
        )

    requested = []
    for bot in bots:
        requested.extend(list(call.args[1]) for call in bot.get_messages.await_args_list)
    assert len(requested) == 3
    assert {ids[-1] for ids in requested} == {1, size + 1, 2 * size + 1}
    final_writes = [
        call.args[1] for call in update_channel.await_args_list
        if "scan_status" in call.args[1]
    ]
    assert final_writes[-1]["last_scanned_id"] == 1
    assert manager.get_progress(999998)["status"] == "completed"


@pytest.mark.asyncio
async def test_fresh_manager_skips_permanent_failures_from_db():
    """A new process must skip exhausted IDs without in-memory history."""
    import Backend.telegram.scanner as scanner_mod

    cid, bad_id = 999997, 42
    manager = ChannelScanManager()  # simulates a fresh process
    audio = MagicMock()
    audio.id = bad_id
    audio.empty = False
    audio.audio = MagicMock()
    audio.document = None
    audio.chat.id = -1000
    bot = MagicMock()
    bot.me.username = "bot_0"
    bot.get_messages = AsyncMock(
        side_effect=lambda _cid, ids: [audio] if bad_id in ids else []
    )

    with patch.object(scanner_mod, "get_scan_clients", lambda: [bot]), patch.object(
        scanner_mod, "probe_last_message_id", new_callable=AsyncMock, return_value=bad_id
    ), patch.object(
        scanner_mod, "process_audio_message", new_callable=AsyncMock
    ) as ingest, patch.object(
        MusicDB, "get_due_scan_failures", new_callable=AsyncMock, return_value=[]
    ), patch.object(
        MusicDB, "get_permanent_scan_failures", new_callable=AsyncMock,
        return_value=[{"message_id": bad_id}],
    ) as permanent, patch.object(
        MusicDB, "get_channel", new_callable=AsyncMock, return_value={}
    ), patch.object(
        MusicDB, "update_channel", new_callable=AsyncMock
    ):
        await manager._scan_worker(
            cid, resume=False, generation=manager._new_generation(cid)
        )

    permanent.assert_awaited_once_with(cid)
    ingest.assert_not_awaited()
    assert bad_id in manager._permanent_scan_failures[cid]

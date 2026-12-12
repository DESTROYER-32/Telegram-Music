"""Regression tests for the Telegram client hardening fixes."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from Backend.config import Config
from Backend.database.db import MusicDB
from Backend.telegram import bot as bot_module
from Backend.telegram import clients as clients_module
from Backend.telegram import scanner as scanner_module
from Backend.telegram.plugins import start as start_module
from Backend.telegram.scanner import ChannelScanManager, process_audio_message


def _message(user_id=1, username="listener", first_name="Listener"):
    message = MagicMock()
    message.from_user.id = user_id
    message.from_user.username = username
    message.from_user.first_name = first_name
    message.reply_text = AsyncMock()
    return message


@pytest.fixture(autouse=True)
def _clear_token_cooldowns():
    """Keep in-memory /token throttling from leaking between tests."""
    start_module._token_cooldowns.clear()
    yield
    start_module._token_cooldowns.clear()


@pytest.mark.asyncio
async def test_token_handler_denies_unlisted_user():
    message = _message(user_id=123, username="admin", first_name="Attacker")
    with patch.object(Config, "OWNER_ID", 999), patch.object(
        Config, "TOKEN_ALLOWED_USERS", set()
    ), patch.object(
        MusicDB, "create_personal_token", new_callable=AsyncMock
    ) as create, patch.object(
        MusicDB, "get_api_tokens", new_callable=AsyncMock
    ) as get_tokens:
        await start_module.user_token_handler(MagicMock(), message)

    assert "not authorised" in message.reply_text.call_args.args[0].lower()
    create.assert_not_awaited()
    get_tokens.assert_not_awaited()


@pytest.mark.asyncio
async def test_token_handler_always_mints_fresh_personal_token():
    message = _message(user_id=555, username="Listener", first_name="Ada & <Bob>")
    with patch.object(Config, "OWNER_ID", 999), patch.object(
        Config, "TOKEN_ALLOWED_USERS", {555}
    ), patch.object(
        Config, "SUBSONIC_USER", "admin"
    ), patch.object(
        MusicDB,
        "create_personal_token",
        new_callable=AsyncMock,
        return_value=({"usage": {"daily_bytes": 0}}, "fresh-secret-token"),
    ) as create, patch.object(
        MusicDB, "get_api_tokens", new_callable=AsyncMock, return_value=[]
    ) as get_tokens, patch.object(
        MusicDB, "delete_api_token_by_id", new_callable=AsyncMock
    ) as delete_token, patch.object(
        MusicDB, "create_api_token", new_callable=AsyncMock
    ) as create_api:
        await start_module.user_token_handler(MagicMock(), message)

    create.assert_awaited_once_with(
        "listener", "Ada & <Bob>'s Token", user_id="555"
    )
    get_tokens.assert_awaited_once_with("listener")
    delete_token.assert_not_awaited()
    create_api.assert_not_awaited()
    text = message.reply_text.call_args.args[0]
    assert "fresh-secret-token" in text
    assert "Ada &amp; &lt;Bob&gt;" in text
    assert "<Bob>" not in text
    # Subsonic username must match the token owner, not the global admin user.
    assert "<code>listener</code>" in text
    assert "<code>admin</code>" not in text


@pytest.mark.asyncio
async def test_token_handler_mints_when_monotonic_uptime_is_below_cooldown():
    """A fresh CI VM can have uptime < TOKEN_COOLDOWN_SECONDS; the first request
    from a user must still mint instead of being treated as an active cooldown."""
    message = _message(user_id=31337, username="fresh")
    with patch.object(start_module.time, "monotonic", return_value=5.0), patch.object(
        Config, "OWNER_ID", 999
    ), patch.object(Config, "TOKEN_ALLOWED_USERS", {31337}), patch.object(
        MusicDB, "revoke_tokens_by_user_id", new_callable=AsyncMock, create=True
    ), patch.object(
        MusicDB,
        "create_personal_token",
        new_callable=AsyncMock,
        return_value=({"usage": {}}, "fresh-token"),
    ) as create, patch.object(
        MusicDB, "get_api_tokens", new_callable=AsyncMock, return_value=[]
    ), patch.object(MusicDB, "delete_api_token_by_id", new_callable=AsyncMock):
        await start_module.user_token_handler(MagicMock(), message)

    create.assert_awaited_once()
    assert "fresh-token" in message.reply_text.call_args.args[0]


@pytest.mark.asyncio
async def test_owner_can_request_token_without_allowlist_entry():
    message = _message(user_id=999)
    with patch.object(Config, "OWNER_ID", 999), patch.object(
        Config, "TOKEN_ALLOWED_USERS", set()
    ), patch.object(
        MusicDB,
        "create_personal_token",
        new_callable=AsyncMock,
        return_value=({}, "owner-token"),
    ) as create, patch.object(
        MusicDB, "get_api_tokens", new_callable=AsyncMock, return_value=[]
    ), patch.object(
        MusicDB, "delete_api_token_by_id", new_callable=AsyncMock
    ):
        await start_module.user_token_handler(MagicMock(), message)

    create.assert_awaited_once()
    assert "owner-token" in message.reply_text.call_args.args[0]


@pytest.mark.asyncio
async def test_direct_upload_metadata_is_html_escaped():
    message = _message(user_id=999)
    wait_message = MagicMock()
    wait_message.edit_text = AsyncMock()
    message.reply_text = AsyncMock(return_value=wait_message)
    metadata = {
        "title": "<script>alert(1)</script>",
        "artist_name": "A & B",
        "album_name": "X<Y",
        "suffix": "flac",
        "size": 1024 * 1024,
    }
    with patch.object(Config, "OWNER_ID", 999), patch.object(
        start_module, "process_audio_message", new_callable=AsyncMock, return_value="t1"
    ), patch.object(
        start_module, "extract_metadata_from_message", return_value=metadata
    ):
        await start_module.direct_audio_upload_handler(MagicMock(), message)

    text = wait_message.edit_text.call_args.args[0]
    assert "&lt;script&gt;" in text
    assert "A &amp; B" in text
    assert "X&lt;Y" in text
    assert "<script>" not in text


@pytest.mark.asyncio
async def test_inline_callback_without_message_does_not_crash():
    query = MagicMock()
    query.from_user.id = 999
    query.message = None
    query.data = "cb_stats"
    query.answer = AsyncMock()
    with patch.object(Config, "OWNER_ID", 999), patch.object(
        MusicDB, "get_stats", new_callable=AsyncMock
    ) as stats:
        await start_module.callback_query_handler(MagicMock(), query)

    query.answer.assert_awaited()
    stats.assert_not_awaited()


def test_register_bot_handlers_is_a_noop():
    client = MagicMock()
    assert start_module.register_bot_handlers(client) is None
    client.add_handler.assert_not_called()


@pytest.mark.asyncio
async def test_init_bot_sets_streamer_on_client_and_module():
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(bot_module, "streamer", None, raising=False)
    monkeypatch.setattr(bot_module.StreamBot, "streamer", None, raising=False)
    me = MagicMock()
    me.username = "bot"
    me.id = 7
    try:
        with patch.object(
            bot_module.StreamBot, "start", new_callable=AsyncMock
        ), patch.object(
            bot_module.StreamBot, "get_me", new_callable=AsyncMock, return_value=me
        ), patch.object(bot_module, "AudioStreamer") as streamer_cls:
            await bot_module.init_bot()
        assert bot_module.streamer is streamer_cls.return_value
        assert bot_module.StreamBot.streamer is streamer_cls.return_value
    finally:
        monkeypatch.undo()


@pytest.mark.asyncio
async def test_process_audio_message_uses_client_streamer_for_chunk():
    message = MagicMock()
    message.chat.id = -1001
    message.id = 42
    streamer = MagicMock()
    streamer.get_initial_chunk = AsyncMock(return_value=b"chunk")
    with patch.object(
        scanner_module.StreamBot, "streamer", streamer, create=True
    ), patch.object(
        scanner_module, "extract_metadata_from_message", return_value={"title": "t"}
    ) as extract, patch.object(
        MusicDB, "upsert_track", new_callable=AsyncMock, return_value="track-1"
    ):
        assert await process_audio_message(message, fetch_chunk=True) == "track-1"

    streamer.get_initial_chunk.assert_awaited_once_with(-1001, 42, size=65536)
    assert extract.call_args.kwargs["raw_chunk"] == b"chunk"


@pytest.mark.asyncio
async def test_scanner_retries_failed_slice_before_continuing():
    calls = []

    async def get_messages(_cid, ids):
        calls.append(list(ids))
        # Fail all in-band attempts for the first slice, then succeed on retry.
        if len(calls) <= scanner_module.MAX_FETCH_ATTEMPTS:
            raise RuntimeError("transient fetch failure")
        return []

    manager = ChannelScanManager()
    bot = MagicMock()
    bot.me.username = "bot_0"
    bot.get_messages = AsyncMock(side_effect=get_messages)
    with patch.object(scanner_module, "get_scan_clients", lambda: [bot]), patch.object(
        scanner_module,
        "probe_last_message_id",
        new_callable=AsyncMock,
        return_value=250,
    ), patch.object(
        MusicDB,
        "get_channel",
        new_callable=AsyncMock,
        return_value={"last_scanned_id": 0, "latest_msg_id": 250},
    ), patch.object(
        MusicDB, "update_channel", new_callable=AsyncMock
    ) as update_channel:
        await manager._scan_worker(4001, resume=False)

    assert len(calls) == scanner_module.MAX_FETCH_ATTEMPTS + 2
    # The first slice must be re-requested instead of left as a permanent gap.
    assert calls[-2] == calls[0]
    assert manager.get_progress(4001)["status"] == "completed"
    final_writes = [
        call.args[1] for call in update_channel.await_args_list
        if "scan_status" in call.args[1]
    ]
    assert final_writes[-1]["last_scanned_id"] == 1


@pytest.mark.asyncio
async def test_scanner_never_checkpoints_past_a_failed_slice():
    manager = ChannelScanManager()
    bot = MagicMock()
    bot.me.username = "bot_0"
    bot.get_messages = AsyncMock(side_effect=RuntimeError("permanent failure"))
    with patch.object(scanner_module, "get_scan_clients", lambda: [bot]), patch.object(
        scanner_module,
        "probe_last_message_id",
        new_callable=AsyncMock,
        return_value=250,
    ), patch.object(
        MusicDB,
        "get_channel",
        new_callable=AsyncMock,
        return_value={"last_scanned_id": 0, "latest_msg_id": 250},
    ), patch.object(
        MusicDB, "update_channel", new_callable=AsyncMock
    ) as update_channel:
        await manager._scan_worker(4002, resume=False)

    final_writes = [
        call.args[1] for call in update_channel.await_args_list
        if "scan_status" in call.args[1]
    ]
    assert final_writes[-1]["last_scanned_id"] == 250
    assert manager.get_progress(4002)["current_id"] == 250


@pytest.mark.asyncio
async def test_progress_writes_are_safe_after_reset_and_in_error_path():
    manager = ChannelScanManager()
    manager._update_progress(4003, status="scanning")
    manager.reset_all_progress()
    assert 4003 not in manager._progress

    async def flaky_update(_cid, fields):
        if fields.get("scan_status") in ("completed", "stopped"):
            raise RuntimeError("final status write failed")

    bot = MagicMock()
    bot.me.username = "bot_0"
    bot.get_messages = AsyncMock(return_value=[])
    manager._progress.clear()  # simulate reset_all_progress mid-scan
    with patch.object(scanner_module, "get_scan_clients", lambda: [bot]), patch.object(
        scanner_module, "probe_last_message_id", new_callable=AsyncMock, return_value=1
    ), patch.object(
        MusicDB, "update_channel", new_callable=AsyncMock, side_effect=flaky_update
    ), patch.object(
        MusicDB, "get_channel", new_callable=AsyncMock, return_value={}
    ):
        await manager._scan_worker(4003, resume=False)

    assert manager.get_progress(4003)["status"] == "error"


@pytest.mark.asyncio
async def test_cancelled_worker_does_not_remove_a_newer_task():
    manager = ChannelScanManager()
    newer_task = asyncio.create_task(asyncio.sleep(10))
    manager._tasks[4004] = newer_task
    try:
        with patch.object(scanner_module, "get_scan_clients", lambda: [MagicMock()]), patch.object(
            scanner_module, "probe_last_message_id", new_callable=AsyncMock, return_value=1
        ), patch.object(
            MusicDB, "update_channel", new_callable=AsyncMock
        ), patch.object(
            MusicDB, "get_channel", new_callable=AsyncMock, return_value={}
        ):
            await manager._scan_worker(4004, resume=False)
        assert manager._tasks[4004] is newer_task
    finally:
        newer_task.cancel()
        await asyncio.gather(newer_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_pending_status_write_is_flushed_before_final_status():
    manager = ChannelScanManager()
    writes = []

    async def record_update(cid, fields):
        await asyncio.sleep(0)
        writes.append(fields.get("scan_status"))

    with patch.object(scanner_module, "get_scan_clients", lambda: [MagicMock()]), patch.object(
        scanner_module, "probe_last_message_id", new_callable=AsyncMock, return_value=1
    ), patch.object(
        MusicDB, "update_channel", new_callable=AsyncMock, side_effect=record_update
    ), patch.object(
        MusicDB, "get_channel", new_callable=AsyncMock, return_value={}
    ):
        manager._schedule_channel_update(4005, {"scan_status": "cancelled"})
        await manager._scan_worker(4005, resume=False)

    assert writes[-1] in ("completed", "stopped")


def test_token_normalization_rejects_invalid_and_caps_list():
    assert clients_module._normalize_tokens("token") == []
    assert clients_module._normalize_tokens([None, 123, "", "   "]) == []
    with patch.object(Config, "BOT_TOKEN", "primary"):
        tokens = [" a ", "a", "primary", "b"] + [f"tok{i}" for i in range(40)]
        cleaned = clients_module._normalize_tokens(tokens)
    assert len(cleaned) == 32
    assert len(set(cleaned)) == 32
    assert cleaned[:2] == ["a", "b"]


@pytest.mark.parametrize(
    ("configured", "expected"),
    [(1000, 32), (0, 1), (-5, 1), ("not-a-number", 32)],
)
def test_token_normalization_bounds_configured_cap(configured, expected):
    """A bad or oversized MAX_HELPER_BOTS cannot remove the hard ceiling."""
    tokens = [f"tok{index}" for index in range(50)]
    with patch.object(Config, "MAX_HELPER_BOTS", configured, create=True), patch.object(
        Config, "BOT_TOKEN", "primary"
    ):
        cleaned = clients_module._normalize_tokens(tokens)
    assert len(cleaned) == expected
    assert len(set(cleaned)) == expected


@pytest.mark.asyncio
async def test_reload_keeps_active_clients_but_removes_idle_stale_ones():
    monkeypatch = pytest.MonkeyPatch()
    active, idle = MagicMock(), MagicMock()
    active.is_connected = True
    idle.is_connected = True
    monkeypatch.setattr(
        clients_module, "multi_clients", {0: MagicMock(), 1: active, 2: idle}
    )
    monkeypatch.setattr(clients_module, "work_loads", {0: 0, 1: 3, 2: 0})
    monkeypatch.setattr(
        clients_module, "client_tokens", {1: "tok1", 2: "tok2"}
    )
    monkeypatch.setattr(clients_module, "client_dc_map", {})
    monkeypatch.setattr(clients_module, "client_failures", {})
    stopped = []
    started = []

    async def fake_stop(cid):
        stopped.append(cid)
        clients_module.multi_clients.pop(cid, None)

    async def fake_start(cid, token):
        started.append((cid, token))
        clients_module.multi_clients[cid] = MagicMock()

    monkeypatch.setattr(clients_module, "stop_client", fake_stop)
    monkeypatch.setattr(clients_module, "start_client", fake_start)
    monkeypatch.setattr(clients_module, "_pending_token_reloads", {})
    try:
        status = await clients_module.reload_multi_token_clients([])
        assert 1 in clients_module.multi_clients
        assert 2 not in clients_module.multi_clients
    finally:
        clients_module._pending_token_reloads.clear()
        clients_module._wake_pending_reload()
        monkeypatch.undo()

    assert stopped == [2]
    assert started == []
    assert isinstance(status, list)


@pytest.mark.asyncio
async def test_token_handler_enforces_per_user_cooldown():
    message = _message(user_id=777, username="spammer")
    with patch.object(Config, "OWNER_ID", 999), patch.object(
        Config, "TOKEN_ALLOWED_USERS", {777}
    ), patch.object(
        MusicDB,
        "create_personal_token",
        new_callable=AsyncMock,
        return_value=({}, "first-token"),
    ) as create, patch.object(
        MusicDB, "get_api_tokens", new_callable=AsyncMock, return_value=[]
    ), patch.object(
        MusicDB, "delete_api_token_by_id", new_callable=AsyncMock
    ):
        await start_module.user_token_handler(MagicMock(), message)
        await start_module.user_token_handler(MagicMock(), message)

    create.assert_awaited_once()
    assert "fresh-secret-token" not in message.reply_text.call_args.args[0]
    assert "wait" in message.reply_text.call_args.args[0].lower()


@pytest.mark.asyncio
async def test_token_handler_revokes_earlier_personal_tokens_only():
    message = _message(user_id=888, username="OldOwner")
    previous = {
        "id": "old-personal",
        "is_personal": True,
        "is_active": True,
        "user_id": "888",
    }
    admin_token = {
        "id": "admin-token",
        "is_personal": False,
        "is_active": True,
        "user_id": "888",
    }
    other_user = {
        "id": "other-personal",
        "is_personal": True,
        "is_active": True,
        "user_id": "999",
    }
    with patch.object(Config, "OWNER_ID", 999), patch.object(
        Config, "TOKEN_ALLOWED_USERS", {888}
    ), patch.object(
        MusicDB,
        "create_personal_token",
        new_callable=AsyncMock,
        return_value=({"id": "new-personal", "usage": {}}, "new-token"),
    ), patch.object(
        MusicDB,
        "get_api_tokens",
        new_callable=AsyncMock,
        return_value=[previous, admin_token, other_user],
    ) as get_tokens, patch.object(
        MusicDB, "delete_api_token_by_id", new_callable=AsyncMock
    ) as delete_token:
        await start_module.user_token_handler(MagicMock(), message)

    get_tokens.assert_awaited_once_with("oldowner")
    delete_token.assert_awaited_once_with("old-personal", username="oldowner")
    assert "<code>oldowner</code>" in message.reply_text.call_args.args[0]


@pytest.mark.asyncio
async def test_scanner_does_not_persist_latest_past_failed_catchup_range():
    """A failed high range must stay above the persisted catch-up checkpoint."""
    manager = ChannelScanManager()
    bot = MagicMock()
    bot.me.username = "bot_0"
    calls = []

    async def failing_get_messages(_cid, ids):
        ids = list(ids)
        calls.append(ids)
        if ids[0] == 101:
            raise RuntimeError("catch-up fetch failed")
        return []

    bot.get_messages = AsyncMock(side_effect=failing_get_messages)

    with patch.object(scanner_module, "get_scan_clients", lambda: [bot]), patch.object(
        scanner_module, "probe_last_message_id", new_callable=AsyncMock, return_value=200
    ), patch.object(
        MusicDB,
        "get_channel",
        new_callable=AsyncMock,
        return_value={"last_scanned_id": 100, "latest_msg_id": 100},
    ), patch.object(
        MusicDB, "update_channel", new_callable=AsyncMock
    ) as update_channel:
        await manager._scan_worker(
            5001, resume=True, generation=manager._new_generation(5001)
        )

    persisted = [
        c.args[1]["latest_msg_id"]
        for c in update_channel.await_args_list
        if "latest_msg_id" in c.args[1]
    ]
    assert persisted == [100]

    # Resume from that checkpoint: the failed range is re-requested first and
    # only then may latest_msg_id advance to the probed value.
    retry_calls = []

    async def retry_get_messages(_cid, ids):
        retry_calls.append(list(ids))
        return []

    bot.get_messages = AsyncMock(side_effect=retry_get_messages)
    with patch.object(scanner_module, "get_scan_clients", lambda: [bot]), patch.object(
        scanner_module, "probe_last_message_id", new_callable=AsyncMock, return_value=200
    ), patch.object(
        MusicDB,
        "get_channel",
        new_callable=AsyncMock,
        return_value={"last_scanned_id": 100, "latest_msg_id": persisted[-1]},
    ), patch.object(
        MusicDB, "update_channel", new_callable=AsyncMock
    ) as update_channel:
        await manager._scan_worker(
            5001, resume=True, generation=manager._new_generation(5001)
        )

    assert any(101 in ids for ids in retry_calls)
    resumed_persisted = [
        c.args[1]["latest_msg_id"]
        for c in update_channel.await_args_list
        if "latest_msg_id" in c.args[1]
    ]
    assert resumed_persisted == [200]


@pytest.mark.asyncio
async def test_scanner_retries_slice_when_audio_ingest_fails():
    manager = ChannelScanManager()
    audio_msg = MagicMock()
    audio_msg.empty = False
    audio_msg.audio = MagicMock()
    audio_msg.document = None
    audio_msg.id = 10
    audio_msg.chat.id = -1002
    bot = MagicMock()
    bot.me.username = "bot_0"
    get_calls = []

    async def get_messages(_cid, ids):
        ids = list(ids)
        get_calls.append(ids)
        if len(get_calls) <= scanner_module.MAX_FETCH_ATTEMPTS:
            return [audio_msg]
        return []

    bot.get_messages = AsyncMock(side_effect=get_messages)
    ingest_attempts = []

    async def flaky_ingest(_message, fetch_chunk=False):
        ingest_attempts.append(_message)
        if len(ingest_attempts) < scanner_module.MAX_FETCH_ATTEMPTS:
            raise scanner_module.AudioIngestError("db unavailable")
        return "track-10"

    with patch.object(scanner_module, "get_scan_clients", lambda: [bot]), patch.object(
        scanner_module, "probe_last_message_id", new_callable=AsyncMock, return_value=250
    ), patch.object(
        scanner_module,
        "process_audio_message",
        new_callable=AsyncMock,
        side_effect=flaky_ingest,
    ) as process, patch.object(
        MusicDB,
        "get_channel",
        new_callable=AsyncMock,
        return_value={"last_scanned_id": 0, "latest_msg_id": 250},
    ), patch.object(
        MusicDB, "update_channel", new_callable=AsyncMock
    ) as update_channel:
        await manager._scan_worker(
            5002, resume=False, generation=manager._new_generation(5002)
        )

    failed_slice = get_calls[0]
    assert len(failed_slice) == scanner_module.SCAN_BATCH_SIZE
    # The failed slice is re-fetched until ingestion succeeds; the checkpoint
    # only advances after that, never after a partially failed slice.
    assert get_calls[: scanner_module.MAX_FETCH_ATTEMPTS] == [failed_slice] * (
        scanner_module.MAX_FETCH_ATTEMPTS
    )
    assert process.await_count == scanner_module.MAX_FETCH_ATTEMPTS
    final_writes = [
        c.args[1] for c in update_channel.await_args_list if "scan_status" in c.args[1]
    ]
    assert final_writes[-1]["last_scanned_id"] == 1
    assert manager.get_progress(5002)["tracks_indexed"] == 1


@pytest.mark.asyncio
async def test_cancelled_old_worker_cannot_overwrite_new_worker_scanning_status():
    manager = ChannelScanManager()
    writes = []
    scanning_writes = []
    new_scanning = asyncio.Event()

    async def record_update(_cid, fields):
        status = fields.get("scan_status")
        writes.append(status)
        if status == "scanning":
            scanning_writes.append(status)
            if len(scanning_writes) == 2:
                new_scanning.set()

    old_bot = MagicMock()
    old_bot.me.username = "old"
    old_started = asyncio.Event()

    async def old_get_messages(_cid, _ids):
        old_started.set()
        await asyncio.Event().wait()

    old_bot.get_messages = AsyncMock(side_effect=old_get_messages)
    new_bot = MagicMock()
    new_bot.me.username = "new"

    async def new_get_messages(_cid, _ids):
        await asyncio.Event().wait()

    new_bot.get_messages = AsyncMock(side_effect=new_get_messages)

    def get_clients():
        return [new_bot] if manager._current_generation(5003) > 1 else [old_bot]

    old_generation = manager._new_generation(5003)
    with patch.object(scanner_module, "get_scan_clients", get_clients), patch.object(
        scanner_module, "probe_last_message_id", new_callable=AsyncMock, return_value=10
    ), patch.object(
        MusicDB, "update_channel", new_callable=AsyncMock, side_effect=record_update
    ), patch.object(
        MusicDB, "get_channel", new_callable=AsyncMock, return_value={}
    ):
        old_task = asyncio.create_task(
            manager._scan_worker(5003, resume=False, generation=old_generation)
        )
        await asyncio.wait_for(old_started.wait(), 1)
        new_generation = manager._new_generation(5003)
        new_task = asyncio.create_task(
            manager._scan_worker(5003, resume=False, generation=new_generation)
        )
        await asyncio.wait_for(new_scanning.wait(), 1)

        old_task.cancel()
        await asyncio.gather(old_task, return_exceptions=True)

        status_writes = [status for status in writes if status is not None]
        assert "cancelled" not in status_writes
        assert status_writes[-1] == "scanning"

        new_task.cancel()
        await asyncio.gather(new_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_reload_defers_changed_token_with_active_streams_and_applies_later():
    monkeypatch = pytest.MonkeyPatch()
    active = MagicMock()
    active.is_connected = True
    monkeypatch.setattr(clients_module, "multi_clients", {0: MagicMock(), 1: active})
    monkeypatch.setattr(clients_module, "work_loads", {0: 0, 1: 2})
    monkeypatch.setattr(clients_module, "client_tokens", {1: "old-token"})
    monkeypatch.setattr(clients_module, "client_dc_map", {1: 1})
    monkeypatch.setattr(clients_module, "client_failures", {1: 0})
    monkeypatch.setattr(clients_module, "_pending_token_reloads", {})
    stopped, started = [], []

    async def fake_stop(cid):
        stopped.append(cid)
        clients_module.multi_clients.pop(cid, None)
        clients_module.work_loads.pop(cid, None)

    async def fake_start(cid, token):
        started.append((cid, token))
        clients_module.multi_clients[cid] = MagicMock()
        clients_module.work_loads[cid] = 0
        clients_module.client_tokens[cid] = token

    monkeypatch.setattr(clients_module, "stop_client", fake_stop)
    monkeypatch.setattr(clients_module, "start_client", fake_start)
    try:
        await clients_module.reload_multi_token_clients(["new-token"])
        # The busy client is kept alive, but its replacement is remembered.
        assert stopped == [] and started == []
        assert clients_module._pending_token_reloads == {1: "new-token"}

        clients_module.work_loads[1] = 0
        await clients_module.reload_multi_token_clients(["new-token"])
        assert stopped == [1]
        assert started == [(1, "new-token")]
        assert clients_module._pending_token_reloads == {}
    finally:
        clients_module._pending_token_reloads.clear()
        clients_module._wake_pending_reload()
        task = clients_module._pending_reload_task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        monkeypatch.undo()


@pytest.mark.asyncio
async def test_start_client_stops_client_after_post_start_failure():
    fake_client = MagicMock()
    fake_client.start = AsyncMock()
    fake_client.stop = AsyncMock()
    fake_client.get_me = AsyncMock(side_effect=RuntimeError("get_me failed"))
    with patch.object(clients_module, "Client", return_value=fake_client):
        assert await clients_module.start_client(9, "bad-token") is None

    fake_client.start.assert_awaited_once()
    fake_client.stop.assert_awaited_once()


@pytest.mark.asyncio
async def test_scanner_checkpoint_advances_across_three_full_slices():
    """Consecutive successful slices must advance the watermark by one batch.

    The first slice is aligned to the start id (lower = W - N + 1); each later
    slice ends one id below the previous lower bound (lower = W - N).
    """
    manager = ChannelScanManager()
    bot = MagicMock()
    bot.me.username = "bot_0"
    bot.get_messages = AsyncMock(return_value=[])
    latest = scanner_module.SCAN_BATCH_SIZE * 3
    channel_id = 6001

    with patch.object(scanner_module, "get_scan_clients", lambda: [bot]), patch.object(
        scanner_module, "probe_last_message_id", new_callable=AsyncMock, return_value=latest
    ), patch.object(
        MusicDB, "get_channel", new_callable=AsyncMock,
        return_value={"last_scanned_id": 0, "latest_msg_id": latest},
    ), patch.object(
        MusicDB, "update_channel", new_callable=AsyncMock
    ) as update_channel:
        await manager._scan_worker(
            channel_id, resume=False, generation=manager._new_generation(channel_id)
        )

    requested = [list(call.args[1]) for call in bot.get_messages.await_args_list]
    assert len(requested) == 3
    assert {ids[-1] for ids in requested} == {
        1,
        scanner_module.SCAN_BATCH_SIZE + 1,
        2 * scanner_module.SCAN_BATCH_SIZE + 1,
    }
    final_writes = [
        call.args[1] for call in update_channel.await_args_list
        if "scan_status" in call.args[1]
    ]
    assert final_writes[-1]["last_scanned_id"] == 1
    assert manager.get_progress(channel_id)["status"] == "completed"

    # Resuming from the persisted checkpoint must not re-request the scanned
    # ranges; at most the single already-reached message is re-checked.
    bot.get_messages.reset_mock()
    with patch.object(scanner_module, "get_scan_clients", lambda: [bot]), patch.object(
        scanner_module, "probe_last_message_id", new_callable=AsyncMock, return_value=latest
    ), patch.object(
        MusicDB, "get_channel", new_callable=AsyncMock,
        return_value={"last_scanned_id": 1, "latest_msg_id": latest},
    ), patch.object(MusicDB, "update_channel", new_callable=AsyncMock):
        await manager._scan_worker(
            channel_id, resume=True, generation=manager._new_generation(channel_id)
        )

    resumed = [list(call.args[1]) for call in bot.get_messages.await_args_list]
    assert all(max(ids) <= 1 for ids in resumed)


@pytest.mark.asyncio
async def test_scanner_poisons_one_bad_message_and_scans_older_slices():
    """A permanently failing audio must not strand the contiguous checkpoint."""
    manager = ChannelScanManager()
    bad_message = MagicMock()
    bad_message.id = 3 * scanner_module.SCAN_BATCH_SIZE
    bad_message.empty = False
    bad_message.audio = MagicMock()
    bad_message.document = None
    bad_message.chat.id = -1008
    latest = bad_message.id

    bot = MagicMock()
    bot.me.username = "bot_0"

    def get_messages(_cid, ids):
        return [bad_message] if latest in ids else []

    bot.get_messages = AsyncMock(side_effect=get_messages)
    ingest_ids = []

    async def flaky_ingest(message, fetch_chunk=False):
        ingest_ids.append(message.id)
        if message.id == latest:
            raise scanner_module.AudioIngestError("corrupt audio payload")
        return f"track-{message.id}"

    channel_id = 6002
    with patch.object(scanner_module, "get_scan_clients", lambda: [bot]), patch.object(
        scanner_module, "probe_last_message_id", new_callable=AsyncMock, return_value=latest
    ), patch.object(
        scanner_module, "process_audio_message", new_callable=AsyncMock, side_effect=flaky_ingest
    ), patch.object(
        MusicDB, "get_channel", new_callable=AsyncMock,
        return_value={"last_scanned_id": 0, "latest_msg_id": latest},
    ), patch.object(
        MusicDB, "update_channel", new_callable=AsyncMock
    ) as update_channel:
        await manager._scan_worker(
            channel_id, resume=False, generation=manager._new_generation(channel_id)
        )

    # The bad message is retried only up to the bounded budget, then skipped.
    assert ingest_ids == [latest] * scanner_module.MAX_FETCH_ATTEMPTS
    lowered = [list(call.args[1])[-1] for call in bot.get_messages.await_args_list]
    assert scanner_module.SCAN_BATCH_SIZE + 1 in lowered
    assert 1 in lowered  # the healthy older slices were still scanned
    final_writes = [
        call.args[1] for call in update_channel.await_args_list
        if "scan_status" in call.args[1]
    ]
    assert final_writes[-1]["last_scanned_id"] == 1
    assert manager.get_progress(channel_id)["status"] == "completed"


@pytest.mark.asyncio
async def test_token_handler_revokes_by_user_id_before_minting_and_never_mints_admin():
    message = _message(user_id=4242, username="NewHandle", first_name="Grace")
    order = []

    async def revoke(user_id):
        order.append("revoke")
        return 2

    async def mint(*args, **kwargs):
        assert order == ["revoke"]
        order.append("mint")
        return ({"id": "new-token", "usage": {}}, "brand-new-secret")

    with patch.object(Config, "OWNER_ID", 999), patch.object(
        Config, "TOKEN_ALLOWED_USERS", {4242}
    ), patch.object(
        MusicDB, "revoke_tokens_by_user_id", new_callable=AsyncMock,
        side_effect=revoke, create=True,
    ) as revoke_mock, patch.object(
        MusicDB, "create_personal_token", new_callable=AsyncMock, side_effect=mint
    ) as create, patch.object(
        MusicDB, "get_api_tokens", new_callable=AsyncMock, return_value=[]
    ), patch.object(
        MusicDB, "delete_api_token_by_id", new_callable=AsyncMock
    ), patch.object(
        MusicDB, "create_api_token", new_callable=AsyncMock
    ) as create_admin:
        await start_module.user_token_handler(MagicMock(), message)

    revoke_mock.assert_awaited_once_with("4242")
    create.assert_awaited_once_with("newhandle", "Grace's Token", user_id="4242")
    create_admin.assert_not_awaited()
    assert order == ["revoke", "mint"]
    text = message.reply_text.call_args.args[0]
    assert "brand-new-secret" in text
    # The secret must not be embedded in a clickable link (browser history/logs).
    assert "/player?token=" not in text
    assert "/player" in text
    assert "paste the token" in text.lower()


@pytest.mark.asyncio
async def test_token_handler_reserves_cooldown_before_mint_finishes():
    message = _message(user_id=6262, username="racer")
    mint_started = asyncio.Event()
    release_mint = asyncio.Event()

    async def slow_mint(*args, **kwargs):
        mint_started.set()
        await release_mint.wait()
        return ({"id": "new-token", "usage": {}}, "raced-token")

    with patch.object(Config, "OWNER_ID", 999), patch.object(
        Config, "TOKEN_ALLOWED_USERS", {6262}
    ), patch.object(
        MusicDB, "revoke_tokens_by_user_id", new_callable=AsyncMock,
        return_value=0, create=True,
    ), patch.object(
        MusicDB, "create_personal_token", new_callable=AsyncMock, side_effect=slow_mint
    ) as create, patch.object(
        MusicDB, "get_api_tokens", new_callable=AsyncMock, return_value=[]
    ), patch.object(
        MusicDB, "delete_api_token_by_id", new_callable=AsyncMock
    ):
        first = asyncio.create_task(start_module.user_token_handler(MagicMock(), message))
        await asyncio.wait_for(mint_started.wait(), 1)
        second = asyncio.create_task(start_module.user_token_handler(MagicMock(), message))
        await asyncio.sleep(0)
        release_mint.set()
        await asyncio.gather(first, second)

    create.assert_awaited_once()


@pytest.mark.asyncio
async def test_reload_preserves_deferred_removal_until_workload_drains():
    monkeypatch = pytest.MonkeyPatch()
    busy = MagicMock()
    busy.is_connected = True
    monkeypatch.setattr(clients_module, "multi_clients", {0: MagicMock(), 1: busy})
    monkeypatch.setattr(clients_module, "work_loads", {0: 0, 1: 3})
    monkeypatch.setattr(clients_module, "client_tokens", {1: "old-token"})
    monkeypatch.setattr(clients_module, "client_dc_map", {1: 1})
    monkeypatch.setattr(clients_module, "client_failures", {1: 0})
    monkeypatch.setattr(clients_module, "_pending_token_reloads", {})
    stopped = []

    async def fake_stop(cid):
        stopped.append(cid)
        clients_module.multi_clients.pop(cid, None)
        clients_module.work_loads.pop(cid, None)
        clients_module.client_tokens.pop(cid, None)

    monkeypatch.setattr(clients_module, "stop_client", fake_stop)
    try:
        await clients_module.reload_multi_token_clients([])
        assert clients_module._pending_token_reloads == {1: None}
        assert 1 in clients_module.multi_clients
        assert stopped == []

        # A later reload with the same (empty) config must not drop the
        # removal, and a watcher must remain available to apply it later.
        await clients_module.reload_multi_token_clients([])
        assert clients_module._pending_token_reloads == {1: None}
        assert 1 in clients_module.multi_clients
        assert stopped == []
        watcher = clients_module._pending_reload_task
        assert watcher is not None and not watcher.done()

        clients_module.work_loads[1] = 0
        await clients_module.reload_multi_token_clients([])
        assert stopped == [1]
        assert clients_module._pending_token_reloads == {}
    finally:
        clients_module._pending_token_reloads.clear()
        clients_module._wake_pending_reload()
        watcher = clients_module._pending_reload_task
        if watcher is not None and not watcher.done():
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
        monkeypatch.undo()


@pytest.mark.asyncio
async def test_scanner_fetches_initial_chunk_for_audio_document_without_mime():
    manager = ChannelScanManager()
    document_message = MagicMock()
    document_message.id = 7
    document_message.chat.id = -1007
    document_message.empty = False
    document_message.audio = None
    document_message.document.file_name = "song.flac"
    document_message.document.mime_type = "application/octet-stream"
    assert scanner_module.needs_initial_chunk(document_message) is True

    native_audio = MagicMock()
    native_audio.audio = MagicMock()
    native_audio.document = None
    assert scanner_module.needs_initial_chunk(native_audio) is False

    bot = MagicMock()
    bot.me.username = "bot_0"
    responses = [[document_message], []]

    async def get_messages(_cid, _ids):
        return responses.pop(0) if responses else []

    bot.get_messages = AsyncMock(side_effect=get_messages)
    streamer = MagicMock()
    streamer.get_initial_chunk = AsyncMock(return_value=b"embedded-tags")
    with patch.object(
        scanner_module.StreamBot, "streamer", streamer, create=True
    ), patch.object(scanner_module, "get_scan_clients", lambda: [bot]), patch.object(
        scanner_module, "probe_last_message_id", new_callable=AsyncMock, return_value=7
    ), patch.object(
        scanner_module,
        "extract_metadata_from_message",
        return_value={"title": "Song"},
    ), patch.object(
        MusicDB, "get_channel", new_callable=AsyncMock, return_value={}
    ), patch.object(
        MusicDB, "update_channel", new_callable=AsyncMock
    ), patch.object(
        MusicDB, "upsert_track", new_callable=AsyncMock, return_value="track-7"
    ):
        await manager._scan_worker(
            5005, resume=False, generation=manager._new_generation(5005)
        )

    streamer.get_initial_chunk.assert_awaited_once_with(-1007, 7, size=65536)


@pytest.mark.asyncio
async def test_transient_ingest_failure_is_persisted_and_retried_on_next_scan():
    """A failed message must survive a scan boundary and be fetched again."""
    cid = 7001
    bad_id = 400
    manager = ChannelScanManager()
    audio_msg = MagicMock()
    audio_msg.id = bad_id
    audio_msg.empty = False
    audio_msg.audio = MagicMock()
    audio_msg.document = None
    audio_msg.chat.id = -1009

    bot = MagicMock()
    bot.me.username = "bot_0"

    async def get_messages(_cid, ids):
        return [audio_msg] if bad_id in ids else []

    bot.get_messages = AsyncMock(side_effect=get_messages)

    ingest_calls = 0

    async def flaky_ingest(_message, fetch_chunk=False):
        nonlocal ingest_calls
        ingest_calls += 1
        # The first scan's in-band slice retries all fail; the next scan's
        # deferred retry succeeds.
        if ingest_calls <= scanner_module.MAX_FETCH_ATTEMPTS:
            raise scanner_module.AudioIngestError("temporary database blip")
        return f"track-{bad_id}"

    with patch.object(scanner_module, "get_scan_clients", lambda: [bot]), patch.object(
        scanner_module, "probe_last_message_id", new_callable=AsyncMock, return_value=bad_id
    ), patch.object(
        scanner_module, "process_audio_message", new_callable=AsyncMock, side_effect=flaky_ingest
    ), patch.object(
        MusicDB, "get_due_scan_failures", new_callable=AsyncMock, return_value=[], create=True
    ) as due, patch.object(
        MusicDB, "record_scan_failure", new_callable=AsyncMock, create=True
    ) as record_failure, patch.object(
        MusicDB, "clear_scan_failure", new_callable=AsyncMock, create=True
    ) as clear_failure, patch.object(
        MusicDB, "get_channel", new_callable=AsyncMock,
        return_value={"last_scanned_id": 0, "latest_msg_id": bad_id},
    ), patch.object(
        MusicDB, "update_channel", new_callable=AsyncMock
    ) as update_channel:
        started_at = time.time()
        await manager._scan_worker(cid, resume=False, generation=manager._new_generation(cid))

        record_failure.assert_awaited_once()
        channel_id, failed_id, attempts, next_retry_at = record_failure.await_args.args
        assert (channel_id, failed_id, attempts) == (cid, bad_id, 1)
        assert 290 <= next_retry_at - started_at <= 310  # five-minute backoff
        clear_failure.assert_not_awaited()

        # Simulate the backoff expiring: the next scan must fetch the failed ID
        # before any normal slice and clear the record once ingestion succeeds.
        due.return_value = [bad_id]
        bot.get_messages.reset_mock()
        await manager._scan_worker(cid, resume=False, generation=manager._new_generation(cid))

    first_batch = list(bot.get_messages.await_args_list[0].args[1])
    assert first_batch == [bad_id]
    clear_failure.assert_awaited_once_with(cid, bad_id)
    assert record_failure.await_count == 1
    final_writes = [
        call.args[1] for call in update_channel.await_args_list
        if "scan_status" in call.args[1]
    ]
    assert final_writes[-1]["last_scanned_id"] == 1
    assert all(call.args[0] == cid for call in due.await_args_list)


@pytest.mark.asyncio
async def test_persisted_failure_budget_is_bounded_and_then_marked_permanent():
    """Retries stop after the bounded budget; a corrupt message is retained."""
    cid = 7002
    bad_id = 10
    manager = ChannelScanManager()
    audio_msg = MagicMock()
    audio_msg.id = bad_id
    audio_msg.empty = False
    audio_msg.audio = MagicMock()
    audio_msg.document = None
    audio_msg.chat.id = -1010

    bot = MagicMock()
    bot.me.username = "bot_0"
    bot.get_messages = AsyncMock(
        side_effect=lambda _cid, ids: [audio_msg] if bad_id in ids else []
    )

    with patch.object(scanner_module, "get_scan_clients", lambda: [bot]), patch.object(
        scanner_module, "probe_last_message_id", new_callable=AsyncMock, return_value=200
    ), patch.object(
        scanner_module, "process_audio_message", new_callable=AsyncMock,
        side_effect=scanner_module.AudioIngestError("still broken"),
    ), patch.object(
        MusicDB, "get_due_scan_failures", new_callable=AsyncMock, return_value=[bad_id], create=True
    ), patch.object(
        MusicDB, "record_scan_failure", new_callable=AsyncMock, create=True
    ) as record_failure, patch.object(
        MusicDB, "clear_scan_failure", new_callable=AsyncMock, create=True
    ) as clear_failure, patch.object(
        MusicDB, "mark_scan_failure_permanent", new_callable=AsyncMock, create=True
    ) as mark_permanent, patch.object(
        MusicDB, "get_channel", new_callable=AsyncMock,
        return_value={"last_scanned_id": 0, "latest_msg_id": 200},
    ), patch.object(
        MusicDB, "update_channel", new_callable=AsyncMock
    ):
        for _ in range(scanner_module.MAX_SCAN_FAILURE_ATTEMPTS):
            await manager._scan_worker(
                cid, resume=False, generation=manager._new_generation(cid)
            )

    attempts = [call.args[2] for call in record_failure.await_args_list]
    assert attempts == list(range(1, scanner_module.MAX_SCAN_FAILURE_ATTEMPTS))
    # Give-up must never clear the record: the bad message stays marked so a
    # later scan cannot start retrying it from scratch.
    clear_failure.assert_not_awaited()
    mark_permanent.assert_awaited_once_with(cid, bad_id)
    next_retry_delays = [
        call.args[3] for call in record_failure.await_args_list
    ]
    assert len(next_retry_delays) == 2
    assert next_retry_delays[1] > next_retry_delays[0]


@pytest.mark.asyncio
async def test_cancel_bumps_generation_and_blocks_finishing_worker_status():
    """A cancel during the final status flush must not be overwritten."""
    cid = 7003
    manager = ChannelScanManager()
    generation = manager._new_generation(cid)
    writes = []

    async def record_update(_cid, fields):
        writes.append(fields.get("scan_status"))

    bot = MagicMock()
    bot.me.username = "bot_0"
    bot.get_messages = AsyncMock(return_value=[])
    original_flush = manager._flush_channel_updates

    async def cancel_during_flush(channel_id):
        await original_flush(channel_id)
        manager.cancel_scan(channel_id)

    manager._flush_channel_updates = cancel_during_flush
    with patch.object(scanner_module, "get_scan_clients", lambda: [bot]), patch.object(
        scanner_module, "probe_last_message_id", new_callable=AsyncMock, return_value=1
    ), patch.object(
        MusicDB, "get_due_scan_failures", new_callable=AsyncMock, return_value=[], create=True
    ), patch.object(
        MusicDB, "update_channel", new_callable=AsyncMock, side_effect=record_update
    ), patch.object(
        MusicDB, "get_channel", new_callable=AsyncMock, return_value={}
    ):
        await manager._scan_worker(cid, resume=False, generation=generation)
        await asyncio.sleep(0)  # let the scheduled cancellation write run

    assert manager._current_generation(cid) > generation
    assert "completed" not in writes and "stopped" not in writes
    assert "cancelled" in writes
    assert manager.get_progress(cid)["status"] == "cancelled"


@pytest.mark.asyncio
async def test_deferred_reload_watcher_is_replaced_when_reload_queues_more_work():
    """A watcher must not exit while its own reload left pending tokens."""
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(
        clients_module, "multi_clients", {0: MagicMock(), 1: MagicMock(), 2: MagicMock()}
    )
    monkeypatch.setattr(clients_module, "work_loads", {0: 0, 1: 0, 2: 0})
    monkeypatch.setattr(clients_module, "client_tokens", {1: "one", 2: "two"})
    monkeypatch.setattr(clients_module, "_pending_token_reloads", {1: None})
    monkeypatch.setattr(clients_module, "_pending_reload_task", None)
    monkeypatch.setattr(clients_module, "_pending_reload_wakeup", None)

    reload_tasks = []
    active_reloads = 0
    max_active_reloads = 0

    async def fake_reload(_tokens):
        nonlocal active_reloads, max_active_reloads
        active_reloads += 1
        max_active_reloads = max(max_active_reloads, active_reloads)
        reload_tasks.append(asyncio.current_task())
        try:
            if len(reload_tasks) == 1:
                # The first reload leaves a *new* deferred token behind.
                clients_module._pending_token_reloads[2] = "replacement"
            else:
                clients_module._pending_token_reloads.clear()
        finally:
            active_reloads -= 1
        return []

    monkeypatch.setattr(clients_module, "reload_multi_token_clients", fake_reload)
    try:
        clients_module._schedule_pending_reload()
        for _ in range(200):
            if len(reload_tasks) >= 2 and not clients_module._pending_token_reloads:
                break
            await asyncio.sleep(0.01)

        assert len(reload_tasks) >= 2
        assert reload_tasks[0] is not reload_tasks[1]  # a replacement watcher
        assert max_active_reloads == 1  # never two watchers at once
        assert clients_module._pending_token_reloads == {}
    finally:
        clients_module._pending_token_reloads.clear()
        clients_module._wake_pending_reload()
        task = clients_module._pending_reload_task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        monkeypatch.undo()


def test_client_workload_helpers_are_balanced_and_never_negative():
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(clients_module, "work_loads", {})
    try:
        clients_module.mark_client_busy(3)
        clients_module.mark_client_busy(3)
        assert clients_module.work_loads[3] == 2
        clients_module.mark_client_idle(3)
        assert clients_module.work_loads[3] == 1
        clients_module.mark_client_idle(3)
        clients_module.mark_client_idle(3)
        assert clients_module.work_loads[3] == 0
    finally:
        monkeypatch.undo()


def test_detached_workload_marks_expire_after_bounded_hold(monkeypatch):
    """An abandoned generation cannot pin a replacement client forever."""
    now = {"value": 100.0}
    monkeypatch.setattr(
        clients_module, "time", SimpleNamespace(monotonic=lambda: now["value"])
    )
    monkeypatch.setattr(clients_module, "work_loads", {1: 3})
    monkeypatch.setattr(clients_module, "_workload_marks", {})
    monkeypatch.setattr(clients_module, "_detached_workload_marks", {1: {"old-gen": 3}})
    monkeypatch.setattr(
        clients_module, "_detached_workload_since", {1: {"old-gen": 100.0}}
    )

    now["value"] = 100.0 + clients_module.DETACHED_WORKLOAD_MAX_HOLD_SECONDS - 0.01
    clients_module._expire_detached_workloads()
    assert clients_module.work_loads[1] == 3
    assert clients_module._detached_workload_marks[1] == {"old-gen": 3}

    now["value"] += 0.02
    clients_module._expire_detached_workloads()
    assert clients_module.work_loads[1] == 0
    assert clients_module._detached_workload_marks == {}
    assert clients_module._detached_workload_since == {}


@pytest.mark.asyncio
async def test_scanner_marks_pool_client_busy_while_fetching_messages():
    cid = 7004
    manager = ChannelScanManager()
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(clients_module, "multi_clients", {0: MagicMock(), 3: MagicMock()})
    monkeypatch.setattr(clients_module, "work_loads", {0: 0, 3: 0})
    bot = clients_module.multi_clients[3]
    bot.is_connected = True
    bot.me.username = "bot_3"
    observed = []

    async def get_messages(_cid, _ids):
        observed.append(clients_module.work_loads.get(3, 0))
        return []

    bot.get_messages = AsyncMock(side_effect=get_messages)
    try:
        with patch.object(scanner_module, "get_scan_clients", lambda: [bot]), patch.object(
            scanner_module, "probe_last_message_id", new_callable=AsyncMock, return_value=10
        ), patch.object(
            MusicDB, "get_due_scan_failures", new_callable=AsyncMock, return_value=[], create=True
        ), patch.object(
            MusicDB, "get_channel", new_callable=AsyncMock, return_value={}
        ), patch.object(
            MusicDB, "update_channel", new_callable=AsyncMock
        ):
            await manager._scan_worker(
                cid, resume=False, generation=manager._new_generation(cid)
            )
        assert observed and all(load >= 1 for load in observed)
        assert clients_module.work_loads[3] == 0
    finally:
        monkeypatch.undo()


@pytest.mark.asyncio
async def test_scanner_releases_client_workload_on_error_and_cancellation():
    cid = 7005
    manager = ChannelScanManager()
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(clients_module, "multi_clients", {0: MagicMock(), 4: MagicMock()})
    monkeypatch.setattr(clients_module, "work_loads", {0: 0, 4: 0})
    bot = clients_module.multi_clients[4]
    bot.is_connected = True
    bot.me.username = "bot_4"
    fetch_started = asyncio.Event()

    async def failing_fetch(_cid, _ids):
        raise RuntimeError("fetch unavailable")

    bot.get_messages = AsyncMock(side_effect=failing_fetch)
    try:
        with patch.object(scanner_module, "get_scan_clients", lambda: [bot]), patch.object(
            scanner_module, "probe_last_message_id", new_callable=AsyncMock, return_value=10
        ), patch.object(
            MusicDB, "get_due_scan_failures", new_callable=AsyncMock, return_value=[], create=True
        ), patch.object(
            MusicDB, "get_channel", new_callable=AsyncMock, return_value={}
        ), patch.object(
            MusicDB, "update_channel", new_callable=AsyncMock
        ):
            await manager._scan_worker(
                cid, resume=False, generation=manager._new_generation(cid)
            )
            assert clients_module.work_loads[4] == 0

            async def blocked_fetch(_cid, _ids):
                fetch_started.set()
                await asyncio.Event().wait()

            bot.get_messages = AsyncMock(side_effect=blocked_fetch)
            task = asyncio.create_task(
                manager._scan_worker(cid, resume=False, generation=manager._new_generation(cid))
            )
            await asyncio.wait_for(fetch_started.wait(), 1)
            # One whole-scan mark plus one per-fetch mark; both must be released.
            assert clients_module.work_loads[4] == 2
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            assert clients_module.work_loads[4] == 0
    finally:
        monkeypatch.undo()


def _audio_message(message_id: int, chat_id: int = -1099):
    message = MagicMock()
    message.id = message_id
    message.empty = False
    message.audio = MagicMock()
    message.document = None
    message.chat.id = chat_id
    return message


@pytest.mark.asyncio
async def test_due_failure_attempts_seed_budget_across_restarts():
    """A fresh process must continue the persisted 5min -> 15min -> give-up budget."""
    cid, bad_id = 7101, 321
    audio = _audio_message(bad_id)
    bot = MagicMock()
    bot.me.username = "bot_0"
    bot.get_messages = AsyncMock(
        side_effect=lambda _cid, ids: [audio] if bad_id in ids else []
    )
    manager = ChannelScanManager()  # simulates a process restart

    with patch.object(scanner_module, "get_scan_clients", lambda: [bot]), patch.object(
        scanner_module, "probe_last_message_id", new_callable=AsyncMock, return_value=bad_id
    ), patch.object(
        scanner_module, "process_audio_message", new_callable=AsyncMock,
        side_effect=scanner_module.AudioIngestError("still corrupt"),
    ), patch.object(
        MusicDB, "get_due_scan_failures", new_callable=AsyncMock,
        return_value=[{"message_id": bad_id, "attempts": 2}], create=True,
    ) as due, patch.object(
        MusicDB, "record_scan_failure", new_callable=AsyncMock, create=True
    ) as record, patch.object(
        MusicDB, "clear_scan_failure", new_callable=AsyncMock, create=True
    ) as clear, patch.object(
        MusicDB, "mark_scan_failure_permanent", new_callable=AsyncMock, create=True
    ) as mark_permanent, patch.object(
        MusicDB, "get_channel", new_callable=AsyncMock,
        return_value={"last_scanned_id": 0, "latest_msg_id": bad_id},
    ), patch.object(
        MusicDB, "update_channel", new_callable=AsyncMock
    ):
        await manager._scan_worker(cid, resume=False, generation=manager._new_generation(cid))

    assert due.await_args.kwargs["max_attempts"] == scanner_module.MAX_SCAN_FAILURE_ATTEMPTS
    # Seeded attempt 2 means this failure exhausts the budget immediately.
    record.assert_not_awaited()
    clear.assert_not_awaited()
    mark_permanent.assert_awaited_once_with(cid, bad_id)


@pytest.mark.asyncio
async def test_due_failure_attempts_seed_second_backoff():
    cid, bad_id = 7102, 322
    audio = _audio_message(bad_id)
    bot = MagicMock()
    bot.me.username = "bot_0"
    bot.get_messages = AsyncMock(
        side_effect=lambda _cid, ids: [audio] if bad_id in ids else []
    )
    manager = ChannelScanManager()
    started_at = time.time()

    with patch.object(scanner_module, "get_scan_clients", lambda: [bot]), patch.object(
        scanner_module, "probe_last_message_id", new_callable=AsyncMock, return_value=bad_id
    ), patch.object(
        scanner_module, "process_audio_message", new_callable=AsyncMock,
        side_effect=scanner_module.AudioIngestError("still corrupt"),
    ), patch.object(
        MusicDB, "get_due_scan_failures", new_callable=AsyncMock,
        return_value=[{"message_id": bad_id, "attempts": 1}], create=True,
    ), patch.object(
        MusicDB, "record_scan_failure", new_callable=AsyncMock, create=True
    ) as record, patch.object(
        MusicDB, "clear_scan_failure", new_callable=AsyncMock, create=True
    ) as clear, patch.object(
        MusicDB, "get_channel", new_callable=AsyncMock,
        return_value={"last_scanned_id": 0, "latest_msg_id": bad_id},
    ), patch.object(
        MusicDB, "update_channel", new_callable=AsyncMock
    ):
        await manager._scan_worker(cid, resume=False, generation=manager._new_generation(cid))

    record.assert_awaited_once()
    assert record.await_args.args[:3] == (cid, bad_id, 2)
    assert 900 <= record.await_args.args[3] - started_at <= 920
    clear.assert_not_awaited()


@pytest.mark.asyncio
async def test_scan_holds_client_busy_through_probe_and_fetch():
    cid = 7103
    manager = ChannelScanManager()
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(clients_module, "multi_clients", {0: MagicMock(), 5: MagicMock()})
    monkeypatch.setattr(clients_module, "work_loads", {0: 0, 5: 0})
    bot = clients_module.multi_clients[5]
    bot.is_connected = True
    bot.me.username = "bot_5"
    observed = {}

    async def probe(_client, _cid):
        observed["probe"] = clients_module.work_loads.get(5)
        return 10

    async def get_messages(_cid, _ids):
        observed["fetch"] = clients_module.work_loads.get(5)
        return []

    bot.get_messages = AsyncMock(side_effect=get_messages)
    try:
        with patch.object(scanner_module, "get_scan_clients", lambda: [bot]), patch.object(
            scanner_module, "probe_last_message_id", new_callable=AsyncMock, side_effect=probe
        ), patch.object(
            MusicDB, "get_due_scan_failures", new_callable=AsyncMock, return_value=[], create=True
        ), patch.object(
            MusicDB, "get_channel", new_callable=AsyncMock, return_value={}
        ), patch.object(
            MusicDB, "update_channel", new_callable=AsyncMock
        ):
            await manager._scan_worker(
                cid, resume=False, generation=manager._new_generation(cid)
            )
        assert observed["probe"] == 1  # whole-scan mark, before any fetch
        assert observed["fetch"] == 2  # whole-scan mark + per-fetch mark
        assert clients_module.work_loads[5] == 0
    finally:
        monkeypatch.undo()


@pytest.mark.asyncio
async def test_deferred_reload_waits_for_scan_to_finish():
    cid = 7104
    manager = ChannelScanManager()
    monkeypatch = pytest.MonkeyPatch()
    busy = MagicMock()
    busy.is_connected = True
    busy.me.username = "busy_bot"
    monkeypatch.setattr(clients_module, "multi_clients", {0: MagicMock(), 1: busy})
    monkeypatch.setattr(clients_module, "work_loads", {0: 0, 1: 0})
    monkeypatch.setattr(clients_module, "client_tokens", {1: "old-token"})
    monkeypatch.setattr(clients_module, "client_dc_map", {1: 1})
    monkeypatch.setattr(clients_module, "client_failures", {1: 0})
    monkeypatch.setattr(clients_module, "_pending_token_reloads", {})
    monkeypatch.setattr(clients_module, "_pending_reload_task", None)
    monkeypatch.setattr(clients_module, "_pending_reload_wakeup", None)
    fetch_started, release_fetch = asyncio.Event(), asyncio.Event()
    stopped = []

    async def blocked_fetch(_cid, _ids):
        fetch_started.set()
        await release_fetch.wait()
        return []

    async def fake_stop(client_id):
        stopped.append(client_id)
        clients_module.multi_clients.pop(client_id, None)
        clients_module.work_loads.pop(client_id, None)
        clients_module.client_tokens.pop(client_id, None)

    monkeypatch.setattr(clients_module, "stop_client", fake_stop)
    busy.get_messages = AsyncMock(side_effect=blocked_fetch)
    try:
        with patch.object(scanner_module, "get_scan_clients", lambda: [busy]), patch.object(
            scanner_module, "probe_last_message_id", new_callable=AsyncMock, return_value=10
        ), patch.object(
            MusicDB, "get_due_scan_failures", new_callable=AsyncMock, return_value=[], create=True
        ), patch.object(
            MusicDB, "get_channel", new_callable=AsyncMock, return_value={}
        ), patch.object(
            MusicDB, "update_channel", new_callable=AsyncMock
        ):
            task = asyncio.create_task(
                manager._scan_worker(cid, resume=False, generation=manager._new_generation(cid))
            )
            await asyncio.wait_for(fetch_started.wait(), 1)
            await clients_module.reload_multi_token_clients([])
            assert clients_module._pending_token_reloads == {1: None}
            assert stopped == []  # the in-flight scan still owns the client

            release_fetch.set()
            await asyncio.wait_for(task, 2)
            for _ in range(200):
                if stopped:
                    break
                await asyncio.sleep(0.01)
        assert stopped == [1]
        assert clients_module.work_loads.get(1, 0) == 0
    finally:
        release_fetch.set()
        clients_module._pending_token_reloads.clear()
        clients_module._wake_pending_reload()
        watcher = clients_module._pending_reload_task
        if watcher is not None and not watcher.done():
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
        monkeypatch.undo()


@pytest.mark.parametrize("failing_step", ["get_channel", "probe", "due_failures"])
@pytest.mark.asyncio
async def test_prescan_failure_writes_error_status(failing_step):
    cid = 7105
    manager = ChannelScanManager()
    bot = MagicMock()
    bot.me.username = "bot_0"
    bot.get_messages = AsyncMock(return_value=[])

    get_channel = AsyncMock(return_value={})
    probe = AsyncMock(return_value=10)
    due = AsyncMock(return_value=[])
    if failing_step == "get_channel":
        get_channel.side_effect = RuntimeError("channel read failed")
    elif failing_step == "probe":
        probe.side_effect = RuntimeError("probe failed")
    else:
        due.side_effect = RuntimeError("failure store unavailable")

    with patch.object(scanner_module, "get_scan_clients", lambda: [bot]), patch.object(
        scanner_module, "probe_last_message_id", new_callable=AsyncMock, side_effect=probe
    ), patch.object(
        MusicDB, "get_due_scan_failures", new_callable=AsyncMock, side_effect=due, create=True
    ), patch.object(
        MusicDB, "get_channel", new_callable=AsyncMock, side_effect=get_channel
    ), patch.object(
        MusicDB, "update_channel", new_callable=AsyncMock
    ) as update_channel:
        await manager._scan_worker(cid, resume=False, generation=manager._new_generation(cid))

    writes = [
        call.args[1].get("scan_status") for call in update_channel.await_args_list
    ]
    assert writes[-1] == "error"
    assert manager.get_progress(cid)["status"] == "error"


@pytest.mark.asyncio
async def test_worker_error_cancels_sibling_and_surfaces_once():
    cid = 7106
    manager = ChannelScanManager()
    bot0, bot1 = MagicMock(), MagicMock()
    bot0.me.username = "bot_0"
    bot1.me.username = "bot_1"
    allow_bot0, sibling_blocked, sibling_cancelled = (
        asyncio.Event(), asyncio.Event(), asyncio.Event()
    )

    class ExplodingMessage:
        @property
        def empty(self):
            raise RuntimeError("malformed message payload")

    async def fast_fetch(_cid, _ids):
        await allow_bot0.wait()
        return [ExplodingMessage()]

    async def slow_fetch(_cid, _ids):
        sibling_blocked.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            sibling_cancelled.set()
            raise
        return []

    bot0.get_messages = AsyncMock(side_effect=fast_fetch)
    bot1.get_messages = AsyncMock(side_effect=slow_fetch)

    with patch.object(scanner_module, "get_scan_clients", lambda: [bot0, bot1]), patch.object(
        scanner_module, "probe_last_message_id", new_callable=AsyncMock,
        return_value=2 * scanner_module.SCAN_BATCH_SIZE,
    ), patch.object(
        MusicDB, "get_due_scan_failures", new_callable=AsyncMock, return_value=[], create=True
    ), patch.object(
        MusicDB, "get_channel", new_callable=AsyncMock, return_value={}
    ), patch.object(
        MusicDB, "update_channel", new_callable=AsyncMock
    ) as update_channel:
        task = asyncio.create_task(
            manager._scan_worker(cid, resume=False, generation=manager._new_generation(cid))
        )
        await asyncio.wait_for(sibling_blocked.wait(), 1)
        allow_bot0.set()
        await asyncio.wait_for(task, 2)

    assert sibling_cancelled.is_set()
    statuses = [
        call.args[1].get("scan_status") for call in update_channel.await_args_list
    ]
    assert statuses.count("error") == 1
    assert manager.get_progress(cid)["status"] == "error"


@pytest.mark.asyncio
async def test_cancelled_reload_watcher_is_replaced_unless_shutting_down():
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(clients_module, "multi_clients", {0: MagicMock(), 1: MagicMock()})
    monkeypatch.setattr(clients_module, "work_loads", {0: 0, 1: 2})
    monkeypatch.setattr(clients_module, "_pending_token_reloads", {1: "new-token"})
    monkeypatch.setattr(clients_module, "_pending_reload_task", None)
    monkeypatch.setattr(clients_module, "_pending_reload_wakeup", None)
    monkeypatch.setattr(clients_module, "_reload_shutdown", False)
    try:
        clients_module._schedule_pending_reload()
        first = clients_module._pending_reload_task
        assert first is not None
        await asyncio.sleep(0)
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)

        replacement = clients_module._pending_reload_task
        assert replacement is not first
        assert replacement is not None and not replacement.done()

        clients_module.mark_reload_shutdown()
        replacement.cancel()
        await asyncio.gather(replacement, return_exceptions=True)
        # Shutdown suppresses replacement so no orphan watcher survives.
        assert clients_module._pending_reload_task is None
    finally:
        clients_module._pending_token_reloads.clear()
        clients_module._wake_pending_reload()
        watcher = clients_module._pending_reload_task
        if watcher is not None and not watcher.done():
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
        monkeypatch.undo()


@pytest.mark.asyncio
async def test_pause_resume_rejected_after_scan_and_flags_cleared():
    cid = 7107
    manager = ChannelScanManager()
    bot = MagicMock()
    bot.me.username = "bot_0"
    fetch_started, release_fetch = asyncio.Event(), asyncio.Event()

    async def blocked_fetch(_cid, _ids):
        fetch_started.set()
        await release_fetch.wait()
        return []

    bot.get_messages = AsyncMock(side_effect=blocked_fetch)
    with patch.object(scanner_module, "get_scan_clients", lambda: [bot]), patch.object(
        scanner_module, "probe_last_message_id", new_callable=AsyncMock, return_value=10
    ), patch.object(
        MusicDB, "get_due_scan_failures", new_callable=AsyncMock, return_value=[], create=True
    ), patch.object(
        MusicDB, "get_channel", new_callable=AsyncMock, return_value={}
    ), patch.object(
        MusicDB, "update_channel", new_callable=AsyncMock
    ):
        task = asyncio.create_task(
            manager._scan_worker(cid, resume=False, generation=manager._new_generation(cid))
        )
        await asyncio.wait_for(fetch_started.wait(), 1)
        assert manager.pause_scan(cid) is True
        assert manager.get_progress(cid)["status"] == "paused"
        assert manager.resume_scan(cid) is True
        assert manager.get_progress(cid)["status"] == "scanning"

        release_fetch.set()
        await asyncio.wait_for(task, 2)

    assert cid not in manager._pause_flags
    assert cid not in manager._active_workers
    assert manager.pause_scan(cid) is False
    assert manager.resume_scan(cid) is False
    assert manager.get_progress(cid)["status"] in ("completed", "stopped")


@pytest.mark.asyncio
async def test_due_batch_fetch_splits_around_hard_id_and_clears_empty():
    cid, bad_id, empty_id = 7108, 3, 5
    due_ids = [1, 2, bad_id, 4, empty_id]
    manager = ChannelScanManager()
    batches = []

    def get_messages(_cid, ids):
        ids = list(ids)
        batches.append(ids)
        if bad_id in ids:
            raise RuntimeError("hard failure for one id")
        return [
            _audio_message(mid) for mid in ids if mid != empty_id
        ] + ([_empty_message(empty_id)] if empty_id in ids else [])

    bot = MagicMock()
    bot.me.username = "bot_0"
    bot.get_messages = AsyncMock(side_effect=get_messages)

    with patch.object(scanner_module, "get_scan_clients", lambda: [bot]), patch.object(
        scanner_module, "probe_last_message_id", new_callable=AsyncMock, return_value=5
    ), patch.object(
        scanner_module, "process_audio_message", new_callable=AsyncMock, return_value="track"
    ), patch.object(
        MusicDB, "get_due_scan_failures", new_callable=AsyncMock,
        return_value=[{"message_id": mid, "attempts": 1} for mid in due_ids], create=True,
    ), patch.object(
        MusicDB, "record_scan_failure", new_callable=AsyncMock, create=True
    ) as record, patch.object(
        MusicDB, "clear_scan_failure", new_callable=AsyncMock, create=True
    ) as clear, patch.object(
        MusicDB, "get_channel", new_callable=AsyncMock,
        return_value={"last_scanned_id": 5, "latest_msg_id": 5},
    ), patch.object(
        MusicDB, "update_channel", new_callable=AsyncMock
    ):
        await manager._scan_worker(cid, resume=False, generation=manager._new_generation(cid))

    assert [bad_id] in batches  # subdivision isolated the bad id
    assert any(len(batch) < len(due_ids) for batch in batches)
    cleared = {call.args[1] for call in clear.await_args_list}
    assert cleared == {1, 2, 4, empty_id}
    assert bad_id not in cleared
    record.assert_not_awaited()


def _empty_message(message_id: int):
    message = MagicMock()
    message.id = message_id
    message.empty = True
    message.audio = MagicMock()
    message.document = None
    return message


async def _cleanup_pending_reload():
    """Reset the module-level watcher between deferred-reload tests."""
    clients_module._pending_token_reloads.clear()
    clients_module._pending_reload_since.clear()
    clients_module._wake_pending_reload()
    watcher = clients_module._pending_reload_task
    if watcher is not None and not watcher.done():
        watcher.cancel()
    if watcher is not None:
        await asyncio.gather(watcher, return_exceptions=True)
    clients_module._pending_reload_task = None


@pytest.mark.asyncio
async def test_deferred_reload_force_applies_after_bounded_hold(monkeypatch):
    """A hung scan cannot hold a revoked token past the bounded hold time."""
    busy = MagicMock()
    busy.is_connected = True
    monkeypatch.setattr(clients_module, "multi_clients", {0: MagicMock(), 1: busy})
    monkeypatch.setattr(clients_module, "work_loads", {0: 0, 1: 3})
    monkeypatch.setattr(clients_module, "client_tokens", {1: "old-token"})
    monkeypatch.setattr(clients_module, "client_dc_map", {1: 1})
    monkeypatch.setattr(clients_module, "client_failures", {1: 0})
    monkeypatch.setattr(clients_module, "_reload_shutdown", False)
    monkeypatch.setattr(clients_module, "PENDING_RELOAD_MAX_HOLD_SECONDS", 0.2)
    stopped, started = [], []

    async def fake_stop(cid):
        stopped.append(cid)
        clients_module.multi_clients.pop(cid, None)
        clients_module.work_loads.pop(cid, None)
        clients_module.client_tokens.pop(cid, None)

    async def fake_start(cid, token):
        started.append((cid, token))
        clients_module.multi_clients[cid] = MagicMock()
        clients_module.work_loads[cid] = 0
        clients_module.client_tokens[cid] = token

    monkeypatch.setattr(clients_module, "stop_client", fake_stop)
    monkeypatch.setattr(clients_module, "start_client", fake_start)
    try:
        await clients_module.reload_multi_token_clients([])
        assert clients_module._pending_token_reloads == {1: None}
        assert stopped == []  # still deferred while the scan is in flight

        for _ in range(200):
            if stopped:
                break
            await asyncio.sleep(0.01)
        assert stopped == [1]
        assert clients_module._pending_token_reloads == {}
    finally:
        await _cleanup_pending_reload()
        monkeypatch.undo()


@pytest.mark.asyncio
async def test_forced_swap_detached_marks_expire_without_releasing_replacement(monkeypatch):
    """A forced swap must not leave its old workload attached to the new bot."""
    now = {"value": 100.0}
    busy = MagicMock()
    busy.is_connected = True
    monkeypatch.setattr(clients_module, "multi_clients", {0: MagicMock(), 1: busy})
    monkeypatch.setattr(clients_module, "work_loads", {0: 0, 1: 3})
    monkeypatch.setattr(clients_module, "_workload_marks", {1: {"old-gen": 3}})
    monkeypatch.setattr(clients_module, "_detached_workload_marks", {})
    monkeypatch.setattr(clients_module, "_detached_workload_since", {})
    monkeypatch.setattr(clients_module, "client_tokens", {1: "old-token"})
    monkeypatch.setattr(clients_module, "client_dc_map", {1: 1})
    monkeypatch.setattr(clients_module, "client_failures", {1: 0})
    monkeypatch.setattr(clients_module, "_pending_token_reloads", {})
    monkeypatch.setattr(clients_module, "_pending_reload_since", {})
    monkeypatch.setattr(clients_module, "_reload_shutdown", False)
    monkeypatch.setattr(clients_module, "DETACHED_WORKLOAD_MAX_HOLD_SECONDS", 0.05)
    monkeypatch.setattr(
        clients_module, "time", SimpleNamespace(monotonic=lambda: now["value"])
    )
    stopped, started = [], []

    async def fake_stop(client_id):
        stopped.append(client_id)
        clients_module.multi_clients.pop(client_id, None)
        clients_module.client_tokens.pop(client_id, None)

    async def fake_start(client_id, token):
        started.append((client_id, token))
        clients_module.multi_clients[client_id] = MagicMock()
        clients_module.work_loads[client_id] = 0
        clients_module.client_tokens[client_id] = token

    monkeypatch.setattr(clients_module, "stop_client", fake_stop)
    monkeypatch.setattr(clients_module, "start_client", fake_start)
    try:
        await clients_module.reload_multi_token_clients(["new-token"], force_ids={1})
        assert stopped == [1]
        assert started == [(1, "new-token")]
        assert clients_module.work_loads[1] == 3
        assert clients_module._detached_workload_marks[1] == {"old-gen": 3}

        now["value"] += 0.06
        await clients_module.reload_multi_token_clients(["new-token"])
        assert clients_module.work_loads[1] == 0
        assert clients_module._detached_workload_marks == {}
        assert clients_module._detached_workload_since == {}

        # The old generation's late release must not touch the replacement's
        # new marks, even though both are on the same client index.
        clients_module.mark_client_busy(1, owner="new-gen")
        clients_module.mark_client_idle(1, owner="old-gen")
        assert clients_module.work_loads[1] == 1
        clients_module.mark_client_idle(1, owner="new-gen")
        assert clients_module.work_loads[1] == 0
    finally:
        await _cleanup_pending_reload()
        monkeypatch.undo()


@pytest.mark.asyncio
async def test_failed_deferred_reload_retries_with_backoff_and_keeps_pending(monkeypatch):
    """A failed reload must not abandon pendings or spin in a hot loop."""
    monkeypatch.setattr(clients_module, "_pending_token_reloads", {1: "new-token"})
    monkeypatch.setattr(clients_module, "_pending_reload_since", {1: time.monotonic()})
    monkeypatch.setattr(clients_module, "_pending_reload_task", None)
    monkeypatch.setattr(clients_module, "_pending_reload_wakeup", None)
    monkeypatch.setattr(clients_module, "_reload_shutdown", False)
    monkeypatch.setattr(clients_module, "work_loads", {1: 0})
    monkeypatch.setattr(clients_module, "PENDING_RELOAD_RETRY_BASE_SECONDS", 0.05)
    attempts = []

    async def flaky_reload(_tokens):
        attempts.append(time.monotonic())
        if len(attempts) == 1:
            raise RuntimeError("temporary reload failure")
        clients_module._pending_token_reloads.clear()
        return []

    monkeypatch.setattr(clients_module, "reload_multi_token_clients", flaky_reload)
    try:
        clients_module._schedule_pending_reload()
        for _ in range(200):
            if len(attempts) >= 2 and not clients_module._pending_token_reloads:
                break
            await asyncio.sleep(0.01)
        assert len(attempts) >= 2
        assert attempts[1] - attempts[0] >= 0.04  # backed off, not a hot loop
        assert clients_module._pending_token_reloads == {}
    finally:
        await _cleanup_pending_reload()
        monkeypatch.undo()


@pytest.mark.asyncio
async def test_stale_scanning_write_restores_new_generation_status():
    """A status write in flight during a scan swap must not overwrite 'scanning'."""
    cid = 7110
    manager = ChannelScanManager()
    old_generation = manager._new_generation(cid)
    first_write = asyncio.Event()
    release_first = asyncio.Event()
    new_scanning = asyncio.Event()
    writes: list[dict] = []

    async def record_update(_cid, fields):
        generation = fields.get("scan_generation")
        status = fields.get("scan_status")
        writes.append(dict(fields))
        if generation == old_generation and status == "scanning" and not first_write.is_set():
            first_write.set()
            await release_first.wait()
        if generation != old_generation and status == "scanning":
            new_scanning.set()

    bot = MagicMock()
    bot.me.username = "old"
    bot.get_messages = AsyncMock(return_value=[])
    with patch.object(scanner_module, "get_scan_clients", lambda: [bot]), patch.object(
        scanner_module, "probe_last_message_id", new_callable=AsyncMock, return_value=10
    ), patch.object(
        MusicDB, "get_due_scan_failures", new_callable=AsyncMock, return_value=[], create=True
    ), patch.object(
        MusicDB, "get_permanent_scan_failures", new_callable=AsyncMock, return_value=[]
    ), patch.object(
        MusicDB, "get_channel", new_callable=AsyncMock, return_value={}
    ), patch.object(
        MusicDB, "update_channel", new_callable=AsyncMock, side_effect=record_update
    ):
        old_task = asyncio.create_task(
            manager._scan_worker(cid, resume=False, generation=old_generation)
        )
        await asyncio.wait_for(first_write.wait(), 1)
        new_generation = manager._new_generation(cid)
        await manager._write_generation_safe(cid, new_generation, {"scan_status": "scanning"})
        await asyncio.wait_for(new_scanning.wait(), 1)
        release_first.set()
        await asyncio.wait_for(old_task, 2)

    stale_index = next(
        i for i, fields in enumerate(writes)
        if fields.get("scan_generation") == old_generation
        and fields.get("scan_status") == "scanning"
    )
    restore = [
        fields for fields in writes[stale_index + 1:]
        if fields.get("scan_generation") == new_generation
        and fields.get("scan_status") == "scanning"
    ]
    assert restore  # the stale write was repaired after the await
    assert restore[-1]["scan_generation"] == new_generation


@pytest.mark.asyncio
async def test_pause_wake_rechecks_generation_before_taking_a_slice():
    """Resuming a superseded scan must not fetch another slice."""
    cid = 7111
    manager = ChannelScanManager()
    calls = 0
    second_fetch = asyncio.Event()
    release_second = asyncio.Event()

    async def get_messages(_cid, _ids):
        nonlocal calls
        calls += 1
        if calls == 2:
            second_fetch.set()
            await release_second.wait()
        return []

    bot = MagicMock()
    bot.me.username = "bot_0"
    bot.get_messages = AsyncMock(side_effect=get_messages)
    with patch.object(scanner_module, "get_scan_clients", lambda: [bot]), patch.object(
        scanner_module, "probe_last_message_id", new_callable=AsyncMock,
        return_value=2 * scanner_module.SCAN_BATCH_SIZE,
    ), patch.object(
        MusicDB, "get_due_scan_failures", new_callable=AsyncMock, return_value=[], create=True
    ), patch.object(
        MusicDB, "get_permanent_scan_failures", new_callable=AsyncMock, return_value=[]
    ), patch.object(
        MusicDB, "get_channel", new_callable=AsyncMock, return_value={}
    ), patch.object(
        MusicDB, "update_channel", new_callable=AsyncMock
    ):
        generation = manager._new_generation(cid)
        task = asyncio.create_task(
            manager._scan_worker(cid, resume=False, generation=generation)
        )
        try:
            await asyncio.wait_for(second_fetch.wait(), 2)
            assert manager.pause_scan(cid) is True
            release_second.set()
            await asyncio.sleep(0.05)  # let the worker park on the pause event
            assert not task.done()
            assert calls == 2
            manager._new_generation(cid)  # a newer scan supersedes this worker
            manager._pause_flags[cid].set()
            await asyncio.wait_for(task, 2)
        finally:
            release_second.set()
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    assert calls == 2  # no third slice after the wake


@pytest.mark.asyncio
async def test_permanent_failure_is_skipped_by_later_scans():
    """An exhausted message is never fetched again for an in-band retry."""
    cid, bad_id = 7112, 20
    manager = ChannelScanManager()
    audio = _audio_message(bad_id)
    bot = MagicMock()
    bot.me.username = "bot_0"
    bot.get_messages = AsyncMock(
        side_effect=lambda _cid, ids: [audio] if bad_id in ids else []
    )
    ingest_calls = []

    async def always_fails(_message, fetch_chunk=False):
        ingest_calls.append(_message.id)
        raise scanner_module.AudioIngestError("corrupt payload")

    permanent_getter = AsyncMock(side_effect=[[], [], [], [bad_id]])
    with patch.object(scanner_module, "get_scan_clients", lambda: [bot]), patch.object(
        scanner_module, "probe_last_message_id", new_callable=AsyncMock, return_value=bad_id
    ), patch.object(
        scanner_module, "process_audio_message", new_callable=AsyncMock, side_effect=always_fails
    ), patch.object(
        MusicDB, "get_due_scan_failures", new_callable=AsyncMock, return_value=[], create=True
    ), patch.object(
        MusicDB, "get_permanent_scan_failures", permanent_getter
    ), patch.object(
        MusicDB, "record_scan_failure", new_callable=AsyncMock, create=True
    ) as record, patch.object(
        MusicDB, "clear_scan_failure", new_callable=AsyncMock, create=True
    ) as clear, patch.object(
        MusicDB, "mark_scan_failure_permanent", new_callable=AsyncMock, create=True
    ) as mark_permanent, patch.object(
        MusicDB, "get_channel", new_callable=AsyncMock,
        return_value={"last_scanned_id": 0, "latest_msg_id": bad_id},
    ), patch.object(
        MusicDB, "update_channel", new_callable=AsyncMock
    ):
        for _ in range(scanner_module.MAX_SCAN_FAILURE_ATTEMPTS + 1):
            await manager._scan_worker(
                cid, resume=False, generation=manager._new_generation(cid)
            )

    # Three in-band slice retries per scan, over three scans; the fourth scan
    # sees the permanent record and never attempts ingestion again.
    assert ingest_calls == [bad_id] * (
        scanner_module.MAX_FETCH_ATTEMPTS * scanner_module.MAX_SCAN_FAILURE_ATTEMPTS
    )
    assert record.await_count == scanner_module.MAX_SCAN_FAILURE_ATTEMPTS - 1
    clear.assert_not_awaited()
    mark_permanent.assert_awaited_once_with(cid, bad_id)


@pytest.mark.asyncio
async def test_failed_helper_start_keeps_pending_token(monkeypatch):
    """A swallowed start failure must not consume the configured replacement."""
    busy = MagicMock()
    busy.is_connected = True
    monkeypatch.setattr(clients_module, "multi_clients", {0: MagicMock(), 1: busy})
    monkeypatch.setattr(clients_module, "work_loads", {0: 0, 1: 0})
    monkeypatch.setattr(clients_module, "client_tokens", {1: "old-token"})
    monkeypatch.setattr(clients_module, "client_dc_map", {1: 1})
    monkeypatch.setattr(clients_module, "client_failures", {1: 0})
    monkeypatch.setattr(clients_module, "_pending_token_reloads", {})
    monkeypatch.setattr(clients_module, "_pending_reload_since", {})
    stopped = []

    async def fake_stop(client_id):
        stopped.append(client_id)
        clients_module.multi_clients.pop(client_id, None)
        clients_module.work_loads.pop(client_id, None)

    async def failed_start(_client_id, _token):
        # start_client() logs and returns None instead of raising.
        return None

    monkeypatch.setattr(clients_module, "stop_client", fake_stop)
    monkeypatch.setattr(clients_module, "start_client", failed_start)
    try:
        await clients_module.reload_multi_token_clients(["new-token"])
        assert stopped == [1]
        assert clients_module._pending_token_reloads == {1: "new-token"}
        assert 1 in clients_module._pending_reload_since
    finally:
        await _cleanup_pending_reload()
        monkeypatch.undo()


@pytest.mark.asyncio
async def test_generation_safe_write_ignores_already_superseded_generation():
    """A stale generation must be rejected before its DB write is attempted."""
    cid = 7117
    manager = ChannelScanManager()
    old_generation = manager._new_generation(cid)
    manager._new_generation(cid)  # superseded before _write_generation_safe runs
    writes = []

    async def record_update(_cid, fields):
        writes.append(dict(fields))

    with patch.object(
        MusicDB, "update_channel", new_callable=AsyncMock, side_effect=record_update
    ):
        await manager._write_generation_safe(
            cid, old_generation, {"scan_status": "completed", "last_scanned_id": 1}
        )

    assert writes == []


@pytest.mark.asyncio
async def test_generation_repair_rechecks_after_each_repair_await():
    """A repair itself can be superseded; the newest fields must win."""
    cid = 7118
    manager = ChannelScanManager()
    gen1 = manager._new_generation(cid)
    first_started, release_first = asyncio.Event(), asyncio.Event()
    repair_started, release_repair = asyncio.Event(), asyncio.Event()
    writes = []
    phase = "first"

    async def record_update(_cid, fields):
        fields = dict(fields)
        writes.append(fields)
        if phase == "first":
            first_started.set()
            await release_first.wait()
        elif phase == "repair":
            assert fields["scan_generation"] == gen2
            repair_started.set()
            await release_repair.wait()

    with patch.object(
        MusicDB, "update_channel", new_callable=AsyncMock, side_effect=record_update
    ):
        task = asyncio.create_task(
            manager._write_generation_safe(cid, gen1, {"scan_status": "scanning"})
        )
        await asyncio.wait_for(first_started.wait(), 1)
        gen2 = manager._new_generation(cid)
        manager._record_channel_write(cid, gen2, {"scan_status": "scanning"})
        phase = "repair"
        release_first.set()
        await asyncio.wait_for(repair_started.wait(), 1)

        # A third generation takes over while the gen2 repair is in flight.
        gen3 = manager._new_generation(cid)
        manager._record_channel_write(cid, gen3, {"scan_status": "paused"})
        phase = "final"
        release_repair.set()
        await asyncio.wait_for(task, 2)

    assert writes[-1]["scan_generation"] == gen3
    assert writes[-1]["scan_status"] == "paused"


@pytest.mark.asyncio
async def test_forced_token_swap_transfers_inflight_scan_marks(monkeypatch):
    """The old scan's release must not corrupt the replacement's workload."""
    cid = 7119
    manager = ChannelScanManager()
    old_bot = MagicMock()
    old_bot.is_connected = True
    old_bot.me.username = "old-bot"
    fetch_started, release_fetch = asyncio.Event(), asyncio.Event()

    async def blocked_fetch(_cid, _ids):
        fetch_started.set()
        await release_fetch.wait()
        return []

    old_bot.get_messages = AsyncMock(side_effect=blocked_fetch)
    monkeypatch.setattr(clients_module, "multi_clients", {0: MagicMock(), 1: old_bot})
    monkeypatch.setattr(clients_module, "work_loads", {0: 0, 1: 0})
    monkeypatch.setattr(clients_module, "client_tokens", {1: "old-token"})
    monkeypatch.setattr(clients_module, "client_dc_map", {1: 1})
    monkeypatch.setattr(clients_module, "client_failures", {1: 0})
    monkeypatch.setattr(clients_module, "_pending_token_reloads", {})
    monkeypatch.setattr(clients_module, "_pending_reload_since", {})
    stopped = []

    async def fake_stop(client_id):
        stopped.append(client_id)
        clients_module.multi_clients.pop(client_id, None)
        clients_module.work_loads.pop(client_id, None)

    async def fake_start(client_id, token):
        clients_module.multi_clients[client_id] = MagicMock()
        clients_module.work_loads[client_id] = 0
        clients_module.client_tokens[client_id] = token

    monkeypatch.setattr(clients_module, "stop_client", fake_stop)
    monkeypatch.setattr(clients_module, "start_client", fake_start)
    scan_task = None
    try:
        with patch.object(scanner_module, "get_scan_clients", lambda: [old_bot]), patch.object(
            scanner_module, "probe_last_message_id", new_callable=AsyncMock, return_value=10
        ), patch.object(
            MusicDB, "get_due_scan_failures", new_callable=AsyncMock, return_value=[]
        ), patch.object(
            MusicDB, "get_channel", new_callable=AsyncMock, return_value={}
        ), patch.object(
            MusicDB, "update_channel", new_callable=AsyncMock
        ):
            scan_task = asyncio.create_task(
                manager._scan_worker(
                    cid, resume=False, generation=manager._new_generation(cid)
                )
            )
            await asyncio.wait_for(fetch_started.wait(), 1)
            assert clients_module.work_loads[1] == 2  # whole-scan + per-fetch

            await clients_module.reload_multi_token_clients(
                ["new-token"], force_ids={1}
            )
            assert stopped == [1]
            # The replacement inherits the held marks: a pending change cannot
            # look idle while the abandoned scan is still mid-fetch.
            assert clients_module.work_loads[1] == 2

            await clients_module.reload_multi_token_clients(["another-token"])
            assert clients_module._pending_token_reloads == {1: "another-token"}
            assert stopped == [1]  # not stopped again while marks are held

            release_fetch.set()
            await asyncio.wait_for(scan_task, 2)
            # The old scan released exactly its own two marks once each.
            assert clients_module.work_loads[1] == 0
    finally:
        release_fetch.set()
        if scan_task is not None and not scan_task.done():
            scan_task.cancel()
            await asyncio.gather(scan_task, return_exceptions=True)
        await _cleanup_pending_reload()
        monkeypatch.undo()


@pytest.mark.asyncio
async def test_schedule_pending_reload_refuses_work_after_shutdown(monkeypatch):
    """A post-shutdown schedule call must not create a new watcher."""
    monkeypatch.setattr(clients_module, "_pending_token_reloads", {1: "revoked-token"})
    monkeypatch.setattr(clients_module, "_pending_reload_since", {})
    monkeypatch.setattr(clients_module, "_pending_reload_task", None)
    monkeypatch.setattr(clients_module, "_pending_reload_wakeup", None)
    monkeypatch.setattr(clients_module, "_reload_shutdown", False)
    try:
        clients_module.mark_reload_shutdown()
        clients_module._schedule_pending_reload()
        assert clients_module._pending_reload_task is None

        # The guard is specific to shutdown: normal operation still watches.
        monkeypatch.setattr(clients_module, "_reload_shutdown", False)
        clients_module._schedule_pending_reload()
        watcher = clients_module._pending_reload_task
        assert watcher is not None and not watcher.done()
    finally:
        await _cleanup_pending_reload()
        monkeypatch.undo()


@pytest.mark.asyncio
async def test_reply_text_uses_kurigram_preview_options(monkeypatch):
    class LinkPreviewOptions:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    monkeypatch.setattr(start_module, "_LINK_PREVIEW_OPTIONS", LinkPreviewOptions)
    message = _message()

    await start_module._reply_text(message, "hello", disable_web_page_preview=True)

    kwargs = message.reply_text.call_args.kwargs
    assert "disable_web_page_preview" not in kwargs
    assert kwargs["link_preview_options"].kwargs == {"is_disabled": True}


@pytest.mark.asyncio
async def test_reply_text_uses_preview_flags_without_options_class(monkeypatch):
    monkeypatch.setattr(start_module, "_LINK_PREVIEW_OPTIONS", None)
    message = _message()

    await start_module._reply_text(
        message, "hello", disable_web_page_preview=True, quote=True
    )

    kwargs = message.reply_text.call_args.kwargs
    assert kwargs["disable_web_page_preview"] is True
    assert kwargs["quote"] is True
    assert "link_preview_options" not in kwargs

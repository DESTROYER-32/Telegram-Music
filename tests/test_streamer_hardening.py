"""Regression tests for streamer hardening: Kurigram compatibility and session cleanup."""

import asyncio
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pyrogram.errors import AuthKeyInvalid, AuthKeyUnregistered, SessionExpired

from Backend.streaming import streamer as streamer_module


# Run in a fresh interpreter so a fake errors module cannot leak into other
# tests. This mirrors Kurigram, where AuthKeyUnsynchronized does not exist.
_FAKE_CLIENT_SCRIPT = """
import sys
import types

import pyrogram
import pyrogram.errors  # noqa: F401 - load real submodules before replacing it
import pyrogram.file_id  # noqa: F401
import pyrogram.session  # noqa: F401

fake = types.ModuleType("pyrogram.errors")


class RPCError(Exception):
    CODE = None
    ID = None
    NAME = None


fake.RPCError = RPCError
fake.UnknownError = type("UnknownError", (RPCError,), {})
for _name in (
    "AuthBytesInvalid",
    "AuthKeyDuplicated",
    "AuthKeyInvalid",
    "AuthKeyPermEmpty",
    "AuthKeyUnregistered",
    "FileReferenceEmpty",
    "FileReferenceExpired",
    "FileReferenceInvalid",
    # Real Kurigram wheel name for the 406 fileref upgrade error.
    "FilerefUpgradeNeeded",
    "FloodWait",
    "SessionExpired",
    "SessionRevoked",
):
    setattr(fake, _name, type(_name, (RPCError,), {"ID": _name.upper(), "NAME": None}))

assert not hasattr(fake, "AuthKeyUnsynchronized")
sys.modules["pyrogram.errors"] = fake
pyrogram.errors = fake

from Backend.streaming import streamer


class Unsynchronized(Exception):
    ID = "AUTH_KEY_UNSYNCHRONIZED"
    NAME = None
    CODE = 500


class Unrelated401(Exception):
    ID = "SOME_OTHER_ERROR"
    NAME = None
    CODE = 401


class Unauthorized(Exception):
    # Kurigram shape: generic class, RPC name only in 'value'.
    ID = None
    NAME = "Unauthorized"
    CODE = 401

    def __init__(self, value):
        super().__init__(value)
        self.value = value


assert streamer._is_auth_key_error(Unsynchronized()), "RPC ID must be recognised"
assert not streamer._is_auth_key_error(Unrelated401()), "unrelated 401 must not match"
assert streamer._is_auth_key_error(Unauthorized("[401 AUTH_KEY_UNSYNCHRONIZED]"))
assert streamer._is_auth_key_error(Unauthorized("401 AUTH_KEY_UNSYNCHRONIZED"))
assert streamer._is_auth_key_error(Unauthorized("AUTH_KEY_UNSYNCHRONIZED (401)"))
assert not streamer._is_auth_key_error(Unauthorized("[401 SOMETHING_ELSE]"))
assert not streamer._is_auth_key_error(Unauthorized("401 SESSION_PASSWORD_NEEDED"))
assert all(
    getattr(cls, "__name__", "") != "AuthKeyUnsynchronized"
    for cls in streamer._AUTH_KEY_ERRORS
)
assert streamer._is_file_reference_error(fake.FilerefUpgradeNeeded())
assert fake.FilerefUpgradeNeeded in streamer._FILE_REFERENCE_ERRORS
assert any(
    getattr(cls, "__name__", "") == "FilerefUpgradeNeeded"
    for cls in streamer._FILE_REFERENCE_ERRORS
)
print("OK")
"""


def test_streamer_imports_without_auth_key_unsynchronized():
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [sys.executable, "-c", _FAKE_CLIENT_SCRIPT],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    assert "OK" in result.stdout


def test_auth_key_error_uses_rpc_id_from_error_value():
    class Unsynchronized(Exception):
        ID = "AUTH_KEY_UNSYNCHRONIZED"
        NAME = None
        CODE = 500

    class Unrelated(Exception):
        ID = "USER_DEACTIVATED"
        NAME = None
        CODE = 401

    assert streamer_module._is_auth_key_error(Unsynchronized())
    assert not streamer_module._is_auth_key_error(Unrelated())


def test_generic_unauthorized_value_reports_unsynchronized_auth_key():
    from pyrogram.errors import Unauthorized

    # Exact value captured from a live unknown_errors.txt run.
    # Kurigram exposes ``value`` as a read-only property, so set it via the
    # constructor.
    exc = Unauthorized("[401 AUTH_KEY_UNSYNCHRONIZED]")
    assert streamer_module._is_auth_key_error(exc)

    unrelated = Unauthorized("[401 USER_DEACTIVATED]")
    assert not streamer_module._is_auth_key_error(unrelated)

    class ClassLevelValue(Exception):
        CODE = 401
        value = "[401 AUTH_KEY_UNSYNCHRONIZED]"

    assert streamer_module._is_auth_key_error(ClassLevelValue())


class _GenericUnauthorized(Exception):
    CODE = 401
    NAME = "Unauthorized"

    def __init__(self, value: str):
        super().__init__(value)
        self.value = value


@pytest.mark.parametrize(
    "value",
    [
        "[401 AUTH_KEY_UNSYNCHRONIZED]",
        "401 AUTH_KEY_UNSYNCHRONIZED",
        "AUTH_KEY_UNSYNCHRONIZED (401)",
        "[401 SESSION_EXPIRED]",
        "401 SESSION_REVOKED",
        "AUTH_KEY_PERM_EMPTY (401)",
    ],
)
def test_all_dead_key_value_shapes_are_recognized(value):
    assert streamer_module._is_auth_key_error(_GenericUnauthorized(value))


@pytest.mark.parametrize(
    "value",
    [
        "401 SESSION_PASSWORD_NEEDED",
        "SESSION_PASSWORD_NEEDED (401)",
        "[401 SESSION_PASSWORD_NEEDED]",
        "401 USER_DEACTIVATED",
        "[401 USER_DEACTIVATED]",
        "401 PHONE_NUMBER_BANNED",
        "some unrelated message about 401 sessions",
    ],
)
def test_non_dead_key_401s_are_not_auth_key_failures(value):
    assert not streamer_module._is_auth_key_error(_GenericUnauthorized(value))


@pytest.mark.parametrize("error", [AuthKeyInvalid, AuthKeyUnregistered, SessionExpired])
def test_typed_pyrogram_auth_key_errors_still_work(error):
    assert streamer_module._is_auth_key_error(error())


def test_fileref_upgrade_needed_is_a_file_reference_failure():
    # The installed wheel exports FilerefUpgradeNeeded (406). Detection must
    # use the real class, not a locally invented lookalike; the RPC-name set is
    # the fallback for builds without that typed exception.
    from pyrogram import errors as pyrogram_errors

    upgrade_error = getattr(pyrogram_errors, "FilerefUpgradeNeeded", None)
    assert upgrade_error is not None, "installed wheel must export FilerefUpgradeNeeded"
    assert upgrade_error in streamer_module._FILE_REFERENCE_ERRORS
    assert streamer_module._is_file_reference_error(upgrade_error())

    class RpcOnlyUpgrade(Exception):
        ID = "FILEREF_UPGRADE_NEEDED"
        NAME = None
        CODE = 406

    assert streamer_module._is_file_reference_error(RpcOnlyUpgrade())
    assert "FILEREF_UPGRADE_NEEDED" in streamer_module._FILE_REFERENCE_NAMES


class _Storage:
    async def test_mode(self):
        return False

    async def dc_id(self):
        return 1

    async def auth_key(self):
        return b"auth-key"


@pytest.mark.asyncio
async def test_media_session_start_failure_stops_and_unregisters(monkeypatch):
    client = SimpleNamespace(media_sessions={}, storage=_Storage())

    class BrokenSession:
        def __init__(self, *args, **kwargs):
            self.stopped = False

        async def start(self):
            # Simulate a half-started session being published before start fails.
            client.media_sessions[1] = self
            raise RuntimeError("socket failed")

        async def stop(self):
            self.stopped = True

    created = []

    def session_factory(*args, **kwargs):
        session = BrokenSession(*args, **kwargs)
        created.append(session)
        return session

    monkeypatch.setattr(streamer_module, "Session", session_factory)
    streamer = streamer_module.AudioStreamer(client)

    with pytest.raises(RuntimeError, match="socket failed"):
        await streamer._get_media_session(1, client=client)

    assert created and created[0].stopped
    assert client.media_sessions == {}


@pytest.mark.asyncio
async def test_media_session_retire_checks_identity_and_stops_once():
    from Backend.streaming.streamer import AudioStreamer

    client = SimpleNamespace(media_sessions={})
    streamer = AudioStreamer(client)  # type: ignore[arg-type]
    original = MagicMock()
    original.stop = AsyncMock()
    client.media_sessions[2] = original
    replacement = MagicMock()
    replacement.stop = AsyncMock()

    # A concurrent stream already owns the dc: never stop its fresh session.
    assert not await streamer._retire_media_session(client, 2, replacement)
    assert client.media_sessions[2] is original
    original.stop.assert_not_awaited()
    replacement.stop.assert_not_awaited()

    assert await streamer._retire_media_session(client, 2, original)
    assert 2 not in client.media_sessions
    original.stop.assert_awaited_once()

    # Re-registering the same object cannot trigger a cascading second stop.
    client.media_sessions[2] = original
    assert not await streamer._retire_media_session(client, 2, original)
    original.stop.assert_awaited_once()


@pytest.mark.asyncio
async def test_stream_refreshes_retired_session_instead_of_sending_on_it(monkeypatch):
    from Backend.streaming.streamer import AudioStreamer

    payload = b"z" * 1024
    stale = MagicMock()
    stale.stop = AsyncMock()
    stale.send = AsyncMock(side_effect=AuthKeyUnregistered())
    fresh = MagicMock()
    fresh.stop = AsyncMock()
    fresh.send = AsyncMock(return_value=SimpleNamespace(bytes=payload))

    client = MagicMock()
    client.media_sessions = {2: stale}
    streamer = AudioStreamer(client)

    acquisitions = []

    async def get_session(dc_id, client=None):
        acquisitions.append(dc_id)
        return stale if len(acquisitions) == 1 else fresh

    monkeypatch.setattr(streamer, "get_file_properties", AsyncMock(return_value=MagicMock(dc_id=2)))
    monkeypatch.setattr(streamer, "_get_media_session", AsyncMock(side_effect=get_session))
    monkeypatch.setattr(
        "Backend.telegram.clients.select_best_client",
        lambda dc_id: (0, client),
    )
    monkeypatch.setattr("Backend.telegram.clients.client_failures", {})
    monkeypatch.setattr("Backend.telegram.clients.work_loads", {})
    monkeypatch.setattr(streamer_module.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(
        "Backend.database.db.MusicDB.get_cached_setting",
        lambda key, default=None: default,
    )

    out = b"".join([
        chunk async for chunk in streamer.stream_range(-100111, 1, 0, len(payload) - 1)
    ])

    assert out == payload
    stale.send.assert_awaited_once()  # no further sends after it was stopped
    stale.stop.assert_awaited_once()
    fresh.send.assert_awaited()
    assert streamer._session_retired(stale)
    assert not streamer._session_retired(fresh)


@pytest.mark.asyncio
async def test_stream_range_awaits_cancelled_producer_before_returning(monkeypatch):
    """Closing a stream early must not leave producer bookkeeping running."""
    from Backend.streaming.streamer import AudioStreamer

    first_chunk = b"a" * 65536
    send_calls = 0
    cancellation_finished = asyncio.Event()
    never_released = asyncio.Event()

    async def send(_request, timeout=None):
        nonlocal send_calls
        send_calls += 1
        if send_calls == 1:
            return SimpleNamespace(bytes=first_chunk)
        try:
            await never_released.wait()
        except asyncio.CancelledError:
            await asyncio.sleep(0.05)
            cancellation_finished.set()
            raise

    session = MagicMock()
    session.send = AsyncMock(side_effect=send)
    client = MagicMock()
    client.media_sessions = {2: session}
    streamer = AudioStreamer(client)

    monkeypatch.setattr(
        streamer, "get_file_properties", AsyncMock(return_value=MagicMock(dc_id=2))
    )
    monkeypatch.setattr(streamer, "_get_media_session", AsyncMock(return_value=session))
    monkeypatch.setattr(
        "Backend.telegram.clients.select_best_client", lambda dc_id: (0, client)
    )
    monkeypatch.setattr("Backend.telegram.clients.client_failures", {})
    monkeypatch.setattr("Backend.telegram.clients.work_loads", {})
    monkeypatch.setattr("Backend.telegram.clients._workload_marks", {})
    monkeypatch.setattr("Backend.telegram.clients._detached_workload_marks", {})
    monkeypatch.setattr("Backend.telegram.clients._detached_workload_since", {})
    monkeypatch.setattr(
        "Backend.database.db.MusicDB.get_cached_setting",
        lambda key, default=None: default,
    )

    # Start past the first chunk so no FLAC repairer buffers the chunk;
    # request more than one chunk so the producer starts a second fetch that
    # we can cancel on early close.
    gen = streamer.stream_range(-100222, 7, 524288, 1572864)
    try:
        chunk = await asyncio.wait_for(gen.__anext__(), timeout=1)
        assert chunk == first_chunk
        deadline = asyncio.get_running_loop().time() + 1
        while send_calls < 2 and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.01)
        assert send_calls >= 2

        await asyncio.wait_for(gen.aclose(), timeout=1)
        assert cancellation_finished.is_set()
    finally:
        never_released.set()
        try:
            await asyncio.wait_for(gen.aclose(), timeout=1)
        except (RuntimeError, asyncio.TimeoutError):
            pass


@pytest.mark.asyncio
async def test_forced_close_uses_remaining_shared_deadline(monkeypatch):
    """A failed stop cannot grant forced close() a second full cleanup budget."""
    timeouts = []
    original_wait = streamer_module._wait_task_until

    async def recording_wait(task, timeout, cancel_state=None):
        timeouts.append(timeout)
        return await original_wait(task, timeout, cancel_state)

    monkeypatch.setattr(streamer_module, "_wait_task_until", recording_wait)
    monkeypatch.setattr(streamer_module, "CLEANUP_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr(streamer_module, "CLEANUP_FINAL_WAIT_SECONDS", 0.05)

    class SlowFailedStopSession:
        def __init__(self):
            self.connection = SimpleNamespace(close=AsyncMock())

        async def stop(self):
            await asyncio.sleep(0.15)
            raise RuntimeError("stop failed")

    session = SlowFailedStopSession()
    await streamer_module._stop_session_safely(session, 2)

    assert len(timeouts) == 2
    assert timeouts[0] == pytest.approx(0.2, abs=0.02)
    assert 0 < timeouts[1] < 0.1
    session.connection.close.assert_awaited_once()


class _CancelledStopSession:
    """stop() is interrupted before it reaches connection.close()."""

    def __init__(self):
        self.connection = SimpleNamespace(close=AsyncMock())
        self.stopped = False

    async def stop(self):
        self.stopped = True
        raise asyncio.CancelledError()


@pytest.mark.asyncio
async def test_retire_closes_connection_when_stop_is_cancelled():
    from Backend.streaming.streamer import AudioStreamer

    session = _CancelledStopSession()
    client = SimpleNamespace(media_sessions={2: session})
    streamer = AudioStreamer(client)  # type: ignore[arg-type]

    with pytest.raises(asyncio.CancelledError):
        await streamer._retire_media_session(client, 2, session)  # type: ignore[arg-type]

    session.connection.close.assert_awaited_once()
    assert session.stopped
    assert 2 not in client.media_sessions
    assert streamer._session_retired(session)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_retire_defers_caller_cancellation_until_stop_finishes():
    from Backend.streaming.streamer import AudioStreamer

    started = asyncio.Event()
    release = asyncio.Event()
    connection = SimpleNamespace(close=AsyncMock())

    class SlowStopSession:
        def __init__(self):
            self.connection = connection

        async def stop(self):
            started.set()
            await release.wait()
            await self.connection.close()

    session = SlowStopSession()
    client = SimpleNamespace(media_sessions={2: session})
    streamer = AudioStreamer(client)  # type: ignore[arg-type]

    task = asyncio.create_task(
        streamer._retire_media_session(client, 2, session)  # type: ignore[arg-type]
    )
    await asyncio.wait_for(started.wait(), timeout=1)
    task.cancel()
    # Several loop turns: without asyncio.shield(), cancellation would reach
    # stop() immediately and skip connection.close() well before release.
    for _ in range(6):
        await asyncio.sleep(0)
    assert not task.done()  # cleanup is still in progress
    connection.close.assert_not_awaited()

    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=1)
    connection.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_hung_stop_is_bounded_and_never_blocks_session_lock(monkeypatch):
    from Backend.streaming.streamer import AudioStreamer

    monkeypatch.setattr(streamer_module, "CLEANUP_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(streamer_module, "CLEANUP_FINAL_WAIT_SECONDS", 0.05)
    never_released = asyncio.Event()
    stop_cancelled = asyncio.Event()
    connection = SimpleNamespace(close=AsyncMock())

    class HungStopSession:
        def __init__(self):
            self.connection = connection

        async def stop(self):
            try:
                await never_released.wait()  # stop() never completes on its own
            except asyncio.CancelledError:
                stop_cancelled.set()
                raise

    session = HungStopSession()
    client = SimpleNamespace(media_sessions={2: session})
    streamer = AudioStreamer(client)  # type: ignore[arg-type]

    retire_task = asyncio.create_task(
        streamer._retire_media_session(client, 2, session)  # type: ignore[arg-type]
    )
    started = asyncio.get_running_loop().time()
    try:
        # Explicit bounded waits: if the deadline guard regresses to
        # ``if False:`` this fails in ~0.5s instead of hanging CI.
        try:
            await asyncio.wait_for(asyncio.shield(retire_task), timeout=0.5)
        except asyncio.CancelledError:
            # A cancelled stop() is deliberately propagated by retirement;
            # a TimeoutError from wait_for would still fail the test.
            pass
        assert asyncio.get_running_loop().time() - started < 0.5
        assert stop_cancelled.is_set()  # the hung stop was really cancelled
        assert retire_task.done()  # cancellation was awaited before returning
        connection.close.assert_awaited_once()
        assert 2 not in client.media_sessions
        assert streamer._session_retired(session)  # type: ignore[arg-type]
        assert not streamer._session_lock.locked()
        acquired = await asyncio.wait_for(streamer._session_lock.acquire(), timeout=0.1)
        streamer._session_lock.release()
        assert acquired
    finally:
        never_released.set()
        if not retire_task.done():
            retire_task.cancel()
            await asyncio.sleep(0)  # let the first cancellation be delivered
            if not retire_task.done():
                retire_task.cancel()
        try:
            await asyncio.wait_for(retire_task, timeout=0.3)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass


@pytest.mark.asyncio
async def test_unkillable_stop_is_abandoned_with_warning_and_lock_released(monkeypatch, caplog):
    import logging

    from Backend.streaming.streamer import AudioStreamer

    monkeypatch.setattr(streamer_module, "CLEANUP_TIMEOUT_SECONDS", 0.02)
    monkeypatch.setattr(streamer_module, "CLEANUP_FINAL_WAIT_SECONDS", 0.02)
    never_released = asyncio.Event()
    stop_tasks = []

    class UnkillableStopSession:
        def __init__(self):
            self.connection = SimpleNamespace(close=AsyncMock())

        async def stop(self):
            stop_tasks.append(asyncio.current_task())
            while not never_released.is_set():
                try:
                    await never_released.wait()
                except asyncio.CancelledError:
                    # Ignores cancellation entirely: cleanup must hard-abandon.
                    continue

    session = UnkillableStopSession()
    client = SimpleNamespace(media_sessions={2: session})
    streamer = AudioStreamer(client)  # type: ignore[arg-type]

    retire_task = asyncio.create_task(
        streamer._retire_media_session(client, 2, session)  # type: ignore[arg-type]
    )
    try:
        with caplog.at_level(logging.WARNING):
            try:
                await asyncio.wait_for(asyncio.shield(retire_task), timeout=0.5)
            except asyncio.CancelledError:
                # The hung stop task was cancelled; retirement reports that.
                pass
        assert retire_task.done()
        assert "Abandoning hung" in caplog.text
        session.connection.close.assert_awaited_once()
        assert not streamer._session_lock.locked()
        acquired = await asyncio.wait_for(streamer._session_lock.acquire(), timeout=0.1)
        streamer._session_lock.release()
        assert acquired
    finally:
        never_released.set()
        if not retire_task.done():
            retire_task.cancel()
            await asyncio.sleep(0)
            if not retire_task.done():
                retire_task.cancel()
        try:
            await asyncio.wait_for(retire_task, timeout=0.3)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass
        for task in stop_tasks:
            if not task.done():
                task.cancel()


@pytest.mark.asyncio
async def test_media_session_start_cancellation_stops_and_unregisters(monkeypatch):
    client = SimpleNamespace(media_sessions={}, storage=_Storage())
    created = []

    class CancellingStartSession:
        def __init__(self, *args, **kwargs):
            self.connection = SimpleNamespace(close=AsyncMock())
            self.stopped = False

        async def start(self):
            # A half-started session may already be published by Kurigram.
            client.media_sessions[1] = self
            raise asyncio.CancelledError()

        async def stop(self):
            self.stopped = True
            await self.connection.close()

    def session_factory(*args, **kwargs):
        session = CancellingStartSession(*args, **kwargs)
        created.append(session)
        return session

    monkeypatch.setattr(streamer_module, "Session", session_factory)
    streamer = streamer_module.AudioStreamer(client)  # type: ignore[arg-type]

    with pytest.raises(asyncio.CancelledError):
        await streamer._get_media_session(1, client=client)  # type: ignore[arg-type]

    assert created and created[0].stopped
    created[0].connection.close.assert_awaited_once()
    assert client.media_sessions == {}


@pytest.mark.asyncio
async def test_auth_import_cancellation_stops_and_unregisters(monkeypatch):
    created = []

    class CancellingAuthSession:
        def __init__(self, *args, **kwargs):
            self.connection = SimpleNamespace(close=AsyncMock())
            self.stopped = False
            self.sends = 0

        async def start(self):
            client.media_sessions[2] = self

        async def send(self, *args, **kwargs):
            self.sends += 1
            raise asyncio.CancelledError()

        async def stop(self):
            self.stopped = True
            await self.connection.close()

    def session_factory(*args, **kwargs):
        session = CancellingAuthSession(*args, **kwargs)
        created.append(session)
        return session

    class FakeAuth:
        def __init__(self, *args, **kwargs):
            pass

        async def create(self):
            return b"auth-key"

    client = SimpleNamespace(
        media_sessions={},
        storage=_Storage(),
        invoke=AsyncMock(return_value=SimpleNamespace(id=1, bytes=b"exported")),
    )
    monkeypatch.setattr(streamer_module, "Session", session_factory)
    monkeypatch.setattr(streamer_module, "Auth", FakeAuth)
    streamer = streamer_module.AudioStreamer(client)  # type: ignore[arg-type]

    with pytest.raises(asyncio.CancelledError):
        await streamer._get_media_session(2, client=client)  # type: ignore[arg-type]

    assert created and created[0].sends == 1  # cancellation is not retried
    assert created[0].stopped
    created[0].connection.close.assert_awaited_once()
    assert client.media_sessions == {}


@pytest.mark.asyncio
async def test_get_initial_chunk_refreshes_retired_session_before_send(monkeypatch):
    from Backend.streaming.streamer import AudioStreamer

    payload = b"fresh-chunk"
    stale = MagicMock()
    stale.send = AsyncMock(return_value=SimpleNamespace(bytes=b"stale-chunk"))
    setattr(stale, "_tm_stopping", True)
    fresh = MagicMock()
    fresh.send = AsyncMock(return_value=SimpleNamespace(bytes=payload))

    client = MagicMock()
    client.media_sessions = {2: stale}
    streamer = AudioStreamer(client)
    acquisitions = []

    async def get_session(dc_id, client=None):
        acquisitions.append(dc_id)
        return stale if len(acquisitions) == 1 else fresh

    monkeypatch.setattr(
        streamer, "get_file_properties", AsyncMock(return_value=MagicMock(dc_id=2))
    )
    monkeypatch.setattr(streamer, "_get_media_session", AsyncMock(side_effect=get_session))

    assert await streamer.get_initial_chunk(-100111, 1) == payload
    assert acquisitions == [2, 2]
    stale.send.assert_not_awaited()
    fresh.send.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_initial_chunk_retries_once_with_fresh_session(monkeypatch):
    from Backend.streaming.streamer import AudioStreamer

    payload = b"recovered-chunk"
    stale = MagicMock()
    stale.send = AsyncMock(side_effect=AuthKeyUnregistered())
    stale.stop = AsyncMock()
    fresh = MagicMock()
    fresh.send = AsyncMock(return_value=SimpleNamespace(bytes=payload))

    client = MagicMock()
    client.media_sessions = {2: stale}
    streamer = AudioStreamer(client)
    acquisitions = []

    async def get_session(dc_id, client=None):
        acquisitions.append(dc_id)
        return stale if len(acquisitions) == 1 else fresh

    monkeypatch.setattr(
        streamer, "get_file_properties", AsyncMock(return_value=MagicMock(dc_id=2))
    )
    monkeypatch.setattr(streamer, "_get_media_session", AsyncMock(side_effect=get_session))

    assert await streamer.get_initial_chunk(-100111, 1) == payload
    assert acquisitions == [2, 2]
    stale.send.assert_awaited_once()
    stale.stop.assert_awaited_once()
    fresh.send.assert_awaited_once()


@pytest.mark.asyncio
async def test_caller_cancel_during_half_start_cleanup_beats_start_error(monkeypatch):
    client = SimpleNamespace(media_sessions={}, storage=_Storage())
    stop_started = asyncio.Event()
    release_stop = asyncio.Event()
    created = []

    class SlowStopBrokenSession:
        def __init__(self, *args, **kwargs):
            self.connection = SimpleNamespace(close=AsyncMock())

        async def start(self):
            client.media_sessions[1] = self
            raise RuntimeError("socket failed")

        async def stop(self):
            stop_started.set()
            await release_stop.wait()
            await self.connection.close()

    def session_factory(*args, **kwargs):
        session = SlowStopBrokenSession(*args, **kwargs)
        created.append(session)
        return session

    monkeypatch.setattr(streamer_module, "Session", session_factory)
    streamer = streamer_module.AudioStreamer(client)  # type: ignore[arg-type]

    task = asyncio.create_task(streamer._get_media_session(1, client=client))
    await asyncio.wait_for(stop_started.wait(), timeout=1)
    task.cancel()
    for _ in range(5):  # let cancellation reach the shielded cleanup
        await asyncio.sleep(0)
    assert not task.done()

    release_stop.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=1)
    created[0].connection.close.assert_awaited_once()
    assert client.media_sessions == {}


@pytest.mark.asyncio
async def test_media_session_uses_kurigram_constructor_shape(monkeypatch):
    client = SimpleNamespace(
        media_sessions={},
        storage=_Storage(),
        get_dc_option=AsyncMock(
            return_value=SimpleNamespace(ip_address="10.0.0.1", port=443)
        ),
    )
    seen = {}

    class SessionDouble:
        def __init__(self, **kwargs):
            seen.update(kwargs)

        async def start(self):
            return None

        async def stop(self):
            return None

    monkeypatch.setattr(streamer_module, "_SESSION_NEEDS_DC_OPTION", True)
    monkeypatch.setattr(streamer_module, "Session", SessionDouble)
    streamer = streamer_module.AudioStreamer(client)  # type: ignore[arg-type]

    await streamer._get_media_session(1, client=client)

    client.get_dc_option.assert_awaited_once_with(1, is_media=True, ipv6=False)
    assert seen["server_address"] == "10.0.0.1"
    assert seen["port"] == 443
    assert seen["auth_key"] == b"auth-key"
    assert seen["is_media"] is True


@pytest.mark.asyncio
async def test_media_session_uses_keyword_constructor_shape(monkeypatch):
    client = SimpleNamespace(
        media_sessions={},
        storage=_Storage(),
        get_dc_option=AsyncMock(),
    )
    seen = {}

    class SessionDouble:
        def __init__(self, **kwargs):
            seen.update(kwargs)

        async def start(self):
            return None

        async def stop(self):
            return None

    monkeypatch.setattr(streamer_module, "_SESSION_NEEDS_DC_OPTION", False)
    monkeypatch.setattr(streamer_module, "Session", SessionDouble)
    streamer = streamer_module.AudioStreamer(client)  # type: ignore[arg-type]

    await streamer._get_media_session(1, client=client)

    client.get_dc_option.assert_not_awaited()
    assert seen["auth_key"] == b"auth-key"
    assert seen["is_media"] is True
    assert "server_address" not in seen
    assert "port" not in seen

import asyncio
from collections import deque
import inspect
import math
import random
import re
from typing import Any, AsyncGenerator, Deque, Dict, Optional, Tuple, cast
import uuid
import pyrogram.errors as pyrogram_errors
from pyrogram import Client, raw
from pyrogram.errors import (
    AuthBytesInvalid,
    AuthKeyDuplicated,
    AuthKeyInvalid,
    AuthKeyPermEmpty,
    AuthKeyUnregistered,
    FileReferenceEmpty,
    FileReferenceExpired,
    FileReferenceInvalid,
    FloodWait,
    SessionExpired,
    SessionRevoked,
)
from pyrogram.file_id import FileId
from pyrogram.session import Auth, Session
from Backend.logger import LOGGER
from Backend.streaming.utils import FlacMetadataRepairer, LRUCache


# One total budget for the shielded Session.stop() plus a forced
# connection.close(). A hung stop must never hold _session_lock forever and
# block every new media session, nor get a second full timeout for close().
CLEANUP_TIMEOUT_SECONDS = 10.0
# Bounded grace after that shared deadline (and after cancelling a hung task)
# so cancellation can actually unwind. No fresh full cleanup budget is granted.
CLEANUP_FINAL_WAIT_SECONDS = 0.25
# A cancelled producer is awaited before a stream response is considered done;
# otherwise it could keep mutating client bookkeeping after the response ended.
PRODUCER_CANCEL_TIMEOUT_SECONDS = 0.5


# Kurigram's Session/Auth constructors take a resolved DC endpoint.
# Detect the installed constructor shape once at import.
_SESSION_PARAMS = inspect.signature(Session.__init__).parameters
_SESSION_NEEDS_DC_OPTION = "server_address" in _SESSION_PARAMS and "port" in _SESSION_PARAMS


async def _get_session_endpoint(client: Any, dc_id: int) -> Tuple[str, int]:
    """Resolve the DC endpoint required by Kurigram's Session constructor."""
    getter = getattr(client, "get_dc_option", None)
    if getter is None:
        # Test doubles do not model DC discovery; Session is patched in those
        # tests, so a placeholder endpoint is sufficient.
        return "localhost", 443
    dc_option = await getter(dc_id, is_media=True, ipv6=getattr(client, "ipv6", False))
    return dc_option.ip_address, dc_option.port


# Kurigram does not export AuthKeyUnsynchronized (pyrogram 2.2.x does).
# Include it only when the installed library provides it; otherwise the RPC
# name check in _is_auth_key_error() still recognises AUTH_KEY_UNSYNCHRONIZED.
_AUTH_KEY_ERRORS: Tuple[type, ...] = (
    AuthKeyUnregistered,
    AuthKeyInvalid,
    AuthKeyDuplicated,
    AuthKeyPermEmpty,
    SessionExpired,
    SessionRevoked,
)
_AuthKeyUnsynchronized = getattr(pyrogram_errors, "AuthKeyUnsynchronized", None)
if isinstance(_AuthKeyUnsynchronized, type) and issubclass(_AuthKeyUnsynchronized, BaseException):
    _AUTH_KEY_ERRORS += (_AuthKeyUnsynchronized,)

_FILE_REFERENCE_ERRORS: Tuple[type, ...] = (
    FileReferenceExpired, FileReferenceEmpty, FileReferenceInvalid
)
# Kurigram exports the 406 error as ``FilerefUpgradeNeeded``;
# Older pyrogram builds do not. Check the real wheel name and alternate
# spelling; the RPC-name set below remains the fallback.
_FileReferenceUpgradeNeeded = getattr(pyrogram_errors, "FilerefUpgradeNeeded", None)
if not isinstance(_FileReferenceUpgradeNeeded, type) or not issubclass(_FileReferenceUpgradeNeeded, BaseException):
    _FileReferenceUpgradeNeeded = getattr(pyrogram_errors, "FileReferenceUpgradeNeeded", None)
if isinstance(_FileReferenceUpgradeNeeded, type) and issubclass(_FileReferenceUpgradeNeeded, BaseException):
    _FILE_REFERENCE_ERRORS += (_FileReferenceUpgradeNeeded,)

_AUTH_ERROR_NAMES = {
    "AUTH_KEY_UNREGISTERED", "AUTH_KEY_INVALID", "AUTH_KEY_DUPLICATED",
    "AUTH_KEY_PERM_EMPTY", "AUTH_KEY_UNSYNCHRONIZED", "SESSION_EXPIRED", "SESSION_REVOKED",
}
_FILE_REFERENCE_NAMES = {
    "FILE_REFERENCE_EXPIRED", "FILE_REFERENCE_EMPTY", "FILE_REFERENCE_INVALID",
    "FILEREF_UPGRADE_NEEDED", "FILE_REFERENCE_UPGRADE_NEEDED",
}


# Kurigram reports some 401s as a generic Unauthorized whose ``value``
# carries the RPC name instead of setting ID/NAME. Seen forms include
# "[401 AUTH_KEY_UNSYNCHRONIZED]", "401 AUTH_KEY_UNSYNCHRONIZED" and
# "AUTH_KEY_UNSYNCHRONIZED (401)". Only these narrow shapes are parsed: an
# arbitrary error message must never be mistaken for an RPC identifier.
_RPC_BRACKETED_NAME = re.compile(r"\[\s*(?:\d+\s+)?([A-Za-z][A-Za-z0-9_]*)\s*\]")
_RPC_CODE_FIRST = re.compile(r"\d+\s+([A-Z][A-Z0-9_]*)\Z")
_RPC_NAME_FIRST = re.compile(r"([A-Z][A-Z0-9_]*)\s*\(\s*\d+\s*\)\Z")
_BARE_RPC_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]*")


def _rpc_error_names(exc: BaseException) -> set[str]:
    """Collect RPC identifiers from pyrogram and Kurigram error objects.

    Kurigram stores the RPC name in ``ID``; pyrogram uses ``ID`` and ``NAME``.
    Generic Kurigram 401s only carry it inside ``value`` (instance or class).
    Check all of them without treating arbitrary message text as a name.
    """
    names: set[str] = set()
    for attr in ("ID", "NAME", "value"):
        for source in (exc, type(exc)):
            raw = getattr(source, attr, None)
            if not isinstance(raw, str):
                continue
            text = raw.strip()
            if not text:
                continue
            names.update(match.group(1).upper() for match in _RPC_BRACKETED_NAME.finditer(text))
            if attr == "value":
                formatted = _RPC_CODE_FIRST.fullmatch(text) or _RPC_NAME_FIRST.fullmatch(text)
                if formatted:
                    names.add(formatted.group(1).upper())
                    continue
                if not _BARE_RPC_NAME.fullmatch(text):
                    continue
            names.add(text.upper())
    return names


def _is_auth_key_error(exc: BaseException) -> bool:
    """Only dead-key RPCs invalidate a session; a 401 alone says nothing.

    SESSION_PASSWORD_NEEDED (2FA) and USER_DEACTIVATED are 401s too, but the
    auth key is still valid. Loose ``AUTH_KEY``/``SESSION`` substring checks
    used to evict healthy sessions in those cases.
    """
    if isinstance(exc, _AUTH_KEY_ERRORS):
        return True
    return bool(_rpc_error_names(exc) & _AUTH_ERROR_NAMES)


def _is_file_reference_error(exc: BaseException) -> bool:
    if isinstance(exc, _FILE_REFERENCE_ERRORS):
        return True
    return bool(_rpc_error_names(exc) & _FILE_REFERENCE_NAMES)


def _int_setting(MusicDB, key: str, default: int, low: int, high: int) -> int:
    """Read a cached setting defensively; malformed values fall back and stay clamped."""
    try:
        value = int(MusicDB.get_cached_setting(key, default))
    except (TypeError, ValueError, OverflowError):
        value = default
    return max(low, min(high, value))


async def _next_produced_chunk(q: asyncio.Queue, producer_done: asyncio.Event) -> Optional[bytes]:
    """Never block forever: wake up when the producer finishes, even if the sentinel was lost."""
    while True:
        try:
            return q.get_nowait()
        except asyncio.QueueEmpty:
            pass
        if producer_done.is_set():
            return None

        getter = asyncio.ensure_future(q.get())
        done_waiter = asyncio.ensure_future(producer_done.wait())
        try:
            done, _ = await asyncio.wait({getter, done_waiter}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (getter, done_waiter):
                if not task.done():
                    task.cancel()
        if getter in done:
            return getter.result()
        # Producer is done; drain anything that raced with its completion.
        try:
            return q.get_nowait()
        except asyncio.QueueEmpty:
            return None


class _CallerCancelled(asyncio.CancelledError):
    """The surrounding task was cancelled while a shielded cleanup was running."""


class _CleanupCancellation:
    """One deferred caller cancellation shared by stop() and close() waits."""

    __slots__ = ("seen",)

    def __init__(self) -> None:
        self.seen = False


async def _wait_task_until(
    task: asyncio.Future[Any], timeout: float, cancel_state: _CleanupCancellation
) -> Tuple[bool, bool]:
    """Wait up to ``timeout`` seconds for a cleanup task to settle.

    Returns ``(caller_cancelled, timed_out)``. The task is shielded so the
    first external cancellation across the whole cleanup is deferred instead
    of being delivered into a coroutine that must close sockets. A later
    cancellation is propagated so a stuck cleanup cannot trap the surrounding
    task forever.
    """
    loop = asyncio.get_running_loop()
    wait_deadline = loop.time() + max(0.0, timeout)
    while not task.done():
        remaining = wait_deadline - loop.time()
        if remaining <= 0:
            return cancel_state.seen, True
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=remaining)
        except asyncio.TimeoutError:
            # The shield protected the inner task; re-check the deadline below.
            continue
        except asyncio.CancelledError:
            if task.cancelled():
                # The cleanup task itself was cancelled; retrieve that below.
                break
            if cancel_state.seen:
                raise
            cancel_state.seen = True
        except BaseException:
            # Retrieve the task's error below instead of masking it here.
            break
    return cancel_state.seen, False


async def _await_cleanup_task(
    task: asyncio.Future[Any],
    deadline: float,
    label: str,
    cancel_state: Optional[_CleanupCancellation] = None,
) -> Tuple[bool, Optional[BaseException], bool]:
    """Wait for a cleanup task using the caller's single shared deadline.

    A hung task is cancelled, then awaited for a bounded grace period so the
    caller never releases its lock while cleanup is still running. If even
    that grace expires the task is hard-abandoned with a warning. Returns
    ``(caller_cancelled, task_error, abandoned)``.
    """
    loop = asyncio.get_running_loop()
    if cancel_state is None:
        cancel_state = _CleanupCancellation()
    abandoned = False
    caller_cancelled = cancel_state.seen
    main_budget = deadline - loop.time()
    try:
        _, timed_out = await _wait_task_until(task, main_budget, cancel_state)
    except asyncio.CancelledError:
        caller_cancelled, timed_out = True, True
    caller_cancelled = caller_cancelled or cancel_state.seen

    # Only cancel a task that actually consumed the main budget. A forced
    # close() started after the shared deadline expired still gets its
    # bounded grace to run instead of being cancelled before its first step.
    if timed_out and main_budget > 0 and not task.done():
        task.cancel()
    if not task.done():
        try:
            _, still_running = await _wait_task_until(
                task, CLEANUP_FINAL_WAIT_SECONDS, cancel_state
            )
        except asyncio.CancelledError:
            caller_cancelled, still_running = True, True
        caller_cancelled = caller_cancelled or cancel_state.seen
        if still_running and not task.done():
            abandoned = True
            LOGGER.warning("Abandoning hung %s: cleanup did not finish within the bounded wait", label)
            task.cancel()

    if not task.done():
        return caller_cancelled, TimeoutError(f"{label} timed out"), True
    if task.cancelled():
        return caller_cancelled, asyncio.CancelledError(), abandoned
    try:
        error = task.exception()
    except asyncio.CancelledError:
        return caller_cancelled, asyncio.CancelledError(), abandoned
    return caller_cancelled, error, abandoned


async def _close_session_connection(
    session: Session, deadline: float, cancel_state: Optional[_CleanupCancellation] = None
) -> None:
    """Close a media session's TCP connection with the shared cleanup deadline."""
    connection = getattr(session, "connection", None)
    close = getattr(connection, "close", None)
    if not callable(close):
        return
    try:
        close_result = close()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        LOGGER.debug("Failed to close media session connection: %s", exc)
        return
    if not inspect.isawaitable(close_result):
        return
    close_task = asyncio.ensure_future(close_result)
    caller_cancelled, error, _ = await _await_cleanup_task(
        close_task, deadline, "connection.close()", cancel_state
    )
    if error is not None:
        LOGGER.debug("Failed to close media session connection: %s", error)
    if caller_cancelled:
        raise _CallerCancelled


async def _stop_session_safely(
    session: Session, dc_id: int, deadline: Optional[float] = None
) -> None:
    """Stop a session, closing its socket even when cancellation interrupts stop().

    ``deadline`` is one absolute loop time shared by stop() and the forced
    close(), so a hung stop cannot consume two full timeouts while the caller
    holds its session lock.
    """
    if deadline is None:
        deadline = asyncio.get_running_loop().time() + CLEANUP_TIMEOUT_SECONDS
    cancel_state = _CleanupCancellation()
    stop_succeeded = False
    try:
        try:
            stop_task = asyncio.ensure_future(session.stop())
        except asyncio.CancelledError:
            raise
        except Exception as stop_err:
            LOGGER.debug("Failed to stop media session on DC %s: %s", dc_id, stop_err)
            return

        caller_cancelled, error, abandoned = await _await_cleanup_task(
            stop_task, deadline, f"Session.stop() on DC {dc_id}", cancel_state
        )
        stop_succeeded = error is None and not abandoned
        if error is not None:
            LOGGER.debug("Failed to stop media session on DC %s: %s", dc_id, error)
        if caller_cancelled:
            raise _CallerCancelled
        if isinstance(error, asyncio.CancelledError):
            raise asyncio.CancelledError
        if error is not None and not isinstance(error, Exception):
            raise error
    finally:
        # stop() can hang or be cancelled before it reaches connection.close().
        # Force the socket shut with the SAME deadline. All cleanup is awaited
        # here (or hard-abandoned with a warning) before the caller releases
        # _session_lock; close failures never mask the original stop result.
        if not stop_succeeded:
            try:
                await _close_session_connection(session, deadline, cancel_state)
            except _CallerCancelled:
                raise
            except asyncio.CancelledError:
                LOGGER.debug("Connection close was cancelled on DC %s", dc_id)
            except Exception as exc:
                LOGGER.debug("Failed to close media session connection on DC %s: %s", dc_id, exc)


class AudioStreamer:
    CHUNK_SIZE = 512 * 1024  # 512 KB chunks are optimal for audio streaming latency

    def __init__(self, client: Client):
        self.client = client
        self._file_cache: LRUCache[Tuple[str, int, int], FileId] = LRUCache(maxsize=5000, ttl=3600.0)
        self._session_lock = asyncio.Lock()
        # Slow creation work is serialised per DC, never on the global lock.
        self._session_creation_locks: Dict[int, asyncio.Lock] = {}

    @staticmethod
    def _session_retired(session: Optional[Session]) -> bool:
        """Whether this streamer already stopped (or is stopping) a session."""
        return session is not None and getattr(session, "_tm_stopping", False) is True

    @staticmethod
    def _session_refresh_needed(session: Optional[Session]) -> bool:
        """A retired reference must be swapped for a fresh session before send()."""
        return session is None or AudioStreamer._session_retired(session)

    async def _retire_media_session(self, client: Client, dc_id: int, session: Session) -> bool:
        """Unregister and stop ``session`` only while it is still registered.

        The identity check, removal, retirement marker and stop all happen
        under ``_session_lock``. A second stream that already replaced the
        session (or already retired it) is left untouched, so no duplicate
        stop can cascade into a freshly created session. ``Session.start()``
        opens sockets and background tasks, so the registered session is
        always stopped exactly once when it is retired.
        """
        async with self._session_lock:
            if client.media_sessions.get(dc_id) is not session:
                return False
            client.media_sessions.pop(dc_id, None)
            if self._session_retired(session):
                return False
            setattr(session, "_tm_stopping", True)
        # Release the global lock before awaiting socket/task teardown so a
        # hung Session.stop() on one DC cannot stall concurrent streams.
        await _stop_session_safely(session, dc_id)
        return True

    async def _cleanup_half_started_session(
        self,
        client: Client,
        dc_id: int,
        session: Session,
        failure: BaseException,
    ) -> None:
        """Unregister and stop a session whose start or auth import failed.

        Cancellation is a BaseException, so a plain ``except Exception`` would
        leave sockets and recv/ping tasks behind. Cleanup runs for every failure
        path without masking the original start/auth error. The identity check,
        removal and retirement marker need no lock because they do not await;
        a concurrent retire therefore still stops this session at most once.
        """
        if client.media_sessions.get(dc_id) is session:
            client.media_sessions.pop(dc_id, None)
        if self._session_retired(session):
            return
        # Mark before stopping so a later eviction cannot stop this half-started
        # session a second time. Teardown runs outside the global session lock,
        # so a slow close cannot block session creation on another DC.
        setattr(session, "_tm_stopping", True)
        try:
            await _stop_session_safely(session, dc_id)
        except asyncio.CancelledError as cleanup_cancel:
            # Cancellation of the caller outranks the start/auth error: the
            # caller must see CancelledError, not a misleading RuntimeError.
            if isinstance(failure, asyncio.CancelledError) or isinstance(cleanup_cancel, _CallerCancelled):
                raise
            # The stop task itself was cancelled; the original error still wins.
            LOGGER.debug("Cleanup of half-started media session on DC %s was cancelled", dc_id)
        except Exception as cleanup_err:
            LOGGER.debug(
                "Failed to stop half-started media session on DC %s: %s", dc_id, cleanup_err
            )

    async def get_file_properties(
        self,
        chat_id: int,
        message_id: int,
        client: Optional[Client] = None,
    ) -> FileId:
        active_client = client or self.client
        client_tag = getattr(active_client, "name", "default")
        token_tag = getattr(active_client, "bot_token", "") or ""
        key = (client_tag, token_tag, int(chat_id), int(message_id))
        if key in self._file_cache:
            return self._file_cache[key]

        messages = await active_client.get_messages(chat_id, message_id)
        # Installed Kurigram stubs allow get_messages() to return a list even
        # for a single message id; narrow it before touching Message.empty.
        if isinstance(messages, list):
            message = messages[0] if messages else None
        else:
            message = messages
        if not message or message.empty:
            raise FileNotFoundError(f"Message {message_id} in {chat_id} not found")

        media = getattr(message, "audio", None) or getattr(message, "document", None)
        if not media:
            raise FileNotFoundError("Message does not contain an audio file")

        file_id = FileId.decode(media.file_id)
        setattr(file_id, "file_name", getattr(media, "file_name", "audio.mp3"))
        setattr(file_id, "file_size", getattr(media, "file_size", 0))
        setattr(file_id, "mime_type", getattr(media, "mime_type", "audio/mpeg"))
        self._file_cache[key] = file_id
        return file_id

    async def _get_media_session(self, dc_id: int, client: Optional[Client] = None) -> Session:
        active_client = client or self.client
        media_session = active_client.media_sessions.get(dc_id)
        if media_session:
            return media_session

        # Storage/Auth/session.start()/auth imports are slow and can sleep on
        # retries. Holding the global lock across them let one stuck DC block
        # every other DC, so serialise creators per DC instead. Only the final
        # publication below takes the global lock, and only for one identity
        # check plus a dict write.
        creation_lock = self._session_creation_locks.setdefault(dc_id, asyncio.Lock())
        async with creation_lock:
            media_session = active_client.media_sessions.get(dc_id)
            if media_session:
                return media_session

            test_mode = await active_client.storage.test_mode()
            current_dc = await active_client.storage.dc_id()

            server_address: Optional[str] = None
            port: Optional[int] = None
            if _SESSION_NEEDS_DC_OPTION:
                server_address, port = await _get_session_endpoint(active_client, dc_id)

            # Kurigram exposes Auth/Session constructor keywords. Keyword arguments keep
            # one call path across its supported versions.
            if dc_id != current_dc:
                auth_kwargs: Dict[str, Any] = {
                    "client": active_client,
                    "dc_id": dc_id,
                    "test_mode": bool(test_mode),
                }
                if server_address is not None and port is not None:
                    auth_kwargs["server_address"] = server_address
                    auth_kwargs["port"] = port
                auth_key = await Auth(**auth_kwargs).create()
            else:
                auth_key = await active_client.storage.auth_key()

            session_kwargs: Dict[str, Any] = {
                "client": active_client,
                "dc_id": dc_id,
                "auth_key": auth_key,
                "test_mode": bool(test_mode),
                "is_media": True,
            }
            if server_address is not None and port is not None:
                session_kwargs["server_address"] = server_address
                session_kwargs["port"] = port
            session = Session(**session_kwargs)
            session.no_updates = True  # type: ignore[attr-defined]
            session.timeout = 30  # type: ignore[attr-defined]
            session.sleep_threshold = 60  # type: ignore[attr-defined]
            try:
                await session.start()
            except BaseException as start_err:
                # start() opens sockets and background recv/ping tasks; a
                # failed or cancelled start can leave both behind. Never
                # publish or reuse a half-started session in media_sessions.
                await self._cleanup_half_started_session(
                    active_client, dc_id, session, start_err
                )
                raise

            if dc_id != current_dc:
                auth_ok = False
                try:
                    for attempt in range(6):
                        try:
                            exported = await active_client.invoke(raw.functions.auth.ExportAuthorization(dc_id=dc_id))
                            await session.send(raw.functions.auth.ImportAuthorization(id=exported.id, bytes=exported.bytes))
                            auth_ok = True
                            break
                        except AuthBytesInvalid:
                            await asyncio.sleep(0.5)
                        except OSError:
                            await asyncio.sleep(1.0)
                        except Exception as e:
                            LOGGER.warning("Error importing auth on DC %s (attempt %s/6): %s", dc_id, attempt + 1, e)
                            await asyncio.sleep(1.0)
                    if not auth_ok:
                        LOGGER.error("Failed to authorize media session for DC %s after 6 attempts!", dc_id)
                        raise ConnectionError(f"Could not authorize media session for DC {dc_id}")
                except BaseException as auth_err:
                    await self._cleanup_half_started_session(
                        active_client, dc_id, session, auth_err
                    )
                    raise

            published = False
            existing: Optional[Session] = None
            try:
                async with self._session_lock:
                    existing = active_client.media_sessions.get(dc_id)
                    if existing is None:
                        active_client.media_sessions[dc_id] = session
                        published = True
            except asyncio.CancelledError as cancel_err:
                # A caller cancelled while we waited for the global lock still
                # owns this half-started session; retire it before propagating.
                await self._cleanup_half_started_session(
                    active_client, dc_id, session, cancel_err
                )
                raise
            if published:
                return session

        # Another creator published first (or a concurrent eviction changed the
        # registry). Retire the unused session outside both locks, then hand
        # back the session that is actually registered now.
        await self._cleanup_half_started_session(
            active_client,
            dc_id,
            session,
            ConnectionError(f"Media session for DC {dc_id} was replaced during startup"),
        )
        if existing is not None and not self._session_retired(existing):
            return existing
        return await self._get_media_session(dc_id, client=active_client)

    @staticmethod
    def _get_location(file_id: FileId) -> raw.types.InputDocumentFileLocation:
        return raw.types.InputDocumentFileLocation(
            id=cast(int, file_id.media_id),
            access_hash=cast(int, file_id.access_hash),
            file_reference=file_id.file_reference,
            thumb_size=file_id.thumbnail_size,
        )

    async def get_initial_chunk(
        self,
        chat_id: int,
        message_id: int,
        size: int = 262144,
    ) -> Optional[bytes]:
        """Fetch the first chunk (~256 KB) of an audio message for tag inspection."""
        try:
            file_id = await self.get_file_properties(chat_id, message_id, client=self.client)
            dc_id = file_id.dc_id
            session = await self._get_media_session(dc_id, client=self.client)
            location = self._get_location(file_id)
            # One bounded retry: a session can be retired between the check
            # under _session_lock and send(), or its file reference/auth key
            # can expire in that window. fetch_chunk() uses the same recovery
            # steps; without the retry metadata inspection silently returns
            # None (and callers lose tags) on a single stale-session failure.
            for attempt in range(2):
                async with self._session_lock:
                    refresh_session = self._session_refresh_needed(session)
                if refresh_session:
                    session = await self._get_media_session(dc_id, client=self.client)
                try:
                    # Pass the timeout to Kurigram itself: cancelling an outer
                    # wait_for would abandon a pending result in session.results.
                    res = await session.send(
                        raw.functions.upload.GetFile(location=location, offset=0, limit=size),
                        timeout=12.0,
                    )
                    return getattr(res, "bytes", None)
                except Exception as e:
                    retryable = (
                        _is_auth_key_error(e)
                        or _is_file_reference_error(e)
                        or self._session_refresh_needed(session)
                    )
                    if attempt or not retryable:
                        raise
                    if _is_auth_key_error(e):
                        await self._retire_media_session(self.client, dc_id, session)
                    elif _is_file_reference_error(e):
                        stale_keys = [
                            k for k in list(self._file_cache.keys())
                            if len(k) >= 3 and k[-2] == int(chat_id) and k[-1] == int(message_id)
                        ]
                        for k in stale_keys:
                            self._file_cache.pop(k, None)
                        file_id = await self.get_file_properties(
                            chat_id, message_id, client=self.client
                        )
                        location = self._get_location(file_id)
                        dc_id = file_id.dc_id
                    # Drop the stale reference; the next iteration re-acquires
                    # a live session under the lock instead of sending on it.
                    session = None  # type: ignore[assignment]
            return None
        except Exception as e:
            LOGGER.debug("Could not read initial chunk for chat=%s msg=%s: %s", chat_id, message_id, e)
            return None

    async def stream_range(
        self,
        chat_id: int,
        message_id: int,
        start_byte: int,
        end_byte: int,
        stream_id: Optional[str] = None,
    ) -> AsyncGenerator[bytes, None]:
        """
        Streams a byte range [start_byte, end_byte] (inclusive) directly from Telegram's DC.
        """
        from Backend.database.db import MusicDB
        from Backend.telegram.clients import (
            client_failures,
            mark_client_busy,
            mark_client_idle,
            select_best_client,
        )
        from Backend.streaming.analytics import StreamMonitor

        # One stable owner for every mark this request takes, including client
        # switches. A forced token swap detaches this owner's marks instead of
        # letting their release erase the replacement client's workload.
        owner = f"stream:{stream_id or 'anonymous'}:{uuid.uuid4().hex}"
        c_idx = 0
        c_client = self.client
        busy_marked = False
        producer_task = None
        stop_event = asyncio.Event()
        producer_done = asyncio.Event()
        bytes_sent = 0
        total_req_bytes = max(1, end_byte - start_byte + 1)
        dc_id = 0

        try:
            primary_fid = await self.get_file_properties(chat_id, message_id, client=self.client)
            # For private chats (chat_id > 0), only the primary bot can access the user's private messages
            if int(chat_id) > 0:
                c_idx, c_client = 0, self.client
            else:
                c_idx, c_client = select_best_client(primary_fid.dc_id)
            mark_client_busy(c_idx, owner=owner)
            busy_marked = True
            dc_id = primary_fid.dc_id

            # Use client-specific FileId so Telegram file references match the caller client
            if c_client is not self.client:
                try:
                    file_id = await self.get_file_properties(chat_id, message_id, client=c_client)
                except Exception as bot_err:
                    LOGGER.warning("Worker bot #%s failed to probe message: %s. Using primary bot.", c_idx, bot_err)
                    mark_client_idle(c_idx, owner=owner)
                    client_failures[c_idx] = client_failures.get(c_idx, 0) + 1
                    c_idx, c_client = 0, self.client
                    mark_client_busy(c_idx, owner=owner)
                    file_id = primary_fid
            else:
                file_id = primary_fid

            dc_id = file_id.dc_id
            session = await self._get_media_session(file_id.dc_id, client=c_client)
            location = self._get_location(file_id)

            clamped_kb = _int_setting(MusicDB, "streaming_chunk_size_kb", 512, 64, 512)
            chunk_size = (clamped_kb * 1024 // 4096) * 4096
            if chunk_size == 0:
                chunk_size = 524288
            prefetch = _int_setting(MusicDB, "prefetch_chunks", 4, 1, 32)

            offset = (start_byte // chunk_size) * chunk_size
            first_cut = start_byte - offset
            last_chunk_offset = (end_byte // chunk_size) * chunk_size
            last_cut = (end_byte - last_chunk_offset) + 1
            part_count = int(math.ceil((end_byte - offset + 1) / chunk_size))

            q: asyncio.Queue = asyncio.Queue(maxsize=prefetch)

            async def fetch_chunk(off: int) -> Optional[bytes]:
                nonlocal session, location, c_client, c_idx, dc_id
                tries = 0
                while tries < 5 and not stop_event.is_set():
                    # Another stream may have retired the shared session while
                    # we were waiting to retry. Check under the same lock that
                    # performs the stop: never send on a stopped session.
                    async with self._session_lock:
                        refresh_session = self._session_refresh_needed(session)
                    if refresh_session:
                        try:
                            session = await self._get_media_session(dc_id, client=c_client)
                        except Exception as reauth_err:
                            LOGGER.error("Re-authentication failed: %s", reauth_err)
                            return None
                    try:
                        # Kurigram owns the timeout so cancellation cannot orphan a result entry.
                        res = await session.send(
                            raw.functions.upload.GetFile(location=location, offset=off, limit=chunk_size),
                            timeout=15.0,
                        )
                        chunk_bytes = getattr(res, "bytes", None)
                        if chunk_bytes is not None:
                            # A successful chunk recovers this client: reset instead of
                            # decrementing once per attempt (which drifted downwards).
                            client_failures[c_idx] = 0
                            return chunk_bytes
                        return None
                    except FloodWait as fw:
                        LOGGER.warning("FloodWait of %s seconds on worker #%s", fw.value, c_idx)
                        tries += 1
                        await asyncio.sleep(float(fw.value or 0) + random.uniform(0.5, 1.5))
                    except Exception as e:
                        client_failures[c_idx] = client_failures.get(c_idx, 0) + 1
                        if _is_auth_key_error(e):
                            LOGGER.warning("Auth key invalidated on DC %s. Evicting and re-authorizing media session...", dc_id)
                            # Retire only the session that actually failed, and
                            # only while it is still registered. Concurrent
                            # streams that replaced it keep their fresh session.
                            await self._retire_media_session(c_client, dc_id, session)
                            await asyncio.sleep(0.5)
                            # Drop the reference; the loop re-acquires before
                            # sending again instead of using a stopped session.
                            session = None  # type: ignore[assignment]
                        elif _is_file_reference_error(e):
                            LOGGER.warning("File reference expired for chat=%s msg=%s on worker #%s. Refreshing...", chat_id, message_id, c_idx)
                            try:
                                # Purge all cached file_ids for this chat_id and message_id across all client tags
                                stale_keys = [
                                    k for k in list(self._file_cache.keys())
                                    if len(k) >= 3 and k[-2] == int(chat_id) and k[-1] == int(message_id)
                                ]
                                for k in stale_keys:
                                    self._file_cache.pop(k, None)
                                refreshed_fid = await self.get_file_properties(chat_id, message_id, client=c_client)
                                location = self._get_location(refreshed_fid)
                                dc_id = refreshed_fid.dc_id
                            except Exception as ref_err:
                                LOGGER.error("Failed to refresh file location: %s", ref_err)

                            # Fallback to primary client if auxiliary client fails repeatedly
                            if tries >= 1 and c_client is not self.client:
                                LOGGER.warning("Worker #%s failed file reference. Switching to primary bot.", c_idx)
                                mark_client_idle(c_idx, owner=owner)
                                c_idx, c_client = 0, self.client
                                mark_client_busy(c_idx, owner=owner)
                                try:
                                    primary_refreshed_fid = await self.get_file_properties(
                                        chat_id, message_id, client=c_client
                                    )
                                    dc_id = primary_refreshed_fid.dc_id
                                    session = await self._get_media_session(dc_id, client=c_client)
                                    location = self._get_location(primary_refreshed_fid)
                                except Exception as fb_err:
                                    LOGGER.error("Primary bot file reference fallback failed: %s", fb_err)
                                    session = None  # type: ignore[assignment]

                        LOGGER.error("fetch_chunk error for chat=%s msg=%s offset=%s (try %s/5): %s", chat_id, message_id, off, tries + 1, e)
                        tries += 1
                        wait_m = re.search(r"wait of (\d+) second", str(e), re.IGNORECASE)
                        if wait_m:
                            await asyncio.sleep(float(wait_m.group(1)) + random.uniform(0.5, 1.5))
                        else:
                            await asyncio.sleep(min(0.5 * (2 ** (tries - 1)), 5.0))
                return None

            async def producer():
                try:
                    for idx in range(part_count):
                        if stop_event.is_set():
                            break
                        cur_offset = offset + (idx * chunk_size)
                        chunk_bytes = await fetch_chunk(cur_offset)
                        if chunk_bytes is None:
                            break
                        await q.put(chunk_bytes)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    LOGGER.error("Stream producer encountered error: %s", e)
                finally:
                    # A sentinel put_nowait can be lost when the queue is full. The
                    # event is unconditional and wakes a consumer blocked in get().
                    producer_done.set()

            producer_task = asyncio.create_task(producer())

            current_part = 0
            # Only a file starting at offset 0 can carry FLAC metadata. The
            # repairer buffers one chunk while it needs lookahead, so a
            # PICTURE block larger than a 64 KB chunk is still patched.
            repairer = FlacMetadataRepairer() if offset == 0 else None
            drained: Deque[bytes] = deque()
            while bytes_sent < total_req_bytes:
                if drained:
                    chunk = drained.popleft()
                else:
                    produced = await _next_produced_chunk(q, producer_done)
                    if produced is None:
                        if repairer is not None:
                            drained.extend(repairer.flush())
                        if not drained:
                            if bytes_sent < total_req_bytes:
                                LOGGER.error("Stream truncated: served %s/%s bytes for chat=%s msg=%s", bytes_sent, total_req_bytes, chat_id, message_id)
                                if stream_id:
                                    StreamMonitor.finish_stream(stream_id, reason="error")
                                raise IOError(f"Audio stream incomplete: received {bytes_sent} of {total_req_bytes} bytes")
                            break
                        chunk = drained.popleft()
                    else:
                        chunk = repairer.feed(produced) if repairer is not None else produced
                        if not chunk:
                            # Still waiting for lookahead into the next chunk.
                            continue

                current_part += 1
                if part_count == 1:
                    slice_data = chunk[first_cut:first_cut + total_req_bytes]
                elif current_part == 1:
                    slice_data = chunk[first_cut:]
                elif current_part == part_count:
                    slice_data = chunk[:last_cut]
                else:
                    slice_data = chunk

                if slice_data:
                    bytes_sent += len(slice_data)
                    if stream_id:
                        StreamMonitor.update_stream_progress(
                            stream_id,
                            len(slice_data),
                            dc_id=dc_id,
                            bot_index=c_idx,
                        )
                    yield slice_data
        finally:
            if busy_marked:
                mark_client_idle(c_idx, owner=owner)
            stop_event.set()
            if producer_task:
                producer_task.cancel()
                try:
                    await asyncio.wait_for(
                        asyncio.shield(producer_task),
                        timeout=PRODUCER_CANCEL_TIMEOUT_SECONDS,
                    )
                except asyncio.TimeoutError:
                    pass
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass
                # The producer is best-effort after the response ends; make sure
                # it is finished (or explicitly abandoned) before returning so
                # it cannot mutate bookkeeping afterwards.
                if producer_task.done() and not producer_task.cancelled():
                    try:
                        producer_task.exception()
                    except asyncio.CancelledError:
                        pass
                    except Exception:
                        pass
            if stream_id:
                StreamMonitor.finish_stream(
                    stream_id,
                    reason="completed" if bytes_sent >= total_req_bytes else "disconnected",
                )

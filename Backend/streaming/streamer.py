import asyncio
import math
import random
import re
from typing import AsyncGenerator, Optional, Tuple
from pyrogram import Client, raw
from pyrogram.errors import (
    AuthBytesInvalid,
    AuthKeyDuplicated,
    AuthKeyInvalid,
    AuthKeyPermEmpty,
    AuthKeyUnregistered,
    AuthKeyUnsynchronized,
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
from Backend.streaming.utils import LRUCache, repair_flac_metadata


_AUTH_KEY_ERRORS = (
    AuthKeyUnregistered,
    AuthKeyInvalid,
    AuthKeyDuplicated,
    AuthKeyPermEmpty,
    AuthKeyUnsynchronized,
    SessionExpired,
    SessionRevoked,
)
_FILE_REFERENCE_ERRORS = (FileReferenceExpired, FileReferenceEmpty, FileReferenceInvalid)
_AUTH_ERROR_NAMES = {
    "AUTH_KEY_UNREGISTERED", "AUTH_KEY_INVALID", "AUTH_KEY_DUPLICATED",
    "AUTH_KEY_PERM_EMPTY", "AUTH_KEY_UNSYNCHRONIZED", "SESSION_EXPIRED", "SESSION_REVOKED",
}
_FILE_REFERENCE_NAMES = {"FILE_REFERENCE_EXPIRED", "FILE_REFERENCE_EMPTY", "FILE_REFERENCE_INVALID"}


def _is_auth_key_error(exc: BaseException) -> bool:
    """Typed RPC-name check; never treat an unrelated error containing "401" as auth failure."""
    if isinstance(exc, _AUTH_KEY_ERRORS):
        return True
    name = str(getattr(exc, "NAME", "") or "").upper()
    if name in _AUTH_ERROR_NAMES:
        return True
    code = getattr(exc, "CODE", None)
    if code is None:
        code = getattr(type(exc), "CODE", None)
    return code == 401 and ("AUTH_KEY" in name or "SESSION" in name)


def _is_file_reference_error(exc: BaseException) -> bool:
    if isinstance(exc, _FILE_REFERENCE_ERRORS):
        return True
    return str(getattr(exc, "NAME", "") or "").upper() in _FILE_REFERENCE_NAMES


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


class AudioStreamer:
    CHUNK_SIZE = 512 * 1024  # 512 KB chunks are optimal for audio streaming latency

    def __init__(self, client: Client):
        self.client = client
        self._file_cache: LRUCache[Tuple[str, int, int], FileId] = LRUCache(maxsize=5000, ttl=3600.0)
        self._session_lock = asyncio.Lock()

    async def get_file_properties(
        self,
        chat_id: int,
        message_id: int,
        client: Optional[Client] = None,
    ) -> FileId:
        active_client = client or self.client
        client_tag = getattr(active_client, "name", "default")
        key = (client_tag, int(chat_id), int(message_id))
        if key in self._file_cache:
            return self._file_cache[key]

        message = await active_client.get_messages(chat_id, message_id)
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

        async with self._session_lock:
            media_session = active_client.media_sessions.get(dc_id)
            if media_session:
                return media_session

            test_mode = await active_client.storage.test_mode()
            current_dc = await active_client.storage.dc_id()

            # Kurigram accepts these call shapes/attributes at runtime,
            # but its shipped stubs describe an older Auth/Session API.
            if dc_id != current_dc:
                auth_key = await Auth(active_client, dc_id, test_mode).create()  # type: ignore[call-arg,arg-type]
            else:
                auth_key = await active_client.storage.auth_key()

            session = Session(active_client, dc_id, auth_key, test_mode, is_media=True)  # type: ignore[call-arg]
            session.no_updates = True  # type: ignore[attr-defined]
            session.timeout = 30  # type: ignore[attr-defined]
            session.sleep_threshold = 60  # type: ignore[attr-defined]
            await session.start()

            if dc_id != current_dc:
                auth_ok = False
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
                    try:
                        await session.stop()
                    except Exception:
                        pass
                    raise ConnectionError(f"Could not authorize media session for DC {dc_id}")

            active_client.media_sessions[dc_id] = session
            return session

    @staticmethod
    def _get_location(file_id: FileId) -> raw.types.InputDocumentFileLocation:
        return raw.types.InputDocumentFileLocation(
            id=file_id.media_id,
            access_hash=file_id.access_hash,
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
            session = await self._get_media_session(file_id.dc_id, client=self.client)
            location = self._get_location(file_id)
            # Pass the timeout to Kurigram itself: cancelling an outer wait_for
            # would abandon a pending result entry in session.results.
            res = await session.send(
                raw.functions.upload.GetFile(location=location, offset=0, limit=size),
                timeout=12.0,
            )
            return getattr(res, "bytes", None)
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
        from Backend.telegram.clients import client_failures, select_best_client, work_loads
        from Backend.streaming.analytics import StreamMonitor

        primary_fid = await self.get_file_properties(chat_id, message_id, client=self.client)
        # For private chats (chat_id > 0), only the primary bot can access the user's private messages
        if int(chat_id) > 0:
            c_idx, c_client = 0, self.client
        else:
            c_idx, c_client = select_best_client(primary_fid.dc_id)
        work_loads[c_idx] = work_loads.get(c_idx, 0) + 1

        producer_task = None
        stop_event = asyncio.Event()
        producer_done = asyncio.Event()
        bytes_sent = 0
        total_req_bytes = max(1, end_byte - start_byte + 1)
        dc_id = primary_fid.dc_id

        try:
            # Use client-specific FileId so Telegram file references match the caller client
            if c_client is not self.client:
                try:
                    file_id = await self.get_file_properties(chat_id, message_id, client=c_client)
                except Exception as bot_err:
                    LOGGER.warning("Worker bot #%s failed to probe message: %s. Using primary bot.", c_idx, bot_err)
                    work_loads[c_idx] = max(0, work_loads.get(c_idx, 1) - 1)
                    client_failures[c_idx] = client_failures.get(c_idx, 0) + 1
                    c_idx, c_client = 0, self.client
                    work_loads[c_idx] = work_loads.get(c_idx, 0) + 1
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
                        await asyncio.sleep(float(fw.value) + random.uniform(0.5, 1.5))
                    except Exception as e:
                        client_failures[c_idx] = client_failures.get(c_idx, 0) + 1
                        if _is_auth_key_error(e):
                            LOGGER.warning("Auth key invalidated on DC %s. Evicting and re-authorizing media session...", dc_id)
                            async with self._session_lock:
                                old_session = c_client.media_sessions.pop(dc_id, None)
                            # Session.start() opens sockets and recv/ping tasks: always stop it.
                            if old_session is not None:
                                try:
                                    await old_session.stop()
                                except Exception as stop_err:
                                    LOGGER.debug("Failed to stop stale media session on DC %s: %s", dc_id, stop_err)
                            await asyncio.sleep(0.5)
                            try:
                                session = await self._get_media_session(dc_id, client=c_client)
                            except Exception as reauth_err:
                                LOGGER.error("Re-authentication failed: %s", reauth_err)
                        elif _is_file_reference_error(e):
                            LOGGER.warning("File reference expired for chat=%s msg=%s on worker #%s. Refreshing...", chat_id, message_id, c_idx)
                            refreshed_fid = None
                            try:
                                # Purge all cached file_ids for this chat_id and message_id across all client tags
                                stale_keys = [k for k in list(self._file_cache.keys()) if k[1] == int(chat_id) and k[2] == int(message_id)]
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
                                work_loads[c_idx] = max(0, work_loads.get(c_idx, 1) - 1)
                                c_idx, c_client = 0, self.client
                                work_loads[c_idx] = work_loads.get(c_idx, 0) + 1
                                if refreshed_fid is None:
                                    refreshed_fid = await self.get_file_properties(chat_id, message_id, client=c_client)
                                dc_id = refreshed_fid.dc_id
                                session = await self._get_media_session(dc_id, client=c_client)
                                location = self._get_location(refreshed_fid)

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
            while bytes_sent < total_req_bytes:
                chunk = await _next_produced_chunk(q, producer_done)
                if chunk is None:
                    if bytes_sent < total_req_bytes:
                        LOGGER.error("Stream truncated: served %s/%s bytes for chat=%s msg=%s", bytes_sent, total_req_bytes, chat_id, message_id)
                        if stream_id:
                            StreamMonitor.finish_stream(stream_id, reason="error")
                        raise IOError(f"Audio stream incomplete: received {bytes_sent} of {total_req_bytes} bytes")
                    break

                current_part += 1
                if current_part == 1 and offset == 0:
                    chunk = repair_flac_metadata(chunk)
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
            work_loads[c_idx] = max(0, work_loads.get(c_idx, 1) - 1)
            stop_event.set()
            if producer_task and not producer_task.done():
                producer_task.cancel()
            if stream_id:
                StreamMonitor.finish_stream(
                    stream_id,
                    reason="completed" if bytes_sent >= total_req_bytes else "disconnected",
                )

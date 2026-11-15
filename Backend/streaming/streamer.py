import asyncio
import math
import random
import re
from typing import AsyncGenerator, Dict, Optional, Tuple, Union
from pyrogram import Client, raw
from pyrogram.errors import AuthBytesInvalid
from pyrogram.file_id import FileId
from pyrogram.session import Auth, Session
from Backend.logger import LOGGER


class AudioStreamer:
    CHUNK_SIZE = 512 * 1024  # 512 KB chunks are optimal for audio streaming latency

    def __init__(self, client: Client):
        self.client = client
        self._file_cache: Dict[Tuple[str, int, int], FileId] = {}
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

            if dc_id != current_dc:
                auth_key = await Auth(active_client, dc_id, test_mode).create()
            else:
                auth_key = await active_client.storage.auth_key()

            session = Session(active_client, dc_id, auth_key, test_mode, is_media=True)
            session.no_updates = True
            session.timeout = 30
            session.sleep_threshold = 60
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
        from Backend.telegram.clients import select_best_client, work_loads
        from Backend.streaming.analytics import StreamMonitor

        primary_fid = await self.get_file_properties(chat_id, message_id, client=self.client)
        c_idx, c_client = select_best_client(primary_fid.dc_id)
        work_loads[c_idx] = work_loads.get(c_idx, 0) + 1

        # Use client-specific FileId so Telegram file references match the caller client
        if c_client is not self.client:
            try:
                file_id = await self.get_file_properties(chat_id, message_id, client=c_client)
            except Exception as bot_err:
                LOGGER.warning("Worker bot #%s failed to probe message: %s. Using primary bot.", c_idx, bot_err)
                work_loads[c_idx] = max(0, work_loads.get(c_idx, 1) - 1)
                c_idx, c_client = 0, self.client
                work_loads[c_idx] = work_loads.get(c_idx, 0) + 1
                file_id = primary_fid
        else:
            file_id = primary_fid

        session = await self._get_media_session(file_id.dc_id, client=c_client)
        location = self._get_location(file_id)

        chunk_size = self.CHUNK_SIZE
        offset = (start_byte // chunk_size) * chunk_size
        first_cut = start_byte - offset
        total_req_bytes = end_byte - start_byte + 1
        last_chunk_offset = (end_byte // chunk_size) * chunk_size
        last_cut = (end_byte - last_chunk_offset) + 1
        part_count = int(math.ceil((end_byte - offset + 1) / chunk_size))

        q: asyncio.Queue = asyncio.Queue(maxsize=4)
        stop_event = asyncio.Event()

        async def fetch_chunk(off: int) -> Optional[bytes]:
            nonlocal session, location, c_client, c_idx
            tries = 0
            while tries < 5 and not stop_event.is_set():
                try:
                    res = await asyncio.wait_for(
                        session.send(raw.functions.upload.GetFile(location=location, offset=off, limit=chunk_size)),
                        timeout=15.0,
                    )
                    chunk_bytes = getattr(res, "bytes", None)
                    if chunk_bytes is not None:
                        return chunk_bytes
                    return None
                except Exception as e:
                    err_str = str(e)
                    if "AUTH_KEY_UNREGISTERED" in err_str or "auth_key" in err_str.lower() or "401" in err_str:
                        LOGGER.warning("Auth key invalidated on DC %s. Evicting and re-authorizing media session...", file_id.dc_id)
                        async with self._session_lock:
                            c_client.media_sessions.pop(file_id.dc_id, None)
                        await asyncio.sleep(0.5)
                        try:
                            session = await self._get_media_session(file_id.dc_id, client=c_client)
                        except Exception as reauth_err:
                            LOGGER.error("Re-authentication failed: %s", reauth_err)
                    elif "FILE_REFERENCE" in err_str or "file_reference" in err_str.lower():
                        LOGGER.warning("File reference expired for chat=%s msg=%s on worker #%s. Refreshing...", chat_id, message_id, c_idx)
                        try:
                            c_tag = getattr(c_client, "name", "default")
                            self._file_cache.pop((c_tag, int(chat_id), int(message_id)), None)
                            refreshed_fid = await self.get_file_properties(chat_id, message_id, client=c_client)
                            location = self._get_location(refreshed_fid)
                        except Exception as ref_err:
                            LOGGER.error("Failed to refresh file location: %s", ref_err)

                        # Fallback to primary client if auxiliary client fails repeatedly
                        if tries >= 1 and c_client is not self.client:
                            LOGGER.warning("Worker #%s failed file reference. Switching to primary bot.", c_idx)
                            work_loads[c_idx] = max(0, work_loads.get(c_idx, 1) - 1)
                            c_idx, c_client = 0, self.client
                            work_loads[c_idx] = work_loads.get(c_idx, 0) + 1
                            session = await self._get_media_session(primary_fid.dc_id, client=c_client)
                            refreshed_fid = await self.get_file_properties(chat_id, message_id, client=c_client)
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
            finally:
                await q.put(None)

        producer_task = asyncio.create_task(producer())

        try:
            current_part = 0
            bytes_sent = 0
            while bytes_sent < total_req_bytes:
                chunk = await q.get()
                if chunk is None:
                    break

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
                            dc_id=file_id.dc_id,
                            bot_index=c_idx,
                        )
                    yield slice_data
        finally:
            work_loads[c_idx] = max(0, work_loads.get(c_idx, 1) - 1)
            stop_event.set()
            if not producer_task.done():
                producer_task.cancel()
            if stream_id:
                StreamMonitor.finish_stream(
                    stream_id,
                    reason="completed" if bytes_sent >= total_req_bytes else "disconnected",
                )

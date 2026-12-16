import asyncio
import time
from typing import Any, Dict, List, Optional, Set, Tuple
from pyrogram import Client, filters
from pyrogram.errors import FloodWait
from pyrogram.types import Message

from Backend.config import Config
from Backend.database.db import MusicDB
from Backend.logger import LOGGER
from Backend.metadata.tags import extract_metadata_from_message
from Backend.telegram import bot as bot_module
from Backend.telegram import clients as clients_module
from Backend.telegram.bot import StreamBot

SCAN_BATCH_SIZE = 200
MAX_EMPTY_BATCHES = 250
# Bounded retries for a single failed message range. Whole-slice fetch failures
# are never checkpointed; a persistently failing *individual* audio message is
# retried a bounded number of times so it cannot block older slices.
MAX_FETCH_ATTEMPTS = 3
MAX_FLOOD_WAITS_PER_BATCH = 6
AUTO_RESUME_BASE_DELAY_SECONDS = 30.0
AUTO_RESUME_MAX_DELAY_SECONDS = 300.0
MAX_AUTO_RESUME_STALLS = 5
# A hard failure on one message id can fail a whole deferred-retry batch. Split
# such a batch recursively (with a bounded depth) so healthy ids are still
# retried instead of staying permanently due behind the bad one.
MAX_FETCH_SPLIT_DEPTH = 8
# A status repair can itself be superseded; recheck and retry a bounded number
# of times so the newest generation's fields are the ones that land.
MAX_GENERATION_REPAIR_ATTEMPTS = 3

# A failed message is retried after 5 minutes, then 15 minutes, then marked
# permanently failed with one give-up log. Permanent records stay in MongoDB
# (and are skipped by future scans) so a corrupt message is not retried forever.
SCAN_FAILURE_BACKOFF_SECONDS = (300.0, 900.0)
MAX_SCAN_FAILURE_ATTEMPTS = len(SCAN_FAILURE_BACKOFF_SECONDS) + 1

# Extensions that need raw-byte tag sniffing when Telegram only gives us a
# generic document (no native audio title/performer metadata).
AUDIO_FILE_EXTENSIONS = {"flac", "mp3", "m4a", "ogg", "opus", "wav", "alac"}


class AudioIngestError(RuntimeError):
    """Raised when an audio message could not be persisted to the database."""


def needs_initial_chunk(message: Message) -> bool:
    """Return True only when embedded tags must be read from the media bytes.

    Native audio messages already carry title/performer, so fetching a chunk for
    them would add network traffic without improving metadata. Documents whose
    MIME type is already ``audio/*`` are treated the same way; only generic
    documents with a known audio filename are sniffed.
    """
    if getattr(message, "audio", None):
        return False
    document = getattr(message, "document", None)
    if not document:
        return False
    mime = str(getattr(document, "mime_type", "") or "").lower()
    if mime.startswith("audio/"):
        return False
    filename = str(getattr(document, "file_name", "") or "").lower()
    ext = filename.rsplit(".", 1)[-1] if "." in filename else ""
    return ext in AUDIO_FILE_EXTENSIONS


def get_scan_clients():
    """Return all connected bot clients from multi_clients pool for concurrent distributed scanning."""
    try:
        from Backend.telegram.clients import multi_clients
        clients = [c for c in multi_clients.values() if getattr(c, "is_connected", False)]
        if clients:
            return clients
    except Exception as e:
        LOGGER.debug(f"Could not retrieve multi_clients pool: {e}")
    return [StreamBot]


def _scan_client_id(client: Client) -> Optional[int]:
    """Map a scan client back to its pool id for workload accounting."""
    registry = getattr(clients_module, "multi_clients", {})
    for cid, registered in registry.items():
        if registered is client:
            try:
                return int(cid)
            except (TypeError, ValueError):
                return None
    return None


def _scan_workload_owner(channel_id: int, generation: Optional[int]) -> str:
    """Scope workload marks to one scan generation of one channel.

    A forced token swap detaches the old generation's marks; its releases then
    cannot decrement the replacement client's workload.
    """
    return f"scan:{int(channel_id)}:{generation}"


async def _get_due_scan_failures(channel_id: int) -> List[Tuple[int, int]]:
    """Load due failures as ``(message_id, attempts)`` pairs.

    The DB contract returns dictionaries with both fields; the legacy
    id-only form is still accepted while that migration is in flight. The
    persisted attempt count is the retry budget across process restarts, so it
    must travel with the id instead of being reset to zero here.
    """
    getter = getattr(MusicDB, "get_due_scan_failures", None)
    if getter is None:
        return []
    now = time.time()
    try:
        due = await getter(
            int(channel_id), now, max_attempts=MAX_SCAN_FAILURE_ATTEMPTS
        )
    except TypeError:
        # Transitional DBs still expose the old two-argument signature. Let
        # real failures propagate: pre-scan errors must produce an error status
        # instead of leaving the channel stuck in ``scanning``.
        due = await getter(int(channel_id), now)
    records: List[Tuple[int, int]] = []
    for item in due or ():
        if isinstance(item, dict):
            raw_id = item.get("message_id")
            raw_attempts = item.get("attempts", 0)
        else:
            # Legacy shape: a bare message id with an unknown attempt count.
            raw_id, raw_attempts = item, 0
        if raw_id is None:
            continue
        try:
            mid = int(raw_id)
            attempts = max(0, int(raw_attempts))
        except (TypeError, ValueError):
            continue
        records.append((mid, attempts))
    return records


async def _record_scan_failure(channel_id: int, message_id: int, attempts: int) -> None:
    """Persist one failed message with bounded attempts and growing backoff."""
    recorder = getattr(MusicDB, "record_scan_failure", None)
    if recorder is None:
        return
    delay_index = min(max(int(attempts), 1) - 1, len(SCAN_FAILURE_BACKOFF_SECONDS) - 1)
    next_retry_at = time.time() + SCAN_FAILURE_BACKOFF_SECONDS[delay_index]
    try:
        await recorder(int(channel_id), int(message_id), int(attempts), next_retry_at)
    except Exception as e:
        LOGGER.warning(f"Could not persist scan failure for {channel_id}/{message_id}: {e}")


async def _clear_scan_failure(channel_id: int, message_id: int) -> None:
    """Forget a failure only after the message was actually ingested."""
    clearer = getattr(MusicDB, "clear_scan_failure", None)
    if clearer is None:
        return
    try:
        await clearer(int(channel_id), int(message_id))
    except Exception as e:
        LOGGER.warning(f"Could not clear scan failure for {channel_id}/{message_id}: {e}")


async def _mark_scan_failure_permanent(channel_id: int, message_id: int) -> None:
    """Record an exhausted retry budget so future scans skip the bad message."""
    marker = getattr(MusicDB, "mark_scan_failure_permanent", None)
    if marker is None:
        return
    try:
        await marker(int(channel_id), int(message_id))
    except Exception as e:
        LOGGER.warning(
            f"Could not mark scan failure permanent for {channel_id}/{message_id}: {e}"
        )


async def _get_permanent_scan_failure_ids(channel_id: int) -> Set[int]:
    """Load already-exhausted IDs when the DB layer exposes them.

    The DB contract requires ``get_due_scan_failures`` to exclude permanent
    records; this optional getter lets a fresh process skip them in normal
    passes too instead of rediscovering the same corrupt payload.
    """
    getter = getattr(MusicDB, "get_permanent_scan_failures", None)
    if getter is None:
        return set()
    try:
        records = await getter(int(channel_id))
    except Exception as e:
        LOGGER.warning(f"Could not load permanent scan failures for {channel_id}: {e}")
        return set()
    ids: Set[int] = set()
    for item in records or ():
        raw_id = item.get("message_id") if isinstance(item, dict) else item
        try:
            if raw_id is not None:
                ids.add(int(raw_id))
        except (TypeError, ValueError):
            continue
    return ids


_channel_cache: Dict[str, Any] = {"timestamp": 0.0, "channel_ids": set()}


def invalidate_channel_cache():
    """Force cache expiration for active channel IDs."""
    _channel_cache["timestamp"] = 0.0
    _channel_cache["channel_ids"] = set()


async def get_active_channel_ids() -> Set[int]:
    """Cache active channel IDs with 60-second TTL to avoid hitting MongoDB on every message."""
    now = time.time()
    if _channel_cache["timestamp"] > 0 and now - _channel_cache["timestamp"] < 60.0:
        return _channel_cache["channel_ids"]

    try:
        channels = await MusicDB.get_channels()
        if channels:
            # MongoDB channels is single source of truth when populated
            cids = {ch["channel_id"] for ch in channels if ch.get("is_active", True)}
        else:
            # Fall back to Config.MUSIC_CHANNELS only on initial uninitialized database
            cids = set(Config.MUSIC_CHANNELS)
        _channel_cache["channel_ids"] = cids
        _channel_cache["timestamp"] = now
        return cids
    except Exception as e:
        LOGGER.warning(f"Error fetching active channels from DB: {e}")
        return _channel_cache["channel_ids"]


async def process_audio_message(message: Message, fetch_chunk: bool = False) -> Optional[str]:
    """Ingest one message.

    Returns a track id on success and ``None`` for genuinely non-audio or
    unsupported messages. Database/ingest errors are raised as
    :class:`AudioIngestError` so callers never checkpoint a slice containing a
    message that failed to persist.
    """
    chat = getattr(message, "chat", None)
    try:
        raw_chunk: Optional[bytes] = None
        # init_bot() assigns the streamer to the client; fall back to the
        # module-level alias so both import styles keep working.
        chunk_streamer = getattr(StreamBot, "streamer", None) or bot_module.streamer
        # Only fetch raw chunk if explicitly asked (e.g. for non-audio document files without extension)
        if fetch_chunk and chunk_streamer and chat is not None and chat.id is not None:
            try:
                raw_chunk = await chunk_streamer.get_initial_chunk(
                    int(chat.id), message.id, size=65536
                )
            except Exception as e:
                # A failed chunk fetch is not fatal: native Telegram metadata
                # can still be extracted without the extra network read.
                LOGGER.debug(f"Could not fetch initial chunk for {chat.id}/{message.id}: {e}")

        # Extract native Telegram audio metadata (fast, zero network overhead)
        data = extract_metadata_from_message(message, raw_chunk=raw_chunk)
        if not data:
            return None
        track_id = await MusicDB.upsert_track(data)
        if not track_id:
            raise AudioIngestError(f"No track id returned for message {message.id}")
        return track_id
    except AudioIngestError:
        raise
    except Exception as e:
        LOGGER.error(
            f"Error processing message {getattr(message, 'id', '?')} in chat "
            f"{getattr(chat, 'id', 'unknown') if chat is not None else 'unknown'}: {e}"
        )
        raise AudioIngestError(f"Failed to ingest message {getattr(message, 'id', '?')}: {e}") from e


async def probe_last_message_id(client: Client, chat_id: int) -> Optional[int]:
    """Determine highest message ID in channel without requiring write permissions."""
    try:
        # Pyrogram types get_chat_history as Optional[AsyncGenerator]; a None
        # return used to fail inside `async for` and fall through to the
        # send/delete probe below via the except block. Keep that behaviour
        # explicit so the iterator is typed narrowly for mypy.
        history = client.get_chat_history(chat_id, limit=1)
        if history is None:
            raise TypeError("get_chat_history returned no iterator")
        async for msg in history:
            if msg and msg.id:
                return msg.id
    except Exception as e:
        LOGGER.debug(f"get_chat_history probe failed for {chat_id}: {e}")

    # Fallback to probe message send & delete if permissions allow
    try:
        probe_msg = await client.send_message(chat_id, "🔍 Indexing library...")
        if probe_msg is None:
            raise TypeError("send_message returned no message")
        last_id = probe_msg.id
    except Exception as e:
        LOGGER.warning(f"Could not probe last message ID in {chat_id} (will fallback): {e}")
        return None
    try:
        await client.delete_messages(chat_id, last_id)
    except Exception as e:
        LOGGER.debug(f"Could not delete probe message {last_id} in {chat_id}: {e}")
    return last_id


class ChannelScanManager:
    """Manages background channel scans with resume, pause, cancel, and live progress."""

    def __init__(self) -> None:
        self._tasks: Dict[int, asyncio.Task] = {}
        self._pause_flags: Dict[int, asyncio.Event] = {}
        # Channel -> generation of the currently running worker. Pause/resume
        # are only meaningful while this matches the current generation.
        self._active_workers: Dict[int, int] = {}
        self._stop_flags: Dict[int, bool] = {}
        self._progress: Dict[int, Dict[str, Any]] = {}
        # Status writes scheduled from sync methods (pause/resume/cancel) are
        # tracked so they can be awaited before a worker's final status write.
        self._channel_db_tasks: Dict[int, Set[asyncio.Task]] = {}
        # Monotonically increasing per-channel scan generation. Every worker
        # and every scheduled status write captures the generation it belongs
        # to; stale writers are ignored so a cancelled scan cannot overwrite a
        # newer scan's status.
        self._scan_generations: Dict[int, int] = {}
        # Attempt counts for persisted failures. MongoDB stores the retry time
        # (the source of truth across processes); this map lets one process
        # enforce the bounded retry budget across successive scans.
        self._scan_failure_attempts: Dict[int, Dict[int, int]] = {}
        # IDs whose retry budget is spent. They are never fetched for an
        # in-band retry again, not even in a later scan in this process.
        self._permanent_scan_failures: Dict[int, Set[int]] = {}
        # cid -> generation -> last intended DB fields. Used to repair a stale
        # status/checkpoint write that lands after a newer scan took over.
        self._channel_writes: Dict[int, Dict[int, Dict[str, Any]]] = {}
        # Channels started via start_scan() automatically schedule a delayed
        # resume if they stop prematurely or error before reaching message 1.
        self._auto_resume_channels: Set[int] = set()
        self._auto_resume_tasks: Dict[int, asyncio.Task] = {}
        self._auto_resume_stalls: Dict[int, Tuple[int, int]] = {}  # cid -> (last_id, stall_count)

    def _new_generation(self, channel_id: int) -> int:
        cid = int(channel_id)
        generation = self._scan_generations.get(cid, 0) + 1
        self._scan_generations[cid] = generation
        return generation

    def _current_generation(self, channel_id: int) -> int:
        return self._scan_generations.get(int(channel_id), 0)

    def _is_current_scan(self, channel_id: int, generation: Optional[int]) -> bool:
        if generation is None:
            return True  # no generation supplied: legacy caller, do not filter
        return self._current_generation(channel_id) == generation

    def _record_channel_write(
        self, cid: int, generation: int, fields: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Remember the newest intended fields for a generation."""
        merged = self._channel_writes.setdefault(cid, {}).setdefault(generation, {})
        merged.update(fields)
        merged["scan_generation"] = generation
        return dict(merged)

    async def _write_generation_safe(
        self, channel_id: int, generation: Optional[int], fields: Dict[str, Any]
    ) -> None:
        """Stamp generation on a DB write and repair a stale overwrite.

        The DB layer's ``update_channel`` only sets fields; it cannot compare
        against a generation inside the same update. Every write therefore
        stamps ``scan_generation`` and rechecks after the await. When a newer
        scan superseded this one during the write, the newer generation's last
        intended status/checkpoint is written back instead of being lost.
        """
        cid = int(channel_id)
        if generation is None:
            generation = self._current_generation(cid)
        if not self._is_current_scan(cid, generation):
            return
        self._record_channel_write(cid, generation, fields)
        payload = dict(fields)
        payload["scan_generation"] = generation
        await MusicDB.update_channel(cid, payload)
        for attempt in range(1, MAX_GENERATION_REPAIR_ATTEMPTS + 1):
            if self._is_current_scan(cid, generation):
                return

            # The generation can change again while this repair is in flight.
            # Always rebuild the payload from the newest generation's last
            # intended fields instead of writing a stale restore back.
            current = self._current_generation(cid)
            restore = dict(self._channel_writes.get(cid, {}).get(current, {}))
            if not restore.get("scan_status"):
                status = self.get_progress(cid).get("status")
                if status in {
                    "idle", "scanning", "paused", "cancelled",
                    "completed", "stopped", "error",
                }:
                    restore["scan_status"] = status
            if not restore:
                return
            restore["scan_generation"] = current
            LOGGER.info(
                f"Channel {cid}: restoring scan status from generation {current} "
                f"after a stale generation {generation} write landed "
                f"(attempt {attempt}/{MAX_GENERATION_REPAIR_ATTEMPTS})."
            )
            try:
                await MusicDB.update_channel(cid, restore)
            except Exception as e:
                LOGGER.warning(f"Could not restore current status for channel {cid}: {e}")
                return
            if self._is_current_scan(cid, current):
                return
            if attempt == MAX_GENERATION_REPAIR_ATTEMPTS:
                LOGGER.warning(
                    f"Channel {cid}: scan status repair is still superseded after "
                    f"{attempt} attempts (current generation "
                    f"{self._current_generation(cid)}); leaving the newest "
                    "generation's in-memory status as authoritative."
                )

    def _active_pause_event(self, channel_id: int) -> Optional[asyncio.Event]:
        """Return the pause event only while this generation has a live worker."""
        cid = int(channel_id)
        generation = self._active_workers.get(cid)
        if generation is None or generation != self._current_generation(cid):
            return None
        return self._pause_flags.get(cid)

    @staticmethod
    def _new_progress(cid: int, **overrides: Any) -> Dict[str, Any]:
        progress = {
            "channel_id": cid,
            "status": "idle",
            "current_id": 0,
            "latest_id": 0,
            "percent": 0.0,
            "tracks_indexed": 0,
            "scanned_count": 0,
            "active_bots": len(get_scan_clients()),
        }
        progress.update(overrides)
        return progress

    def _update_progress(self, channel_id: int, **fields: Any) -> Dict[str, Any]:
        """Update progress safely even after reset_all_progress() cleared it."""
        cid = int(channel_id)
        progress = self._progress.setdefault(cid, self._new_progress(cid))
        progress.update(fields)
        return progress

    def _schedule_channel_update(
        self, channel_id: int, fields: Dict[str, Any], generation: Optional[int] = None
    ) -> None:
        cid = int(channel_id)

        async def _write_if_current() -> None:
            await self._write_generation_safe(cid, generation, dict(fields))

        task = asyncio.create_task(_write_if_current())
        bucket = self._channel_db_tasks.setdefault(cid, set())
        bucket.add(task)
        task.add_done_callback(lambda done: self._on_channel_db_done(cid, bucket, done))

    def _on_channel_db_done(self, cid: int, bucket: Set[asyncio.Task], task: asyncio.Task) -> None:
        bucket.discard(task)
        if not task.cancelled():
            exc = task.exception()
            if exc:
                LOGGER.warning(f"Channel {cid} status update failed: {exc}")
        if not bucket:
            self._channel_db_tasks.pop(cid, None)

    async def _flush_channel_updates(self, channel_id: int) -> None:
        """Drain pending status writes so a stale one cannot overwrite final status."""
        pending = list(self._channel_db_tasks.get(int(channel_id), ()))
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    def get_progress(self, channel_id: int) -> Dict[str, Any]:
        cid = int(channel_id)
        return self._progress.get(cid, self._new_progress(cid))

    def get_all_progress(self) -> Dict[str, Dict[str, Any]]:
        return {str(k): v for k, v in self._progress.items()}

    def _cancel_auto_resume(self, channel_id: int, *, clear_intent: bool = True) -> None:
        cid = int(channel_id)
        if clear_intent:
            self._auto_resume_channels.discard(cid)
            self._auto_resume_stalls.pop(cid, None)
        task = self._auto_resume_tasks.pop(cid, None)
        if task is not None and not task.done():
            task.cancel()

    def _schedule_auto_resume(self, channel_id: int, last_scanned_id: int) -> None:
        cid = int(channel_id)
        if cid not in self._auto_resume_channels or self._stop_flags.get(cid, False):
            return
        prev_id, stalls = self._auto_resume_stalls.get(cid, (-1, 0))
        if prev_id == last_scanned_id:
            stalls += 1
        else:
            stalls = 0
        if stalls >= MAX_AUTO_RESUME_STALLS:
            LOGGER.warning(
                f"Channel {cid}: scan stalled at message {last_scanned_id} across "
                f"{stalls} auto-resume attempts; stopping automatic retries."
            )
            self._auto_resume_channels.discard(cid)
            return
        self._auto_resume_stalls[cid] = (last_scanned_id, stalls)
        delay = min(
            AUTO_RESUME_BASE_DELAY_SECONDS * (2 ** stalls),
            AUTO_RESUME_MAX_DELAY_SECONDS,
        )
        self._cancel_auto_resume(cid, clear_intent=False)

        async def _delayed_resume() -> None:
            try:
                await asyncio.sleep(delay)
                if cid not in self._auto_resume_channels or self._stop_flags.get(cid, False):
                    return
                LOGGER.info(
                    f"Auto-resuming incomplete scan for channel {cid} from message "
                    f"{last_scanned_id}..."
                )
                await self.start_scan(cid, resume=True, auto_resume=True)
            except asyncio.CancelledError:
                return
            except Exception as exc:
                LOGGER.warning(f"Auto-resume failed for channel {cid}: {exc}")
            finally:
                if self._auto_resume_tasks.get(cid) is asyncio.current_task():
                    self._auto_resume_tasks.pop(cid, None)

        self._auto_resume_tasks[cid] = asyncio.create_task(_delayed_resume())
        LOGGER.info(
            f"Channel {cid} scan paused/stopped at {last_scanned_id}; scheduled auto-resume in {delay:.0f}s."
        )

    async def resume_incomplete_scans(self) -> List[int]:
        """Resume active channels whose scans were interrupted or stopped before completion."""
        resumed: List[int] = []
        try:
            channels = await MusicDB.get_channels()
        except Exception as exc:
            LOGGER.warning(f"Could not inspect channels for startup scan resume: {exc}")
            return resumed
        for ch in channels or []:
            if not ch.get("is_active", True):
                continue
            cid = ch.get("channel_id")
            if cid is None:
                continue
            status = str(ch.get("scan_status") or "").lower().strip()
            last_id = int(ch.get("last_scanned_id") or 0)
            if status in ("scanning", "stopped", "error") or (
                last_id > 1 and status not in ("completed", "paused", "cancelled")
            ):
                LOGGER.info(
                    f"Resuming incomplete scan on startup for channel {cid} "
                    f"(status={status or 'unknown'}, last_scanned_id={last_id})."
                )
                await self.start_scan(int(cid), resume=True, auto_resume=True)
                resumed.append(int(cid))
        return resumed

    def shutdown(self) -> None:
        """Cancel pending auto-resume timers and active scan tasks on server exit."""
        for cid in list(self._auto_resume_tasks.keys()):
            self._cancel_auto_resume(cid, clear_intent=True)
        for cid in list(self._tasks.keys()):
            self.cancel_scan(cid)

    async def start_scan(
        self, channel_id: int, resume: bool = True, *, auto_resume: bool = True
    ) -> Dict[str, Any]:
        cid = int(channel_id)
        if cid in self._tasks and not self._tasks[cid].done():
            return {"status": "already_running", "channel_id": cid}

        self._cancel_auto_resume(cid, clear_intent=not auto_resume)
        if auto_resume:
            self._auto_resume_channels.add(cid)
            if not resume:
                self._auto_resume_stalls.pop(cid, None)
        self._stop_flags[cid] = False
        pause_event = asyncio.Event()
        pause_event.set()  # Not paused
        self._pause_flags[cid] = pause_event

        # Invalidate any previous worker before launching the new one: late
        # status writes from the old scan will see a stale generation.
        generation = self._new_generation(cid)
        self._active_workers[cid] = generation
        task = asyncio.create_task(self._scan_worker(cid, resume, generation))
        self._tasks[cid] = task
        return {"status": "started", "channel_id": cid}

    def pause_scan(self, channel_id: int) -> bool:
        cid = int(channel_id)
        self._cancel_auto_resume(cid, clear_intent=True)
        pause_event = self._active_pause_event(cid)
        if pause_event is not None:
            generation = self._current_generation(cid)
            pause_event.clear()
            self._update_progress(cid, status="paused")
            self._schedule_channel_update(cid, {"scan_status": "paused"}, generation)
            LOGGER.info(f"Scan paused for channel {cid}.")
            return True
        return False

    def resume_scan(self, channel_id: int) -> bool:
        cid = int(channel_id)
        pause_event = self._active_pause_event(cid)
        if pause_event is not None:
            generation = self._current_generation(cid)
            pause_event.set()
            self._update_progress(cid, status="scanning")
            self._schedule_channel_update(cid, {"scan_status": "scanning"}, generation)
            LOGGER.info(f"Scan resumed for channel {cid}.")
            return True
        return False

    def cancel_scan(self, channel_id: int) -> bool:
        cid = int(channel_id)
        self._cancel_auto_resume(cid, clear_intent=True)
        self._stop_flags[cid] = True
        pause_event = self._pause_flags.pop(cid, None)
        if pause_event is not None:
            pause_event.set()  # Unblock if paused so task can exit
        self._active_workers.pop(cid, None)
        # Invalidate the finishing worker: a cancellation is authoritative and
        # must not be overwritten by a worker that was already past its last
        # generation check. The status write below uses this new generation so
        # it is not suppressed by its own invalidation.
        generation = self._new_generation(cid)
        if cid in self._tasks:
            self._tasks[cid].cancel()
            self._tasks.pop(cid, None)
        self._update_progress(cid, status="cancelled")
        # Guard the fire-and-forget write: if a new scan starts before this
        # task runs, its "scanning" status must win.
        self._schedule_channel_update(cid, {"scan_status": "cancelled"}, generation)
        LOGGER.info(f"Scan cancelled for channel {cid}.")
        return True

    def reset_channel_progress(self, channel_id: int):
        cid = int(channel_id)
        self.cancel_scan(cid)
        # Invalidate the "cancelled" write scheduled by cancel_scan() so it cannot
        # overwrite the "idle" status written by a following clear_scan_database().
        self._new_generation(cid)
        for pending in list(self._channel_db_tasks.pop(cid, ())):
            if not pending.done():
                pending.cancel()
        self._permanent_scan_failures.pop(cid, None)
        self._scan_failure_attempts.pop(cid, None)
        self._progress[cid] = {
            "channel_id": cid,
            "status": "idle",
            "current_id": 0,
            "latest_id": 0,
            "percent": 0.0,
            "tracks_indexed": 0,
            "scanned_count": 0,
            "active_bots": len(get_scan_clients()),
        }

    def reset_all_progress(self):
        for cid in list(self._tasks.keys()):
            self.cancel_scan(cid)
        for cid in list(self._channel_db_tasks.keys()):
            self._new_generation(cid)
            for pending in list(self._channel_db_tasks.pop(cid, ())):
                if not pending.done():
                    pending.cancel()
        self._permanent_scan_failures.clear()
        self._scan_failure_attempts.clear()
        self._progress.clear()

    async def _write_terminal_status(
        self, channel_id: int, generation: Optional[int], status: str
    ) -> None:
        """Persist a terminal status only for the worker's own generation."""
        cid = int(channel_id)
        if not self._is_current_scan(cid, generation):
            return
        self._update_progress(cid, status=status)
        try:
            await self._flush_channel_updates(cid)
            if not self._is_current_scan(cid, generation):
                return
            await self._write_generation_safe(cid, generation, {"scan_status": status})
        except Exception as e:
            LOGGER.warning(f"Could not persist {status} status for channel {cid}: {e}")

    @staticmethod
    async def _await_scan_tasks(tasks: List[asyncio.Task]) -> None:
        """Run sibling workers, cancelling the rest as soon as one fails.

        A plain ``gather`` leaves healthy-looking siblings running after one
        worker raises, and a bare cancellation would swallow the original
        error. ``FIRST_EXCEPTION`` plus explicit cancellation gives one
        surfaceable failure and preserves CancelledError semantics.
        """
        first_error: Optional[BaseException] = None
        pending = set(tasks)
        try:
            while pending:
                done, pending = await asyncio.wait(
                    pending, return_when=asyncio.FIRST_EXCEPTION
                )
                for task in done:
                    exc: Optional[BaseException]
                    if task.cancelled():
                        exc = asyncio.CancelledError()
                    else:
                        exc = task.exception()
                    if exc is not None and first_error is None:
                        first_error = exc
                if first_error is not None and pending:
                    for task in pending:
                        task.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
                    pending.clear()
        except asyncio.CancelledError:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        if first_error is not None:
            raise first_error

    async def _scan_worker(self, channel_id: int, resume: bool, generation: Optional[int] = None):
        """Guarded entry point: every setup step and every client mark is covered."""
        cid = int(channel_id)
        if generation is None:
            generation = self._current_generation(cid) or self._new_generation(cid)
        marked_workloads: List[int] = []
        owner = _scan_workload_owner(cid, generation)
        try:
            # Hold a busy mark on every scan client for the whole scan, not just
            # individual fetches: deferred token removals must wait for probes
            # and post-processing too.
            bots = get_scan_clients()
            for client in bots:
                workload_id = _scan_client_id(client)
                if workload_id is not None:
                    clients_module.mark_client_busy(workload_id, owner=owner)
                    marked_workloads.append(workload_id)
            # Direct worker calls (without start_scan) still need a pause flag
            # for pause/resume while this generation is active.
            if cid not in self._pause_flags:
                event = asyncio.Event()
                event.set()
                self._pause_flags[cid] = event
            self._active_workers[cid] = generation
            await self._scan_worker_body(cid, resume, generation, bots)
        except asyncio.CancelledError:
            LOGGER.info(f"Multi-bot scan task cancelled for channel {cid}.")
            await self._write_terminal_status(cid, generation, "cancelled")
        except Exception as e:
            LOGGER.error(f"Unhandled error in multi-bot scan worker for {cid}: {e}", exc_info=True)
            await self._write_terminal_status(cid, generation, "error")
        finally:
            for workload_id in marked_workloads:
                clients_module.mark_client_idle(workload_id, owner=owner)
            # Only the current worker may clear its generation's pause flag.
            if self._active_workers.get(cid) == generation:
                self._active_workers.pop(cid, None)
                self._pause_flags.pop(cid, None)
            if self._tasks.get(cid) is asyncio.current_task():
                self._tasks.pop(cid, None)

    async def _scan_worker_body(
        self,
        channel_id: int,
        resume: bool,
        generation: Optional[int] = None,
        bots: Optional[List[Client]] = None,
    ):
        cid = int(channel_id)
        if generation is None:
            generation = self._current_generation(cid) or self._new_generation(cid)
        if bots is None:
            bots = get_scan_clients()
        LOGGER.info(f"Scan worker starting for channel: {cid} (resume={resume}) with {len(bots)} active bot(s)...")
        await self._write_generation_safe(cid, generation, {"scan_status": "scanning"})
        if not self._is_current_scan(cid, generation):
            return

        channel_doc = await MusicDB.get_channel(cid)
        last_scanned_id = (channel_doc or {}).get("last_scanned_id", 0) if resume else 0
        prev_latest_id = (channel_doc or {}).get("latest_msg_id", 0)

        # Determine upper message bound using primary or first bot
        latest_id = await probe_last_message_id(bots[0], cid)
        if not latest_id:
            latest_id = prev_latest_id or 5000

        # Do NOT persist latest_msg_id yet. The upward catch-up pass below may
        # leave failed high ranges; the checkpoint must only advance as far as
        # the highest range that was actually ingested.

        total_indexed = 0
        total_scanned = 0
        stats_lock = asyncio.Lock()

        # Failures are persisted in MongoDB so a later scan retries them after
        # their backoff. The in-memory sets only avoid retrying the same bad
        # message inside this process; MongoDB remains the source of truth.
        failure_attempts: Dict[int, int] = self._scan_failure_attempts.setdefault(cid, {})
        permanent_ids = await _get_permanent_scan_failure_ids(cid)
        if not self._is_current_scan(cid, generation):
            return
        self._permanent_scan_failures.setdefault(cid, set()).update(permanent_ids)
        # Skipped ids are never re-fetched for an in-band retry: this includes
        # exhausted failures as well as transient ones deferred to a later scan.
        deferred_failures: Set[int] = set(self._permanent_scan_failures.get(cid, set()))

        async def _note_failure(mid: int) -> None:
            """Persist one failed message, or give up after the bounded budget."""
            mid = int(mid)
            if mid in self._permanent_scan_failures.get(cid, set()):
                return
            attempts = failure_attempts.get(mid, 0) + 1
            deferred_failures.add(mid)
            if attempts >= MAX_SCAN_FAILURE_ATTEMPTS:
                LOGGER.warning(
                    f"Message {mid} in channel {cid} failed ingestion {attempts} times; "
                    "marking it permanently failed and skipping all future retries."
                )
                failure_attempts.pop(mid, None)
                self._permanent_scan_failures.setdefault(cid, set()).add(mid)
                await _mark_scan_failure_permanent(cid, mid)
                return
            failure_attempts[mid] = attempts
            await _record_scan_failure(cid, mid, attempts)

        async def _note_success(mid: int) -> None:
            """Forget a previously failed message once it was ingested."""
            mid = int(mid)
            if mid in self._permanent_scan_failures.get(cid, set()):
                return
            if mid not in failure_attempts:
                return
            failure_attempts.pop(mid, None)
            await _clear_scan_failure(cid, mid)

        # Helper to process audio messages with bounded semaphore. Returns the
        # number of newly indexed tracks and the IDs that failed to ingest;
        # callers decide whether to retry the slice or record a bad message.
        proc_sem = asyncio.Semaphore(16)
        async def _process_batch_audio(audio_msgs, skip_ids: Optional[Set[int]] = None):
            nonlocal total_indexed
            candidates = [
                m for m in audio_msgs
                if getattr(m, "id", None) not in (skip_ids or set())
            ]
            if not candidates:
                return 0, set()
            async def _proc(m):
                async with proc_sem:
                    return await process_audio_message(m, fetch_chunk=needs_initial_chunk(m))
            results = await asyncio.gather(*[_proc(m) for m in candidates], return_exceptions=True)
            for result in results:
                if isinstance(result, asyncio.CancelledError):
                    raise result
            failed_ids = {
                int(m.id) for m, result in zip(candidates, results)
                if isinstance(result, Exception)
            }
            if failed_ids:
                LOGGER.warning(
                    f"Failed to ingest {len(failed_ids)}/{len(candidates)} audio message(s) "
                    f"for channel {cid}; message id(s) {sorted(failed_ids)} will be retried "
                    "with the slice before being skipped."
                )
            new_count = sum(1 for r in results if isinstance(r, str))
            if new_count:
                async with stats_lock:
                    total_indexed += new_count
            return new_count, failed_ids

        async def _fetch_batch(client: Client, batch_ids: list, bot_name: str, phase: str):
            """Fetch one slice with bounded retries (FloodWait keeps its wait).

            Returns (messages, ok). ``ok`` is False only after all attempts
            failed, so callers never mark a failed slice as scanned. The client
            is marked busy for the whole call so a deferred token reload cannot
            stop it mid-scan; ``finally`` keeps the accounting balanced on
            errors and cancellation.
            """
            workload_id = _scan_client_id(client)
            fetch_owner = _scan_workload_owner(cid, generation)
            if workload_id is not None:
                clients_module.mark_client_busy(workload_id, owner=fetch_owner)
            try:
                attempt = 1
                flood_waits = 0
                while attempt <= MAX_FETCH_ATTEMPTS:
                    try:
                        return await client.get_messages(cid, batch_ids), True
                    except FloodWait as e:
                        flood_waits += 1
                        wait_s = float(e.value or 1) + 1.0
                        LOGGER.warning(
                            f"Bot @{bot_name} FloodWait {e.value}s on {cid} during {phase} "
                            f"({flood_waits}/{MAX_FLOOD_WAITS_PER_BATCH}). Sleeping..."
                        )
                        await asyncio.sleep(wait_s)
                        if flood_waits >= MAX_FLOOD_WAITS_PER_BATCH:
                            break
                    except Exception as e:
                        LOGGER.error(
                            f"Bot @{bot_name} {phase} fetch failed for "
                            f"{batch_ids[0]}-{batch_ids[-1]} (attempt {attempt}/{MAX_FETCH_ATTEMPTS}): {e}"
                        )
                        if attempt < MAX_FETCH_ATTEMPTS:
                            await asyncio.sleep(0.05 * attempt)
                        attempt += 1
                return [], False
            finally:
                if workload_id is not None:
                    clients_module.mark_client_idle(workload_id, owner=fetch_owner)

        # 0. Retry persisted transient failures before moving any watermark.
        # These IDs already sit below the checkpoint (or in an earlier catch-up
        # range), so restoring them must never gate the older contiguous slices.
        due_failures = await _get_due_scan_failures(cid)
        if not self._is_current_scan(cid, generation):
            return
        due_failure_ids: List[int] = []
        for mid, persisted_attempts in due_failures:
            # The persisted count is the budget across process restarts. Never
            # reset it to zero just because this process has not seen the id.
            failure_attempts[mid] = max(failure_attempts.get(mid, 0), persisted_attempts)
            due_failure_ids.append(mid)

        async def _fetch_due_chunk(
            client: Client,
            ids: List[int],
            bot_name: str,
            unresolved: Set[int],
            depth: int = 0,
        ) -> List[Any]:
            """Fetch due ids, subdividing a hard batch failure.

            A single malformed id can make ``get_messages`` fail for every id in
            the batch. Halving failed chunks (up to a bounded depth) isolates
            that id so the healthy records can still be retried and cleared.
            """
            messages, ok = await _fetch_batch(client, ids, bot_name, "deferred retry")
            if ok:
                return list(messages) if isinstance(messages, list) else [messages]
            if len(ids) == 1 or depth >= MAX_FETCH_SPLIT_DEPTH:
                unresolved.update(ids)
                return []
            middle = len(ids) // 2
            left = await _fetch_due_chunk(
                client, ids[:middle], bot_name, unresolved, depth + 1
            )
            right = await _fetch_due_chunk(
                client, ids[middle:], bot_name, unresolved, depth + 1
            )
            return left + right

        async def _retry_due_failures() -> None:
            if not due_failure_ids:
                return
            for offset in range(0, len(due_failure_ids), SCAN_BATCH_SIZE):
                if not self._is_current_scan(cid, generation):
                    return
                unresolved = set(due_failure_ids[offset:offset + SCAN_BATCH_SIZE])
                messages: List[Any] = []
                for b_idx, client in enumerate(bots):
                    b_name = getattr(getattr(client, "me", None), "username", f"bot_{b_idx}")
                    chunk_unresolved: Set[int] = set()
                    fetched = await _fetch_due_chunk(
                        client, sorted(unresolved), b_name, chunk_unresolved
                    )
                    if not self._is_current_scan(cid, generation):
                        return
                    messages.extend(fetched)
                    unresolved = chunk_unresolved
                    if not unresolved:
                        break
                if not messages:
                    # Leave failed records untouched: they stay due for the
                    # next scan instead of being mistaken for healthy slices.
                    continue
                if not isinstance(messages, list):
                    messages = [messages]
                audio_msgs = [
                    m for m in messages
                    if m and not m.empty and (getattr(m, "audio", None) or getattr(m, "document", None))
                ]
                # A message that is gone (empty placeholder) or no longer audio
                # needs no retry: clear its persisted failure record.
                returned_ids = {int(m.id) for m in messages if m and getattr(m, "id", None)}
                empty_ids = {
                    int(m.id) for m in messages
                    if m and getattr(m, "empty", False) and getattr(m, "id", None)
                }
                non_audio_ids = (returned_ids | empty_ids) - {int(m.id) for m in audio_msgs}
                for mid in sorted(non_audio_ids):
                    if mid in failure_attempts:
                        await _note_success(mid)
                if not audio_msgs:
                    continue
                _, bad_ids = await _process_batch_audio(audio_msgs, skip_ids=deferred_failures)
                if not self._is_current_scan(cid, generation):
                    return
                # Only messages actually attempted count as successes; skipped
                # (deferred) IDs must keep their persisted failure record.
                processed_ids = {
                    int(m.id) for m in audio_msgs if int(m.id) not in deferred_failures
                }
                succeeded_ids = processed_ids - bad_ids
                for mid in sorted(succeeded_ids):
                    if mid in failure_attempts:
                        await _note_success(mid)
                for mid in sorted(bad_ids):
                    await _note_failure(mid)
                if not self._is_current_scan(cid, generation):
                    return

        await _retry_due_failures()

        # 1. Upward catch-up pass across all bots: if new messages arrived since previous latest_msg_id
        safe_latest_id = latest_id
        if resume and prev_latest_id > 0 and latest_id > prev_latest_id:
            LOGGER.info(f"Multi-bot catch-up scan for channel {cid}: scanning new messages {prev_latest_id + 1} to {latest_id}")
            up_current = prev_latest_id + 1
            up_failed: Dict[int, int] = {}   # slice lower bound -> failed attempts
            up_retrying: Set[int] = set()
            up_lock = asyncio.Lock()

            async def _up_worker(b_idx: int, client: Client):
                nonlocal up_current, total_scanned
                b_name = getattr(getattr(client, "me", None), "username", f"bot_{b_idx}")
                while not self._stop_flags.get(cid, False):
                    if cid in self._pause_flags:
                        await self._pause_flags[cid].wait()
                    # A wake can be caused by a cancel or a newer scan taking
                    # over. Recheck before taking any new work.
                    if self._stop_flags.get(cid, False) or not self._is_current_scan(cid, generation):
                        break
                    if not getattr(client, "is_connected", True):
                        LOGGER.warning(f"Bot @{b_name} disconnected during {cid} catch-up; stopping this worker.")
                        break

                    async with up_lock:
                        if self._stop_flags.get(cid, False) or not self._is_current_scan(cid, generation):
                            break
                        retry_candidates = [
                            lower for lower, attempts in up_failed.items()
                            if lower not in up_retrying and attempts < MAX_FETCH_ATTEMPTS
                        ]
                        if retry_candidates:
                            lower = min(retry_candidates)
                            end = min(latest_id, lower + SCAN_BATCH_SIZE - 1)
                            up_retrying.add(lower)
                        elif up_current > latest_id:
                            break
                        else:
                            lower = up_current
                            end = min(latest_id, lower + SCAN_BATCH_SIZE - 1)
                            up_current = end + 1
                        batch_ids = list(range(lower, end + 1))

                    msgs, ok = await _fetch_batch(client, batch_ids, b_name, "catch-up")

                    if not isinstance(msgs, list):
                        msgs = [msgs]
                    audio_msgs = [
                        m for m in msgs
                        if m and not m.empty and (getattr(m, "audio", None) or getattr(m, "document", None))
                    ]
                    # Ingest failures are retried with the slice; after the
                    # retry budget the offending message is recorded in MongoDB
                    # and skipped here so healthy messages in this and later
                    # slices still advance the checkpoint. A later scan retries
                    # it once its backoff expires. Whole-slice fetch failures
                    # are never skipped and keep their range above the
                    # checkpoint.
                    bad_ids: Set[int] = set()
                    if audio_msgs:
                        _, bad_ids = await _process_batch_audio(audio_msgs, skip_ids=deferred_failures)

                    newly_failed: Set[int] = set()
                    async with up_lock:
                        up_retrying.discard(lower)
                        attempts = up_failed.get(lower, 0) + 1
                        if not ok:
                            up_failed[lower] = attempts
                        elif bad_ids and attempts < MAX_FETCH_ATTEMPTS:
                            up_failed[lower] = attempts
                        else:
                            if bad_ids:
                                newly_failed.update(bad_ids)
                                LOGGER.warning(
                                    f"Catch-up range {lower}-{end} for {cid} has failing "
                                    f"audio message id(s) {sorted(bad_ids)}; persisting them "
                                    "for a later retry and advancing the checkpoint."
                                )
                            up_failed.pop(lower, None)

                    # Skipped (deferred) IDs must not clear their record.
                    processed_ids = {
                        int(m.id) for m in audio_msgs if int(m.id) not in deferred_failures
                    }
                    succeeded_ids = processed_ids - bad_ids
                    for mid in sorted(succeeded_ids):
                        if mid in failure_attempts:
                            await _note_success(mid)
                    # A gone message no longer needs a retry, even when the
                    # placeholder arrived outside the deferred-retry phase.
                    for m in msgs:
                        if m and getattr(m, "empty", False) and getattr(m, "id", None):
                            mid = int(m.id)
                            if mid in failure_attempts:
                                await _note_success(mid)
                    for mid in sorted(newly_failed):
                        await _note_failure(mid)

                    async with stats_lock:
                        total_scanned += len(batch_ids)

                    if not self._is_current_scan(cid, generation):
                        break
                    await asyncio.sleep(0.02)

            await self._await_scan_tasks(
                [asyncio.create_task(_up_worker(idx, client))
                 for idx, client in enumerate(bots)]
            )
            if up_failed:
                LOGGER.warning(f"Catch-up scan for {cid} left unretried ranges: {sorted(up_failed)}")
                # Persist only up to the message just below the lowest failed
                # range, so the next resume starts again at that range.
                failed_lower = min(up_failed)
                safe_latest_id = max(prev_latest_id, min(latest_id, failed_lower - 1))

        # Persist the catch-up watermark only after the whole catch-up range
        # (up to safe_latest_id) has been fetched and ingested successfully.
        await self._write_generation_safe(
            cid, generation, {"latest_msg_id": safe_latest_id}
        )
        if not self._is_current_scan(cid, generation):
            return

        # 2. Downward main scan pass across all bots
        start_id = last_scanned_id if (last_scanned_id and last_scanned_id > 0) else latest_id
        next_id = start_id
        lowest_scanned_id = start_id
        contiguous_lowest_id = start_id
        completed_slices: Set[int] = set()
        failed_slices: Dict[int, int] = {}   # slice lower bound -> failed attempts
        failed_slice_uppers: Dict[int, int] = {}   # slice lower bound -> original upper bound
        retrying_slices: Set[int] = set()    # slices currently being retried
        # The first slice ends at start_id itself; every later slice ends one
        # ID below the previous slice's lower bound.
        watermark_advanced = False
        empty_streak = 0
        slice_lock = asyncio.Lock()
        last_persisted_scanned = 0

        init_pct = round(((latest_id - start_id) / max(1, latest_id)) * 100, 1)
        self._update_progress(
            cid,
            status="scanning",
            current_id=start_id,
            latest_id=latest_id,
            percent=min(100.0, max(0.0, init_pct)),
            tracks_indexed=total_indexed,
            scanned_count=total_scanned,
            active_bots=len(bots),
        )

        async def _down_worker(b_idx: int, client: Client):
            nonlocal next_id, lowest_scanned_id, contiguous_lowest_id, empty_streak
            nonlocal total_scanned, last_persisted_scanned, watermark_advanced
            b_name = getattr(getattr(client, "me", None), "username", f"bot_{b_idx}")

            while not self._stop_flags.get(cid, False):
                if cid in self._pause_flags:
                    await self._pause_flags[cid].wait()
                # The pause event is also set by cancel/generation changes;
                # never take a new slice for a superseded scan.
                if self._stop_flags.get(cid, False) or not self._is_current_scan(cid, generation):
                    break
                if not getattr(client, "is_connected", True):
                    LOGGER.warning(f"Bot @{b_name} disconnected during {cid} scan; stopping this worker.")
                    break

                async with slice_lock:
                    if self._stop_flags.get(cid, False) or not self._is_current_scan(cid, generation):
                        break
                    if not getattr(client, "is_connected", True):
                        LOGGER.warning(f"Bot @{b_name} disconnected during {cid} catch-up; stopping this worker.")
                        break
                    retry_candidates = [
                        lower for lower, attempts in failed_slices.items()
                        if lower not in retrying_slices and attempts < MAX_FETCH_ATTEMPTS
                    ]
                    if retry_candidates:
                        # Failed ranges are retried before taking new work and
                        # never become part of the contiguous checkpoint.
                        lower = min(retry_candidates)
                        upper = failed_slice_uppers.get(lower, min(start_id, lower + SCAN_BATCH_SIZE - 1))
                        retrying_slices.add(lower)
                    elif next_id <= 0 or empty_streak >= MAX_EMPTY_BATCHES:
                        break
                    else:
                        upper = next_id
                        lower = max(1, upper - SCAN_BATCH_SIZE + 1)
                        failed_slice_uppers[lower] = upper
                        next_id = lower - 1
                    batch_ids = list(range(lower, upper + 1))
                    batch_ids.reverse()

                messages, ok = await _fetch_batch(client, batch_ids, b_name, "downward scan")

                if not isinstance(messages, list):
                    messages = [messages]
                valid_messages = [m for m in messages if m and not m.empty]

                audio_msgs = [
                    m for m in valid_messages
                    if getattr(m, "audio", None) or getattr(m, "document", None)
                ]
                # Ingest failures are retried with the slice first. After the
                # retry budget the offending message is persisted with a
                # backoff and skipped here, so one bad audio cannot keep the
                # checkpoint above healthy older slices. Fetch failures stay
                # fully retryable.
                bad_ids: Set[int] = set()
                if audio_msgs:
                    _, bad_ids = await _process_batch_audio(audio_msgs, skip_ids=deferred_failures)

                newly_failed: Set[int] = set()
                async with slice_lock:
                    retrying_slices.discard(lower)
                    attempts = failed_slices.get(lower, 0) + 1
                    if not ok:
                        # A fetch failure says nothing about any single
                        # message: retry the whole slice, never skip it.
                        failed_slices[lower] = attempts
                    elif bad_ids and attempts < MAX_FETCH_ATTEMPTS:
                        failed_slices[lower] = attempts
                    else:
                        if bad_ids:
                            newly_failed.update(bad_ids)
                            LOGGER.warning(
                                f"Range {lower}-{upper} for {cid} has failing audio message "
                                f"id(s) {sorted(bad_ids)}; persisting them for a later retry "
                                "and advancing the checkpoint past this range."
                            )
                        completed_slices.add(lower)
                        failed_slices.pop(lower, None)
                        failed_slice_uppers.pop(lower, None)
                        # Slices cover [upper - SCAN_BATCH_SIZE + 1, upper].
                        # The first slice ends at start_id, but every later
                        # slice ends one ID below the previous lower bound,
                        # so the expected lower is W - SCAN_BATCH_SIZE after
                        # the first advance (not W - SCAN_BATCH_SIZE + 1).
                        while contiguous_lowest_id > 1:
                            step_back = 1 if watermark_advanced else 0
                            cand_lower = max(
                                1, contiguous_lowest_id - SCAN_BATCH_SIZE + 1 - step_back
                            )
                            if cand_lower in completed_slices:
                                contiguous_lowest_id = cand_lower
                                watermark_advanced = True
                            else:
                                break

                # Only messages actually attempted count as successes; skipped
                # (deferred) IDs must keep their persisted failure record.
                processed_ids = {
                    int(m.id) for m in audio_msgs if int(m.id) not in deferred_failures
                }
                succeeded_ids = processed_ids - bad_ids
                for mid in sorted(succeeded_ids):
                    if mid in failure_attempts:
                        await _note_success(mid)
                # Empty placeholders mean the failed message is gone: stop
                # retrying it instead of leaving the record permanently due.
                for m in messages:
                    if m and getattr(m, "empty", False) and getattr(m, "id", None):
                        mid = int(m.id)
                        if mid in failure_attempts:
                            await _note_success(mid)
                for mid in sorted(newly_failed):
                    await _note_failure(mid)

                # Keep the critical sections short: no audio processing and no
                # MongoDB writes while holding stats_lock.
                async with stats_lock:
                    total_scanned += len(batch_ids)
                    lowest_scanned_id = contiguous_lowest_id
                    if ok:
                        if not valid_messages:
                            empty_streak += 1
                        else:
                            empty_streak = 0

                    pct = round(((latest_id - lowest_scanned_id) / max(1, latest_id)) * 100, 1)
                    clamped_pct = min(100.0, max(0.0, pct))
                    if self._is_current_scan(cid, generation):
                        self._update_progress(
                            cid,
                            current_id=lowest_scanned_id,
                            percent=clamped_pct,
                            tracks_indexed=total_indexed,
                            scanned_count=total_scanned,
                            active_bots=len(bots),
                        )
                    should_persist = (
                        total_scanned - last_persisted_scanned >= 1000
                        or lowest_scanned_id <= 1
                    )
                    checkpoint_id = lowest_scanned_id
                    if should_persist:
                        last_persisted_scanned = total_scanned

                # Periodically persist checkpoint to MongoDB (outside the lock)
                if should_persist:
                    try:
                        await self._write_generation_safe(cid, generation, {
                            "last_scanned_id": checkpoint_id,
                            "scan_percent": clamped_pct,
                        })
                    except Exception as cp_err:
                        LOGGER.warning(f"Transient checkpoint write failure for channel {cid}: {cp_err}")
                # A cancel/resume can arrive while the checkpoint write is in
                # flight; do not continue scanning under a stale generation.
                if not self._is_current_scan(cid, generation):
                    break
                # Yield cooperatively
                await asyncio.sleep(0.02)

            if failed_slices:
                LOGGER.warning(f"Scan for {cid} stopped with unretried ranges: {sorted(failed_slices)}")

        try:
            LOGGER.info(f"Launching {len(bots)} parallel bot scanner workers for channel {cid}...")
            worker_tasks = [
                asyncio.create_task(_down_worker(idx, client))
                for idx, client in enumerate(bots)
            ]
            # Any worker error cancels its siblings and is surfaced once; a
            # CancelledError keeps its special semantics in the handler below.
            await self._await_scan_tasks(worker_tasks)

            if not self._is_current_scan(cid, generation):
                return
            # Finished
            status = "completed" if lowest_scanned_id <= 1 else "stopped"
            self._update_progress(cid, status=status)
            progress = self._progress.get(cid, {})
            final_pct = 100.0 if lowest_scanned_id <= 1 else progress.get("percent", 0.0)
            if not self._is_current_scan(cid, generation):
                return
            # Let earlier pause/resume/cancel writes finish first so the final
            # status cannot be overwritten by a stale fire-and-forget task.
            await self._flush_channel_updates(cid)
            if not self._is_current_scan(cid, generation):
                return
            await self._write_generation_safe(cid, generation, {
                "scan_status": status,
                "last_scanned_id": lowest_scanned_id,
                "scan_percent": final_pct,
            })
            if not self._is_current_scan(cid, generation):
                return
            LOGGER.info(f"Multi-bot scan finished for channel {cid}! Status: {status}. Total newly indexed: {total_indexed}, Total inspected: {total_scanned}")
            if status == "completed":
                self._auto_resume_channels.discard(cid)
                self._auto_resume_stalls.pop(cid, None)
            elif status == "stopped":
                self._schedule_auto_resume(cid, lowest_scanned_id)

        except asyncio.CancelledError:
            LOGGER.info(f"Multi-bot scan task cancelled for channel {cid}.")
            if self._is_current_scan(cid, generation):
                self._update_progress(cid, status="cancelled")
                try:
                    await self._flush_channel_updates(cid)
                    if not self._is_current_scan(cid, generation):
                        return
                    await self._write_generation_safe(
                        cid, generation,
                        {"scan_status": "cancelled", "last_scanned_id": lowest_scanned_id},
                    )
                except Exception as e:
                    LOGGER.warning(f"Could not persist cancellation for channel {cid}: {e}")
        except Exception as e:
            LOGGER.error(f"Unhandled error in multi-bot scan worker for {cid}: {e}", exc_info=True)
            if self._is_current_scan(cid, generation):
                self._update_progress(cid, status="error")
                try:
                    await self._flush_channel_updates(cid)
                    if not self._is_current_scan(cid, generation):
                        return
                    await self._write_generation_safe(
                        cid, generation,
                        {"scan_status": "error", "last_scanned_id": lowest_scanned_id},
                    )
                except Exception as db_exc:
                    LOGGER.warning(f"Could not persist error status for channel {cid}: {db_exc}")
                self._schedule_auto_resume(cid, lowest_scanned_id)
        finally:
            # A cancelled worker must not remove a newer scan's task entry.
            if self._tasks.get(cid) is asyncio.current_task():
                self._tasks.pop(cid, None)


# Global singleton scan manager
scan_manager = ChannelScanManager()


# Backward-compatible function for triggers
async def scan_channel(channel_id: int):
    return await scan_manager.start_scan(channel_id, resume=True)


def register_channel_listeners():
    """Live listener for newly incoming or forwarded songs in all active channels."""

    @StreamBot.on_message((filters.channel | filters.group | filters.private) & (filters.audio | filters.document), group=-1)
    async def _on_new_track(_, message: Message):
        chat = message.chat
        if chat is None or chat.id is None:
            return
        chat_id = int(chat.id)
        active_ids = await get_active_channel_ids()
        if chat_id in active_ids:
            await process_audio_message(message, fetch_chunk=needs_initial_chunk(message))

    LOGGER.info("Dynamic channel live listener registered.")

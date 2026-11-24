import asyncio
import time
from typing import Any, Dict, Optional, Set
from pyrogram import Client, filters
from pyrogram.errors import FloodWait
from pyrogram.types import Message

from Backend.config import Config
from Backend.database.db import MusicDB
from Backend.logger import LOGGER
from Backend.metadata.tags import extract_metadata_from_message
from Backend.telegram import bot as bot_module
from Backend.telegram.bot import StreamBot

SCAN_BATCH_SIZE = 200
MAX_EMPTY_BATCHES = 40
# Bounded retries for a single failed message range; a range that keeps failing
# is left out of completed_slices so the persisted checkpoint never skips it.
MAX_FETCH_ATTEMPTS = 3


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

_channel_cache: Dict[str, Any] = {"timestamp": 0.0, "channel_ids": set()}


def invalidate_channel_cache():
    """Force cache expiration for active channel IDs."""
    _channel_cache["timestamp"] = 0.0
    _channel_cache["channel_ids"] = set()


async def get_active_channel_ids() -> Set[int]:
    """Cache active channel IDs with 60-second TTL to avoid hitting MongoDB on every message."""
    now = time.time()
    if now - _channel_cache["timestamp"] < 60.0 and _channel_cache["channel_ids"]:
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
    try:
        raw_chunk: Optional[bytes] = None
        # init_bot() assigns the streamer to the client; fall back to the
        # module-level alias so both import styles keep working.
        chunk_streamer = getattr(StreamBot, "streamer", None) or bot_module.streamer
        chat = message.chat
        # Only fetch raw chunk if explicitly asked (e.g. for non-audio document files without extension)
        if fetch_chunk and chunk_streamer and chat is not None and chat.id is not None:
            try:
                raw_chunk = await chunk_streamer.get_initial_chunk(
                    int(chat.id), message.id, size=65536
                )
            except Exception as e:
                LOGGER.debug(f"Could not fetch initial chunk for {chat.id}/{message.id}: {e}")

        # Extract native Telegram audio metadata (fast, zero network overhead)
        data = extract_metadata_from_message(message, raw_chunk=raw_chunk)
        if not data:
            return None
        track_id = await MusicDB.upsert_track(data)
        return track_id
    except Exception as e:
        LOGGER.error(f"Error processing message {message.id} in chat {chat.id if chat else 'unknown'}: {e}")
        return None


async def probe_last_message_id(client: Client, chat_id: int) -> Optional[int]:
    """Determine highest message ID in channel without requiring write permissions."""
    try:
        async for msg in client.get_chat_history(chat_id, limit=1):
            if msg and msg.id:
                return msg.id
    except Exception as e:
        LOGGER.debug(f"get_chat_history probe failed for {chat_id}: {e}")

    # Fallback to probe message send & delete if permissions allow
    try:
        msg = await client.send_message(chat_id, "🔍 Indexing library...")
        last_id = msg.id
        await client.delete_messages(chat_id, last_id)
        return last_id
    except Exception as e:
        LOGGER.warning(f"Could not probe last message ID in {chat_id} (will fallback): {e}")
        return None


class ChannelScanManager:
    """Manages background channel scans with resume, pause, cancel, and live progress."""

    def __init__(self) -> None:
        self._tasks: Dict[int, asyncio.Task] = {}
        self._pause_flags: Dict[int, asyncio.Event] = {}
        self._stop_flags: Dict[int, bool] = {}
        self._progress: Dict[int, Dict[str, Any]] = {}
        # Status writes scheduled from sync methods (pause/resume/cancel) are
        # tracked so they can be awaited before a worker's final status write.
        self._channel_db_tasks: Dict[int, Set[asyncio.Task]] = {}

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

    def _schedule_channel_update(self, channel_id: int, fields: Dict[str, Any]) -> None:
        cid = int(channel_id)
        task = asyncio.create_task(MusicDB.update_channel(cid, dict(fields)))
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

    async def start_scan(self, channel_id: int, resume: bool = True) -> Dict[str, Any]:
        cid = int(channel_id)
        if cid in self._tasks and not self._tasks[cid].done():
            return {"status": "already_running", "channel_id": cid}

        self._stop_flags[cid] = False
        pause_event = asyncio.Event()
        pause_event.set()  # Not paused
        self._pause_flags[cid] = pause_event

        task = asyncio.create_task(self._scan_worker(cid, resume))
        self._tasks[cid] = task
        return {"status": "started", "channel_id": cid}

    def pause_scan(self, channel_id: int) -> bool:
        cid = int(channel_id)
        if cid in self._pause_flags:
            self._pause_flags[cid].clear()
            self._update_progress(cid, status="paused")
            self._schedule_channel_update(cid, {"scan_status": "paused"})
            LOGGER.info(f"Scan paused for channel {cid}.")
            return True
        return False

    def resume_scan(self, channel_id: int) -> bool:
        cid = int(channel_id)
        if cid in self._pause_flags:
            self._pause_flags[cid].set()
            self._update_progress(cid, status="scanning")
            self._schedule_channel_update(cid, {"scan_status": "scanning"})
            LOGGER.info(f"Scan resumed for channel {cid}.")
            return True
        return False

    def cancel_scan(self, channel_id: int) -> bool:
        cid = int(channel_id)
        self._stop_flags[cid] = True
        if cid in self._pause_flags:
            self._pause_flags[cid].set()  # Unblock if paused so task can exit
        if cid in self._tasks:
            self._tasks[cid].cancel()
            self._tasks.pop(cid, None)
        self._update_progress(cid, status="cancelled")
        self._schedule_channel_update(cid, {"scan_status": "cancelled"})
        LOGGER.info(f"Scan cancelled for channel {cid}.")
        return True

    def reset_channel_progress(self, channel_id: int):
        cid = int(channel_id)
        self.cancel_scan(cid)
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
        self._progress.clear()

    async def _scan_worker(self, channel_id: int, resume: bool):
        cid = int(channel_id)
        bots = get_scan_clients()
        LOGGER.info(f"Scan worker starting for channel: {cid} (resume={resume}) with {len(bots)} active bot(s)...")
        await MusicDB.update_channel(cid, {"scan_status": "scanning"})

        channel_doc = await MusicDB.get_channel(cid)
        last_scanned_id = (channel_doc or {}).get("last_scanned_id", 0) if resume else 0
        prev_latest_id = (channel_doc or {}).get("latest_msg_id", 0)

        # Determine upper message bound using primary or first bot
        latest_id = await probe_last_message_id(bots[0], cid)
        if not latest_id:
            latest_id = prev_latest_id or 5000

        await MusicDB.update_channel(cid, {"latest_msg_id": latest_id})

        total_indexed = 0
        total_scanned = 0
        stats_lock = asyncio.Lock()

        # Helper to process audio messages with bounded semaphore
        proc_sem = asyncio.Semaphore(16)
        async def _process_batch_audio(audio_msgs):
            nonlocal total_indexed
            async def _proc(m):
                async with proc_sem:
                    return await process_audio_message(m)
            results = await asyncio.gather(*[_proc(m) for m in audio_msgs], return_exceptions=True)
            new_count = sum(1 for r in results if isinstance(r, str))
            if new_count:
                async with stats_lock:
                    total_indexed += new_count
            return new_count

        async def _fetch_batch(client: Client, batch_ids: list, bot_name: str, phase: str):
            """Fetch one slice with bounded retries (FloodWait keeps its wait).

            Returns (messages, ok). ``ok`` is False only after all attempts
            failed, so callers never mark a failed slice as scanned.
            """
            for attempt in range(1, MAX_FETCH_ATTEMPTS + 1):
                try:
                    return await client.get_messages(cid, batch_ids), True
                except FloodWait as e:
                    LOGGER.warning(
                        f"Bot @{bot_name} FloodWait {e.value}s on {cid} during {phase}. Sleeping..."
                    )
                    await asyncio.sleep(e.value)
                except Exception as e:
                    LOGGER.error(
                        f"Bot @{bot_name} {phase} fetch failed for "
                        f"{batch_ids[0]}-{batch_ids[-1]} (attempt {attempt}/{MAX_FETCH_ATTEMPTS}): {e}"
                    )
            return [], False

        # 1. Upward catch-up pass across all bots: if new messages arrived since previous latest_msg_id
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

                    async with up_lock:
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

                    async with up_lock:
                        up_retrying.discard(lower)
                        if ok:
                            up_failed.pop(lower, None)
                        else:
                            up_failed[lower] = up_failed.get(lower, 0) + 1

                    if not isinstance(msgs, list):
                        msgs = [msgs]
                    audio_msgs = [
                        m for m in msgs
                        if m and not m.empty and (getattr(m, "audio", None) or getattr(m, "document", None))
                    ]
                    if audio_msgs:
                        await _process_batch_audio(audio_msgs)

                    async with stats_lock:
                        total_scanned += len(batch_ids)

                    await asyncio.sleep(0.02)

            await asyncio.gather(*[_up_worker(idx, client) for idx, client in enumerate(bots)])
            if up_failed:
                LOGGER.warning(f"Catch-up scan for {cid} left unretried ranges: {sorted(up_failed)}")

        # 2. Downward main scan pass across all bots
        start_id = last_scanned_id if (last_scanned_id and last_scanned_id > 0) else latest_id
        next_id = start_id
        lowest_scanned_id = start_id
        contiguous_lowest_id = start_id
        completed_slices: Set[int] = set()
        failed_slices: Dict[int, int] = {}   # slice lower bound -> failed attempts
        retrying_slices: Set[int] = set()    # slices currently being retried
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
            nonlocal total_scanned, last_persisted_scanned
            b_name = getattr(getattr(client, "me", None), "username", f"bot_{b_idx}")

            while not self._stop_flags.get(cid, False):
                if cid in self._pause_flags:
                    await self._pause_flags[cid].wait()

                async with slice_lock:
                    retry_candidates = [
                        lower for lower, attempts in failed_slices.items()
                        if lower not in retrying_slices and attempts < MAX_FETCH_ATTEMPTS
                    ]
                    if retry_candidates:
                        # Failed ranges are retried before taking new work and
                        # never become part of the contiguous checkpoint.
                        lower = min(retry_candidates)
                        upper = min(start_id, lower + SCAN_BATCH_SIZE - 1)
                        retrying_slices.add(lower)
                    elif (next_id <= 0 or empty_streak >= MAX_EMPTY_BATCHES
                          or (next_id <= 100 and empty_streak >= 5)):
                        break
                    else:
                        upper = next_id
                        lower = max(1, upper - SCAN_BATCH_SIZE + 1)
                        next_id = lower - 1
                    batch_ids = list(range(lower, upper + 1))
                    batch_ids.reverse()

                messages, ok = await _fetch_batch(client, batch_ids, b_name, "downward scan")

                async with slice_lock:
                    retrying_slices.discard(lower)
                    if ok:
                        completed_slices.add(lower)
                        failed_slices.pop(lower, None)
                        # Advance contiguous low-watermark only across successful slices
                        while contiguous_lowest_id > 1:
                            cand_lower = max(1, contiguous_lowest_id - SCAN_BATCH_SIZE + 1)
                            if cand_lower in completed_slices:
                                contiguous_lowest_id = cand_lower
                            else:
                                break
                    else:
                        failed_slices[lower] = failed_slices.get(lower, 0) + 1

                if not isinstance(messages, list):
                    messages = [messages]
                valid_messages = [m for m in messages if m and not m.empty]

                audio_msgs = [
                    m for m in valid_messages
                    if getattr(m, "audio", None) or getattr(m, "document", None)
                ]
                if audio_msgs:
                    await _process_batch_audio(audio_msgs)

                # Keep the critical sections short: no audio processing and no
                # MongoDB writes while holding stats_lock.
                async with stats_lock:
                    total_scanned += len(batch_ids)
                    lowest_scanned_id = contiguous_lowest_id
                    if not valid_messages:
                        empty_streak += 1
                    else:
                        empty_streak = 0

                    pct = round(((latest_id - lowest_scanned_id) / max(1, latest_id)) * 100, 1)
                    clamped_pct = min(100.0, max(0.0, pct))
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
                    await MusicDB.update_channel(cid, {
                        "last_scanned_id": checkpoint_id,
                        "scan_percent": clamped_pct,
                    })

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
            await asyncio.gather(*worker_tasks)

            # Finished
            status = "completed" if lowest_scanned_id <= 1 else "stopped"
            self._update_progress(cid, status=status)
            progress = self._progress.get(cid, {})
            final_pct = 100.0 if lowest_scanned_id <= 1 else progress.get("percent", 0.0)
            # Let earlier pause/resume/cancel writes finish first so the final
            # status cannot be overwritten by a stale fire-and-forget task.
            await self._flush_channel_updates(cid)
            await MusicDB.update_channel(cid, {
                "scan_status": status,
                "last_scanned_id": lowest_scanned_id,
                "scan_percent": final_pct,
            })
            LOGGER.info(f"Multi-bot scan finished for channel {cid}! Status: {status}. Total newly indexed: {total_indexed}, Total inspected: {total_scanned}")

        except asyncio.CancelledError:
            LOGGER.info(f"Multi-bot scan task cancelled for channel {cid}.")
            self._update_progress(cid, status="cancelled")
            try:
                await self._flush_channel_updates(cid)
                await MusicDB.update_channel(cid, {"scan_status": "cancelled", "last_scanned_id": lowest_scanned_id})
            except Exception as e:
                LOGGER.warning(f"Could not persist cancellation for channel {cid}: {e}")
        except Exception as e:
            LOGGER.error(f"Unhandled error in multi-bot scan worker for {cid}: {e}", exc_info=True)
            self._update_progress(cid, status="error")
            try:
                await self._flush_channel_updates(cid)
                await MusicDB.update_channel(cid, {"scan_status": "error", "last_scanned_id": lowest_scanned_id})
            except Exception as db_exc:
                LOGGER.warning(f"Could not persist error status for channel {cid}: {db_exc}")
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
            await process_audio_message(message)

    LOGGER.info("Dynamic channel live listener registered.")

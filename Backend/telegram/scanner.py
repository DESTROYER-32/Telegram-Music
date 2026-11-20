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
from Backend.telegram.bot import StreamBot

SCAN_BATCH_SIZE = 200
MAX_EMPTY_BATCHES = 40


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
        # Only fetch raw chunk if explicitly asked (e.g. for non-audio document files without extension)
        if fetch_chunk and hasattr(StreamBot, "streamer") and StreamBot.streamer:
            try:
                raw_chunk = await StreamBot.streamer.get_initial_chunk(
                    message.chat.id, message.id, size=65536
                )
            except Exception as e:
                LOGGER.debug(f"Could not fetch initial chunk for {message.chat.id}/{message.id}: {e}")

        # Extract native Telegram audio metadata (fast, zero network overhead)
        data = extract_metadata_from_message(message, raw_chunk=raw_chunk)
        if not data:
            return None
        track_id = await MusicDB.upsert_track(data)
        return track_id
    except Exception as e:
        LOGGER.error(f"Error processing message {message.id} in chat {message.chat.id}: {e}")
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

    def __init__(self):
        self._tasks: Dict[int, asyncio.Task] = {}
        self._pause_flags: Dict[int, asyncio.Event] = {}
        self._stop_flags: Dict[int, bool] = {}
        self._progress: Dict[int, Dict[str, Any]] = {}

    def get_progress(self, channel_id: int) -> Dict[str, Any]:
        cid = int(channel_id)
        return self._progress.get(cid, {
            "channel_id": cid,
            "status": "idle",
            "current_id": 0,
            "latest_id": 0,
            "percent": 0.0,
            "tracks_indexed": 0,
            "scanned_count": 0,
            "active_bots": len(get_scan_clients()),
        })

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
            if cid in self._progress:
                self._progress[cid]["status"] = "paused"
            asyncio.create_task(MusicDB.update_channel(cid, {"scan_status": "paused"}))
            LOGGER.info(f"Scan paused for channel {cid}.")
            return True
        return False

    def resume_scan(self, channel_id: int) -> bool:
        cid = int(channel_id)
        if cid in self._pause_flags:
            self._pause_flags[cid].set()
            if cid in self._progress:
                self._progress[cid]["status"] = "scanning"
            asyncio.create_task(MusicDB.update_channel(cid, {"scan_status": "scanning"}))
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
        if cid in self._progress:
            self._progress[cid]["status"] = "cancelled"
        asyncio.create_task(MusicDB.update_channel(cid, {"scan_status": "cancelled"}))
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

        # 1. Upward catch-up pass across all bots: if new messages arrived since previous latest_msg_id
        if resume and prev_latest_id > 0 and latest_id > prev_latest_id:
            LOGGER.info(f"Multi-bot catch-up scan for channel {cid}: scanning new messages {prev_latest_id + 1} to {latest_id}")
            up_current = prev_latest_id + 1
            up_lock = asyncio.Lock()

            async def _up_worker(b_idx: int, client: Client):
                nonlocal up_current, total_scanned
                b_name = getattr(getattr(client, "me", None), "username", f"bot_{b_idx}")
                while not self._stop_flags.get(cid, False):
                    if cid in self._pause_flags:
                        await self._pause_flags[cid].wait()

                    async with up_lock:
                        if up_current > latest_id:
                            break
                        start = up_current
                        end = min(latest_id, start + SCAN_BATCH_SIZE - 1)
                        up_current = end + 1
                        batch_ids = list(range(start, end + 1))

                    try:
                        msgs = await client.get_messages(cid, batch_ids)
                    except FloodWait as e:
                        LOGGER.warning(f"Bot @{b_name} FloodWait {e.value}s during catch-up scan on {cid}. Sleeping...")
                        await asyncio.sleep(e.value)
                        try:
                            msgs = await client.get_messages(cid, batch_ids)
                        except Exception as ex:
                            LOGGER.error(f"Bot @{b_name} catch-up retry failed for {start}-{end}: {ex}")
                            msgs = []
                    except Exception as e:
                        LOGGER.error(f"Bot @{b_name} catch-up batch failed for {start}-{end}: {e}")
                        msgs = []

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

        # 2. Downward main scan pass across all bots
        start_id = last_scanned_id if (last_scanned_id and last_scanned_id > 0) else latest_id
        next_id = start_id
        lowest_scanned_id = start_id
        contiguous_lowest_id = start_id
        completed_slices = set()
        in_flight_slices = set()
        empty_streak = 0
        slice_lock = asyncio.Lock()
        last_persisted_scanned = 0

        init_pct = round(((latest_id - start_id) / max(1, latest_id)) * 100, 1)
        self._progress[cid] = {
            "channel_id": cid,
            "status": "scanning",
            "current_id": start_id,
            "latest_id": latest_id,
            "percent": min(100.0, max(0.0, init_pct)),
            "tracks_indexed": total_indexed,
            "scanned_count": total_scanned,
            "active_bots": len(bots),
        }

        async def _down_worker(b_idx: int, client: Client):
            nonlocal next_id, lowest_scanned_id, contiguous_lowest_id, empty_streak, total_scanned, last_persisted_scanned
            b_name = getattr(getattr(client, "me", None), "username", f"bot_{b_idx}")

            while not self._stop_flags.get(cid, False):
                if cid in self._pause_flags:
                    await self._pause_flags[cid].wait()

                if empty_streak >= MAX_EMPTY_BATCHES or (next_id <= 100 and empty_streak >= 5):
                    break

                async with slice_lock:
                    if next_id <= 0:
                        break
                    upper = next_id
                    lower = max(1, upper - SCAN_BATCH_SIZE + 1)
                    next_id = lower - 1
                    in_flight_slices.add(lower)
                    batch_ids = list(range(lower, upper + 1))
                    batch_ids.reverse()

                messages = []
                try:
                    messages = await client.get_messages(cid, batch_ids)
                except FloodWait as e:
                    LOGGER.warning(f"Bot @{b_name} FloodWait {e.value}s on {cid}. Bot sleeping (other bots continue)...")
                    await asyncio.sleep(e.value)
                    try:
                        messages = await client.get_messages(cid, batch_ids)
                    except Exception as ex:
                        LOGGER.error(f"Bot @{b_name} retry failed for batch {lower}-{upper}: {ex}")
                        messages = []
                except Exception as e:
                    LOGGER.error(f"Bot @{b_name} error fetching batch {lower}-{upper}: {e}")
                    messages = []

                if not isinstance(messages, list):
                    messages = [messages]

                valid_messages = [m for m in messages if m and not m.empty]

                async with slice_lock:
                    in_flight_slices.discard(lower)
                    completed_slices.add(lower)
                    # Advance contiguous low-watermark safely without leaving unscanned gaps
                    while contiguous_lowest_id > 1:
                        cand_lower = max(1, contiguous_lowest_id - SCAN_BATCH_SIZE + 1)
                        if cand_lower in completed_slices:
                            contiguous_lowest_id = cand_lower
                        else:
                            break

                async with stats_lock:
                    total_scanned += len(batch_ids)
                    lowest_scanned_id = contiguous_lowest_id

                    if not valid_messages:
                        empty_streak += 1
                    else:
                        empty_streak = 0

                audio_msgs = [
                    m for m in valid_messages
                    if getattr(m, "audio", None) or getattr(m, "document", None)
                ]
                if audio_msgs:
                    await _process_batch_audio(audio_msgs)

                # Update progress in memory
                async with stats_lock:
                    pct = round(((latest_id - lowest_scanned_id) / max(1, latest_id)) * 100, 1)
                    clamped_pct = min(100.0, max(0.0, pct))
                    self._progress[cid].update({
                        "current_id": lowest_scanned_id,
                        "percent": clamped_pct,
                        "tracks_indexed": total_indexed,
                        "scanned_count": total_scanned,
                        "active_bots": len(bots),
                    })

                    # Periodically persist checkpoint to MongoDB
                    if total_scanned - last_persisted_scanned >= 1000 or lowest_scanned_id <= 1:
                        last_persisted_scanned = total_scanned
                        await MusicDB.update_channel(cid, {
                            "last_scanned_id": lowest_scanned_id,
                            "scan_percent": clamped_pct,
                        })

                # Yield cooperatively
                await asyncio.sleep(0.02)

        try:
            LOGGER.info(f"Launching {len(bots)} parallel bot scanner workers for channel {cid}...")
            worker_tasks = [
                asyncio.create_task(_down_worker(idx, client))
                for idx, client in enumerate(bots)
            ]
            await asyncio.gather(*worker_tasks)

            # Finished
            status = "completed" if lowest_scanned_id <= 1 else "stopped"
            self._progress[cid]["status"] = status
            final_pct = 100.0 if lowest_scanned_id <= 1 else self._progress[cid]["percent"]
            await MusicDB.update_channel(cid, {
                "scan_status": status,
                "last_scanned_id": lowest_scanned_id,
                "scan_percent": final_pct,
            })
            LOGGER.info(f"Multi-bot scan finished for channel {cid}! Status: {status}. Total newly indexed: {total_indexed}, Total inspected: {total_scanned}")

        except asyncio.CancelledError:
            LOGGER.info(f"Multi-bot scan task cancelled for channel {cid}.")
            self._progress[cid]["status"] = "cancelled"
            await MusicDB.update_channel(cid, {"scan_status": "cancelled", "last_scanned_id": lowest_scanned_id})
        except Exception as e:
            LOGGER.error(f"Unhandled error in multi-bot scan worker for {cid}: {e}", exc_info=True)
            self._progress[cid]["status"] = "error"
            await MusicDB.update_channel(cid, {"scan_status": "error", "last_scanned_id": lowest_scanned_id})
        finally:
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
        chat_id = message.chat.id
        active_ids = await get_active_channel_ids()
        if chat_id in active_ids:
            await process_audio_message(message)

    LOGGER.info("Dynamic channel live listener registered.")

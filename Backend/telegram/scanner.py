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

SCAN_BATCH_SIZE = 100
MAX_EMPTY_BATCHES = 40

_channel_cache: Dict[str, Any] = {"timestamp": 0.0, "channel_ids": set()}


async def get_active_channel_ids() -> Set[int]:
    """Cache active channel IDs with 60-second TTL to avoid hitting MongoDB on every message."""
    now = time.time()
    if now - _channel_cache["timestamp"] < 60.0 and _channel_cache["channel_ids"]:
        return _channel_cache["channel_ids"]

    try:
        channels = await MusicDB.get_channels()
        cids = {ch["channel_id"] for ch in channels if ch.get("is_active", True)}
        cids.update(Config.MUSIC_CHANNELS)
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

    async def _scan_worker(self, channel_id: int, resume: bool):
        cid = int(channel_id)
        LOGGER.info(f"Scan worker starting for channel: {cid} (resume={resume})...")
        await MusicDB.update_channel(cid, {"scan_status": "scanning"})

        channel_doc = await MusicDB.get_channel(cid)
        last_scanned_id = (channel_doc or {}).get("last_scanned_id", 0) if resume else 0
        prev_latest_id = (channel_doc or {}).get("latest_msg_id", 0)

        # Determine upper message bound
        latest_id = await probe_last_message_id(StreamBot, cid)
        if not latest_id:
            latest_id = prev_latest_id or 5000

        await MusicDB.update_channel(cid, {"latest_msg_id": latest_id})

        total_indexed = 0
        total_scanned = 0

        # 1. Upward catch-up pass: if new messages arrived since previous latest_msg_id
        if resume and prev_latest_id > 0 and latest_id > prev_latest_id:
            LOGGER.info(f"Catch-up scan for channel {cid}: scanning new messages {prev_latest_id + 1} to {latest_id}")
            up_current = prev_latest_id + 1
            while up_current <= latest_id and not self._stop_flags.get(cid, False):
                if cid in self._pause_flags:
                    await self._pause_flags[cid].wait()

                up_end = min(latest_id, up_current + SCAN_BATCH_SIZE - 1)
                batch_ids = list(range(up_current, up_end + 1))
                try:
                    msgs = await StreamBot.get_messages(cid, batch_ids)
                except FloodWait as e:
                    LOGGER.info(f"FloodWait during catch-up scan on {cid}: sleeping {e.value}s")
                    await asyncio.sleep(e.value)
                    try:
                        msgs = await StreamBot.get_messages(cid, batch_ids)
                    except Exception as ex:
                        LOGGER.error(f"Catch-up retry failed for {up_current}-{up_end} on {cid}: {ex}")
                        msgs = []
                except Exception as e:
                    LOGGER.error(f"Catch-up batch failed for {up_current}-{up_end} on {cid}: {e}")
                    msgs = []

                if not isinstance(msgs, list):
                    msgs = [msgs]
                audio_msgs = [
                    m for m in msgs
                    if m and not m.empty and (getattr(m, "audio", None) or getattr(m, "document", None))
                ]
                if audio_msgs:
                    sem = asyncio.Semaphore(8)
                    async def _proc(m):
                        async with sem:
                            return await process_audio_message(m)
                    results = await asyncio.gather(*[_proc(m) for m in audio_msgs], return_exceptions=True)
                    for r in results:
                        if isinstance(r, str):
                            total_indexed += 1

                total_scanned += len(batch_ids)
                up_current = up_end + 1
                await asyncio.sleep(0.02)

        # 2. Downward main scan pass
        start_id = last_scanned_id if (last_scanned_id and last_scanned_id > 0) else latest_id
        current = start_id
        empty_streak = 0

        init_pct = round(((latest_id - current) / max(1, latest_id)) * 100, 1)
        self._progress[cid] = {
            "channel_id": cid,
            "status": "scanning",
            "current_id": current,
            "latest_id": latest_id,
            "percent": min(100.0, max(0.0, init_pct)),
            "tracks_indexed": total_indexed,
            "scanned_count": total_scanned,
        }

        try:
            while current > 0 and not self._stop_flags.get(cid, False):
                if cid in self._pause_flags:
                    await self._pause_flags[cid].wait()

                if empty_streak >= MAX_EMPTY_BATCHES or (current <= 100 and empty_streak >= 5):
                    LOGGER.info(f"Channel {cid} scan stopping: reached empty batch limit at message {current}.")
                    break

                lower = max(1, current - SCAN_BATCH_SIZE + 1)
                batch_ids = list(range(lower, current + 1))
                batch_ids.reverse()

                messages = []
                try:
                    messages = await StreamBot.get_messages(cid, batch_ids)
                except FloodWait as e:
                    LOGGER.info(f"FloodWait during scan on {cid}: sleeping for {e.value} seconds...")
                    await asyncio.sleep(e.value)
                    try:
                        messages = await StreamBot.get_messages(cid, batch_ids)
                    except Exception as ex:
                        LOGGER.error(f"Retry failed for batch {lower}-{current} on {cid}: {ex}")
                        current = lower - 1
                        empty_streak += 1
                        continue
                except Exception as e:
                    LOGGER.error(f"Error fetching batch {lower}-{current} on {cid}: {e}")
                    current = lower - 1
                    empty_streak += 1
                    continue

                if not isinstance(messages, list):
                    messages = [messages]

                valid_messages = [m for m in messages if m and not m.empty]
                total_scanned += len(batch_ids)

                if not valid_messages:
                    empty_streak += 1
                else:
                    empty_streak = 0
                    audio_msgs = [
                        m for m in valid_messages
                        if getattr(m, "audio", None) or getattr(m, "document", None)
                    ]
                    if audio_msgs:
                        sem = asyncio.Semaphore(8)
                        async def _proc_down(m):
                            async with sem:
                                return await process_audio_message(m)
                        results = await asyncio.gather(*[_proc_down(m) for m in audio_msgs], return_exceptions=True)
                        for r in results:
                            if isinstance(r, str):
                                total_indexed += 1

                current = lower - 1

                # Update memory progress
                pct = round(((latest_id - current) / max(1, latest_id)) * 100, 1)
                clamped_pct = min(100.0, max(0.0, pct))
                self._progress[cid].update({
                    "current_id": current,
                    "percent": clamped_pct,
                    "tracks_indexed": total_indexed,
                    "scanned_count": total_scanned,
                })

                # Persist state periodically
                if total_scanned % 500 == 0 or current <= 0:
                    await MusicDB.update_channel(cid, {
                        "last_scanned_id": current,
                        "scan_percent": clamped_pct,
                    })

                # Cooperative pause so audio streaming and bot queries remain instant
                await asyncio.sleep(0.05)

            # Finished
            status = "completed" if current <= 0 else "stopped"
            self._progress[cid]["status"] = status
            final_pct = 100.0 if current <= 0 else self._progress[cid]["percent"]
            await MusicDB.update_channel(cid, {
                "scan_status": status,
                "last_scanned_id": current,
                "scan_percent": final_pct,
            })
            LOGGER.info(f"Scan finished for channel {cid}! Status: {status}. Total newly indexed: {total_indexed}")

        except asyncio.CancelledError:
            LOGGER.info(f"Scan task cancelled for channel {cid}.")
            self._progress[cid]["status"] = "cancelled"
            await MusicDB.update_channel(cid, {"scan_status": "cancelled", "last_scanned_id": current})
        except Exception as e:
            LOGGER.error(f"Unhandled error in scan worker for {cid}: {e}", exc_info=True)
            self._progress[cid]["status"] = "error"
            await MusicDB.update_channel(cid, {"scan_status": "error", "last_scanned_id": current})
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

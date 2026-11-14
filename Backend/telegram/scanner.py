import asyncio
import time
from typing import Any, Dict, List, Optional
from pyrogram import Client, filters
from pyrogram.errors import FloodWait
from pyrogram.types import Message

from Backend.config import Config
from Backend.database.db import MusicDB
from Backend.logger import LOGGER
from Backend.metadata.tags import extract_metadata_from_message
from Backend.telegram.bot import StreamBot

SCAN_BATCH_SIZE = 100
MAX_EMPTY_BATCHES = 15


async def process_audio_message(message: Message) -> bool:
    try:
        data = extract_metadata_from_message(message)
        if not data:
            return False
        track_id = await MusicDB.upsert_track(data)
        LOGGER.info(f"Indexed track: '{data['title']}' by '{data['artist_name']}' [ID: {track_id}]")
        return True
    except Exception as e:
        LOGGER.error(f"Error processing message {message.id} in chat {message.chat.id}: {e}")
        return False


async def probe_last_message_id(client: Client, chat_id: int) -> Optional[int]:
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

        # Determine upper message bound
        latest_id = await probe_last_message_id(StreamBot, cid)
        if not latest_id:
            latest_id = (channel_doc or {}).get("latest_msg_id", 5000)

        await MusicDB.update_channel(cid, {"latest_msg_id": latest_id})

        # If resuming and last_scanned_id is valid, start from last_scanned_id
        start_id = last_scanned_id if (last_scanned_id and last_scanned_id > 0) else latest_id
        current = start_id
        empty_streak = 0
        total_indexed = 0
        total_scanned = 0

        self._progress[cid] = {
            "channel_id": cid,
            "status": "scanning",
            "current_id": current,
            "latest_id": latest_id,
            "percent": round(((latest_id - current) / max(1, latest_id)) * 100, 1),
            "tracks_indexed": total_indexed,
            "scanned_count": total_scanned,
        }

        try:
            while current > 0 and not self._stop_flags.get(cid, False):
                # Check pause state
                if cid in self._pause_flags:
                    await self._pause_flags[cid].wait()

                if empty_streak >= MAX_EMPTY_BATCHES:
                    LOGGER.info(f"Channel {cid} scan stopping: reached {MAX_EMPTY_BATCHES} consecutive empty batches.")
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
                    for msg in valid_messages:
                        if getattr(msg, "audio", None) or getattr(msg, "document", None):
                            if await process_audio_message(msg):
                                total_indexed += 1

                current = lower - 1

                # Update memory progress
                pct = round(((latest_id - current) / max(1, latest_id)) * 100, 1)
                self._progress[cid].update({
                    "current_id": current,
                    "percent": min(100.0, pct),
                    "tracks_indexed": total_indexed,
                    "scanned_count": total_scanned,
                })

                # Persist state periodically
                if total_scanned % 500 == 0 or current <= 0:
                    await MusicDB.update_channel(cid, {
                        "last_scanned_id": current,
                        "scan_percent": pct,
                    })

                # Cooperative pause so audio streaming and bot queries remain instant
                await asyncio.sleep(0.05)

            # Finished
            status = "completed" if current <= 0 else "stopped"
            self._progress[cid]["status"] = status
            await MusicDB.update_channel(cid, {
                "scan_status": status,
                "last_scanned_id": current,
                "scan_percent": 100.0 if current <= 0 else self._progress[cid]["percent"],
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
        # Check against monitored channels in DB or config
        channels = await MusicDB.get_channels()
        active_ids = {ch["channel_id"] for ch in channels if ch.get("is_active", True)}
        active_ids.update(Config.MUSIC_CHANNELS)

        if chat_id in active_ids:
            await process_audio_message(message)

    LOGGER.info("Dynamic channel live listener registered.")

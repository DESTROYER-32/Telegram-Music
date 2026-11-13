import asyncio
from pyrogram import filters
from pyrogram.errors import FloodWait
from pyrogram.types import Message
from Backend.config import Config
from Backend.database.db import MusicDB
from Backend.logger import LOGGER
from Backend.metadata.tags import extract_metadata_from_message
from Backend.telegram.bot import StreamBot

SCAN_BATCH_SIZE = 100
MAX_EMPTY_BATCHES = 10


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


async def probe_last_message_id(client, chat_id: int):
    try:
        msg = await client.send_message(chat_id, "🔍 Indexing library...")
        last_id = msg.id
        await client.delete_messages(chat_id, last_id)
        return last_id
    except Exception as e:
        LOGGER.warning(f"Could not probe last message ID in {chat_id} (will use heuristic): {e}")
        return None


async def scan_channel(channel_id: int):
    LOGGER.info(f"Starting library scan on channel: {channel_id} (newest to oldest)...")
    last_id = await probe_last_message_id(StreamBot, channel_id)
    if not last_id:
        LOGGER.warning(f"Could not determine latest message ID for {channel_id}. Starting from 5000.")
        last_id = 5000

    LOGGER.info(f"Channel {channel_id} latest message ID detected: {last_id}. Scanning backwards...")

    current = last_id
    empty_streak = 0
    total_indexed = 0

    while current > 0:
        if empty_streak >= MAX_EMPTY_BATCHES:
            LOGGER.info(f"Stopping scan: reached {MAX_EMPTY_BATCHES} consecutive empty batches.")
            break

        lower = max(1, current - SCAN_BATCH_SIZE + 1)
        batch_ids = list(range(lower, current + 1))
        batch_ids.reverse()  # Newest first

        try:
            messages = await StreamBot.get_messages(channel_id, batch_ids)
        except FloodWait as e:
            LOGGER.info(f"FloodWait during scan: sleeping for {e.value} seconds...")
            await asyncio.sleep(e.value)
            try:
                messages = await StreamBot.get_messages(channel_id, batch_ids)
            except Exception as ex:
                LOGGER.error(f"Retry failed for batch {lower}-{current}: {ex}")
                current = lower - 1
                empty_streak += 1
                continue
        except Exception as e:
            LOGGER.error(f"Error fetching batch {lower}-{current}: {e}")
            current = lower - 1
            empty_streak += 1
            continue

        if not isinstance(messages, list):
            messages = [messages]

        valid_messages = [m for m in messages if m and not m.empty]
        if not valid_messages:
            empty_streak += 1
        else:
            empty_streak = 0
            for msg in valid_messages:
                if getattr(msg, "audio", None) or getattr(msg, "document", None):
                    if await process_audio_message(msg):
                        total_indexed += 1

        current = lower - 1
        if total_indexed > 0 and total_indexed % 25 == 0:
            LOGGER.info(f"Progress: {total_indexed} audio tracks indexed so far (current ID: {current})...")

        await asyncio.sleep(0.1)

    LOGGER.info(f"Channel {channel_id} scan finished! Total tracks indexed: {total_indexed}")


def register_channel_listeners():
    """Live listener for newly incoming or forwarded songs in configured channels."""
    if not Config.MUSIC_CHANNELS:
        return

    @StreamBot.on_message(filters.chat(Config.MUSIC_CHANNELS) & (filters.audio | filters.document))
    async def _on_new_track(_, message: Message):
        await process_audio_message(message)

    LOGGER.info(f"Listening for new audio messages on {len(Config.MUSIC_CHANNELS)} channels.")

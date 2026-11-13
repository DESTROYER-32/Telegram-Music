import asyncio
from pyrogram import filters
from pyrogram.types import Message
from Backend.config import Config
from Backend.database.db import MusicDB
from Backend.logger import LOGGER
from Backend.metadata.tags import extract_metadata_from_message
from Backend.telegram.bot import StreamBot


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


async def scan_channel(channel_id: int):
    LOGGER.info(f"Starting library scan on channel: {channel_id}...")
    count = 0
    try:
        async for message in StreamBot.get_chat_history(channel_id):
            if message.audio or message.document:
                success = await process_audio_message(message)
                if success:
                    count += 1
                    if count % 25 == 0:
                        LOGGER.info(f"Scanned {count} tracks so far in channel {channel_id}...")
    except Exception as e:
        LOGGER.error(f"Error scanning channel {channel_id}: {e}")
    LOGGER.info(f"Channel {channel_id} scan completed! Total tracks indexed: {count}")


def register_channel_listeners():
    """Live listener for newly incoming or forwarded songs in configured channels."""
    if not Config.MUSIC_CHANNELS:
        return

    @StreamBot.on_message(filters.chat(Config.MUSIC_CHANNELS) & (filters.audio | filters.document))
    async def _on_new_track(_, message: Message):
        await process_audio_message(message)

    LOGGER.info(f"Listening for new audio messages on {len(Config.MUSIC_CHANNELS)} channels.")

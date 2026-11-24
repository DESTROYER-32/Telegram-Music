from typing import Optional
from pyrogram import Client
from Backend.config import Config
from Backend.logger import LOGGER
from Backend.streaming.streamer import AudioStreamer

StreamBot = Client(
    name="tg_music_bot",
    api_id=Config.API_ID,
    api_hash=Config.API_HASH,
    bot_token=Config.BOT_TOKEN,
    plugins={"root": "Backend/telegram/plugins"},
    sleep_threshold=30,
    workers=6,
    max_concurrent_transmissions=10,
    in_memory=True,
)

# Module-level alias used by the web and Subsonic routers (``import
# Backend.telegram.bot as bot`` -> ``bot.streamer``).
streamer: Optional[AudioStreamer] = None


async def init_bot():
    global streamer
    LOGGER.info("Starting Telegram Bot Client...")
    await StreamBot.start()
    me = await StreamBot.get_me()
    LOGGER.info(f"Bot started as @{me.username} (ID: {me.id})")
    streamer = AudioStreamer(StreamBot)
    # The scanner looks up the streamer on the client object; without this
    # assignment metadata sniffing never fetches an initial media chunk.
    StreamBot.streamer = streamer

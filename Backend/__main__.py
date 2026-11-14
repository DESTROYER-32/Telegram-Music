import asyncio
import os
import uvicorn
from pyrogram import idle
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from Backend.config import Config
from Backend.database.db import init_db
from Backend.logger import LOGGER
from Backend.telegram.bot import StreamBot, init_bot
from Backend.telegram.clients import initialize_clients, multi_clients
from Backend.telegram.scanner import register_channel_listeners
from Backend.subsonic.router import router as subsonic_router
from Backend.web.router import web_router

loop = asyncio.get_event_loop()

app = FastAPI(
    title="Telegram Music Server",
    description="High-Res FLAC & MP3 streaming server powered by Telegram & OpenSubsonic",
    version="1.0.0",
)

# Session middleware for Admin Console authentication
app.add_middleware(
    SessionMiddleware,
    secret_key="telegram_music_secret_session_key_random_seed",
    max_age=86400 * 30,  # 30 days
)

# Static files
static_dir = os.path.join(os.path.dirname(__file__), "web", "static")
if os.path.exists(static_dir):
    app.mount("/static", StaticFiles(directory=static_dir), name="static")

# Routers
app.include_router(subsonic_router)
app.include_router(web_router)

server = None


async def start_services():
    global server
    LOGGER.info("Starting Telegram Music Server...")
    await init_db()
    if Config.BOT_TOKEN and Config.API_ID:
        await init_bot()
        await initialize_clients()
        register_channel_listeners()
        LOGGER.info("Bot, client pool, and channel listeners ready.")
    else:
        LOGGER.warning("Telegram Bot credentials not configured in config.env! Bot client not started.")

    config = uvicorn.Config(
        app=app,
        host=Config.HOST,
        port=Config.PORT,
        log_level="info",
        timeout_keep_alive=60,
    )
    server = uvicorn.Server(config)
    loop.create_task(server.serve())
    LOGGER.info(f"Telegram Music Server running on http://{Config.HOST}:{Config.PORT}")
    await idle()


async def stop_services():
    LOGGER.info("Shutting down Telegram Music Server...")
    if server:
        server.should_exit = True
    for cid, client in list(multi_clients.items()):
        if getattr(client, "is_connected", False):
            try:
                await client.stop()
            except Exception:
                pass


if __name__ == "__main__":
    try:
        loop.run_until_complete(start_services())
    except KeyboardInterrupt:
        LOGGER.info("Service stopping...")
    finally:
        loop.run_until_complete(stop_services())

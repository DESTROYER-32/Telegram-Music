import asyncio
import os
import uvicorn
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from Backend.config import Config
from Backend.database.db import init_db
from Backend.logger import LOGGER
from Backend.telegram.bot import StreamBot, init_bot
from Backend.telegram.scanner import register_channel_listeners, scan_channel
from Backend.subsonic.router import router as subsonic_router
from Backend.web.router import web_router


@asynccontextmanager
async def lifespan(app: FastAPI):
    LOGGER.info("Starting Telegram Music Server...")
    await init_db()
    if Config.BOT_TOKEN and Config.API_ID:
        await init_bot()
        register_channel_listeners()
        # Scan channels on startup
        for ch in Config.MUSIC_CHANNELS:
            asyncio.create_task(scan_channel(ch))
    else:
        LOGGER.warning("Telegram Bot credentials not configured in config.env! Bot client not started.")

    yield

    LOGGER.info("Shutting down Telegram Music Server...")
    if StreamBot.is_connected:
        await StreamBot.stop()


app = FastAPI(
    title="Telegram Music Server",
    description="High-Res FLAC & MP3 streaming server powered by Telegram & OpenSubsonic",
    version="1.0.0",
    lifespan=lifespan,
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


def main():
    uvicorn.run(
        "Backend.__main__:app",
        host=Config.HOST,
        port=Config.PORT,
        reload=False,
        log_level="info",
    )


if __name__ == "__main__":
    main()

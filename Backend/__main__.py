import asyncio
import os
import uvicorn
from pyrogram import idle
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from Backend.config import Config
from Backend.database.db import init_db
from Backend.logger import LOGGER
from Backend.telegram.bot import StreamBot, init_bot
from Backend.telegram.clients import initialize_clients, multi_clients
from Backend.telegram.scanner import register_channel_listeners
from Backend.subsonic.router import router as subsonic_router
from Backend.web.router import web_router

app = FastAPI(
    title="Telegram Music Server",
    description="High-Res FLAC & MP3 streaming server powered by Telegram & OpenSubsonic",
    version="1.0.0",
)

# CORS middleware for Web Player & external clients
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"^https?://.*$",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Length", "Content-Range", "Accept-Ranges"],
)

# Session middleware for Admin Console authentication
app.add_middleware(
    SessionMiddleware,
    secret_key=Config.SESSION_SECRET,
    max_age=86400 * 30,  # 30 days
)

# Static files
static_dir = os.path.join(os.path.dirname(__file__), "web", "static")
if os.path.exists(static_dir):
    app.mount("/static", StaticFiles(directory=static_dir), name="static")

# Routers
app.include_router(subsonic_router)
app.include_router(web_router)

# Error pages: HTML for browser pages, JSON for API/static clients.
error_templates = Jinja2Templates(directory=os.path.join(os.path.dirname(__file__), "web", "templates"))
ERROR_COPY = {
    401: ("Sign in required", "Your session has expired or this page requires authentication."),
    403: ("Access denied", "You do not have permission to view this page."),
    404: ("Page not found", "The page you requested does not exist or has moved."),
    405: ("Method not allowed", "That action is not supported for this page."),
    429: ("Too many requests", "Please wait a moment before trying again."),
    500: ("Something went wrong", "The server hit an unexpected error. Your music library is still safe."),
}


def _wants_json_error(request) -> bool:
    path = getattr(getattr(request, "url", None), "path", "") or ""
    return path.startswith(("/api/", "/rest/", "/static/"))


def _error_context(request, status_code: int, detail: str = "") -> dict:
    title, message = ERROR_COPY.get(status_code, ("Request failed", "The server could not complete this request."))
    if detail and status_code not in (401, 403, 404):
        message = str(detail)
    session = getattr(request, "session", {}) or {}
    authenticated = bool(session.get("authenticated"))
    admin = bool(authenticated and session.get("is_admin"))
    home_url = "/" if admin else "/player"
    return {
        "request": request,
        "is_authenticated": authenticated,
        "is_admin": admin,
        "username": session.get("username", ""),
        "active_page": "error",
        "status_code": status_code,
        "error_title": title,
        "error_message": message,
        "home_url": home_url,
        "home_label": "Dashboard" if admin else ("Web Player" if authenticated else "Open player"),
        "fallback_url": "/login" if not authenticated else home_url,
    }


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request, exc: StarletteHTTPException):
    if _wants_json_error(request):
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.detail},
            headers=getattr(exc, "headers", None),
        )
    return error_templates.TemplateResponse(
        request=request,
        name="error.html",
        context=_error_context(request, exc.status_code, str(exc.detail or "")),
        status_code=exc.status_code,
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request, exc: Exception):
    LOGGER.exception("Unhandled error on %s %s", request.method, request.url.path, exc_info=exc)
    if _wants_json_error(request):
        return JSONResponse(status_code=500, content={"detail": "Internal server error"})
    return error_templates.TemplateResponse(
        request=request,
        name="error.html",
        context=_error_context(request, 500),
        status_code=500,
    )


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
    server_task = asyncio.create_task(server.serve())
    idle_task = asyncio.create_task(idle())
    LOGGER.info(f"Telegram Music Server running on http://{Config.HOST}:{Config.PORT}")

    done, pending = await asyncio.wait(
        [server_task, idle_task],
        return_when=asyncio.FIRST_COMPLETED,
    )
    for task in pending:
        task.cancel()


async def stop_services():
    LOGGER.info("Shutting down Telegram Music Server...")
    if server:
        server.should_exit = True
    for cid, client in list(multi_clients.items()):
        if getattr(client, "is_connected", False):
            try:
                await client.stop()
            except Exception as e:
                LOGGER.debug("Error stopping auxiliary client #%s: %s", cid, e)
    if getattr(StreamBot, "is_connected", False):
        try:
            await StreamBot.stop()
        except Exception as e:
            LOGGER.debug("Error stopping primary bot: %s", e)
    from Backend.database import db
    if db._client:
        try:
            db._client.close()
        except Exception:
            pass


async def main():
    try:
        await start_services()
    finally:
        await stop_services()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        LOGGER.info("Service stopping...")

import asyncio
import hmac
import os
import secrets
import signal
import uvicorn
from pyrogram import idle
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.base import BaseHTTPMiddleware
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

# CORS middleware: only explicitly trusted origins may send credentialed
# cross-origin requests. An empty allow-list disables cross-origin access.
allowed_origins = list(Config.ALLOWED_ORIGINS)
app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=bool(allowed_origins),
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Length", "Content-Range", "Accept-Ranges"],
)

# Session middleware for Admin Console authentication
# Cookies are only sent over HTTPS when the configured base URL is HTTPS.
app.add_middleware(
    SessionMiddleware,
    secret_key=Config.SESSION_SECRET,
    max_age=86400 * 30,  # 30 days
    same_site="lax",
    https_only=Config.BASE_URL.lower().startswith("https://"),
)


CSRF_COOKIE_NAME = "tgmusic_csrf"
CSRF_HEADER_NAME = "X-CSRF-Token"
SESSION_COOKIE_NAME = "session"


class CSRFMiddleware(BaseHTTPMiddleware):
    """Require a double-submit token for cookie-authenticated API writes."""

    SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
    WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
    UNPROTECTED_PREFIXES = ("/api/", "/rest/", "/static/")

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if (
            path.startswith("/api/")
            and request.method in self.WRITE_METHODS
            and request.cookies.get(SESSION_COOKIE_NAME)
        ):
            expected = request.cookies.get(CSRF_COOKIE_NAME, "")
            supplied = request.headers.get(CSRF_HEADER_NAME, "")
            if not expected or not supplied or not hmac.compare_digest(expected, supplied):
                return JSONResponse(status_code=403, content={"detail": "CSRF token missing or invalid"})

        response = await call_next(request)
        content_type = response.headers.get("content-type", "")
        if (
            request.method in self.SAFE_METHODS
            and not path.startswith(self.UNPROTECTED_PREFIXES)
            and not request.cookies.get(CSRF_COOKIE_NAME)
            and "text/html" in content_type
        ):
            response.set_cookie(
                CSRF_COOKIE_NAME,
                secrets.token_urlsafe(32),
                httponly=False,  # readable by the same-origin fetch wrapper
                secure=Config.BASE_URL.lower().startswith("https://"),
                samesite="lax",
                path="/",
            )
        return response


app.add_middleware(CSRFMiddleware)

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
    # Validation errors can be shown to the user; server-side exception text
    # must never leak into an HTML error page.
    if detail and 400 <= status_code < 500 and status_code not in (401, 403, 404):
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
        detail = exc.detail if exc.status_code < 500 else "Internal server error"
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": detail},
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
server_task = None
idle_task = None


def _install_shutdown_handlers():
    """Make SIGTERM request a graceful uvicorn shutdown (Docker stop)."""

    def handle_sigterm():
        LOGGER.info("SIGTERM received; shutting down gracefully...")
        if server is not None:
            server.should_exit = True

    loop = asyncio.get_running_loop()
    try:
        loop.add_signal_handler(signal.SIGTERM, handle_sigterm)
    except (NotImplementedError, RuntimeError, ValueError):
        try:
            signal.signal(signal.SIGTERM, lambda *_unused: handle_sigterm())
        except (OSError, ValueError):
            LOGGER.warning("Could not install a SIGTERM handler; relying on uvicorn's own handling.")


async def start_services():
    global server, server_task, idle_task
    LOGGER.info("Starting Telegram Music Server...")
    await init_db()
    missing_bot_config = [
        name
        for name, value in (
            ("BOT_TOKEN", Config.BOT_TOKEN),
            ("API_ID", Config.API_ID),
            ("API_HASH", Config.API_HASH),
        )
        if not value
    ]
    if missing_bot_config:
        LOGGER.warning(
            "Telegram Bot credentials not configured in config.env (%s)! Bot client not started.",
            ", ".join(missing_bot_config),
        )
    else:
        await init_bot()
        await initialize_clients()
        register_channel_listeners()
        LOGGER.info("Bot, client pool, and channel listeners ready.")

    if Config.SUBSONIC_USER == "admin" and Config.SUBSONIC_PASS == "admin":
        LOGGER.warning(
            "Default SUBSONIC_USER/SUBSONIC_PASS (admin/admin) are still in use! "
            "Set strong credentials in config.env before exposing this server."
        )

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

    # Leave the remaining task running: stop_services() drains both tasks
    # before the database client is closed.
    await asyncio.wait([server_task, idle_task], return_when=asyncio.FIRST_COMPLETED)


async def stop_services():
    global server_task, idle_task
    LOGGER.info("Shutting down Telegram Music Server...")
    if server:
        server.should_exit = True
    if idle_task is not None and not idle_task.done():
        idle_task.cancel()
    tasks = [task for task in (server_task, idle_task) if task is not None]
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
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
    _install_shutdown_handlers()
    try:
        await start_services()
    finally:
        await stop_services()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        LOGGER.info("Service stopping...")

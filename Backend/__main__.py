import asyncio
import hmac
import inspect
import os
import secrets
import signal
from typing import Any, Callable, cast
import uvicorn
from pyrogram import idle
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.sessions import SessionMiddleware

from Backend.config import Config, is_insecure_subsonic_password
from Backend.database.db import init_db
from Backend.logger import LOGGER
from Backend.telegram.bot import StreamBot, init_bot
from Backend.telegram.clients import (
    initialize_clients,
    mark_reload_shutdown,
    multi_clients,
)
from Backend.telegram.scanner import register_channel_listeners, scan_manager
from Backend.subsonic.auth import validate_effective_subsonic_credentials
from Backend.subsonic.router import router as subsonic_router, subsonic_error
from Backend.web.router import web_router

app = FastAPI(
    title="Telegram Music Server",
    description="High-Res FLAC & MP3 streaming server powered by Telegram & OpenSubsonic",
    version="1.1.0",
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
NOSNIFF_HEADER_NAME = "X-Content-Type-Options"
LOGIN_FORM_MAX_BYTES = 64 * 1024


def _cookies_need_secure_flag(request: Request) -> bool:
    """Whether cookies set on this response must carry ``Secure``."""
    if Config.BASE_URL.lower().startswith("https://") or request.url.scheme.lower() == "https":
        return True
    forwarded = request.headers.get("x-forwarded-proto", "")
    if forwarded.split(",")[0].strip().lower() == "https":
        trusted: set[str] = getattr(Config, "TRUSTED_PROXY_IPS", set()) or set()
        peer = request.client.host if request.client else ""
        if peer in trusted:
            return True
    return False


def _mark_secure_cookies(response, names: set[bytes]) -> None:
    """Add ``Secure`` to session/CSRF cookies set by inner middleware."""
    for index, (name, value) in enumerate(response.raw_headers):
        if name.lower() != b"set-cookie":
            continue
        cookie_name = value.split(b"=", 1)[0].strip().lower()
        if cookie_name in names and b"; secure" not in value.lower():
            response.raw_headers[index] = (name, value + b"; Secure")


def _response_has_cookie(response, name: str) -> bool:
    """Whether the inner app already planted ``name`` on this response."""
    target = name.lower().encode()
    for header_name, value in response.raw_headers:
        if header_name.lower() == b"set-cookie" and value.split(b"=", 1)[0].strip().lower() == target:
            return True
    return False


def _wants_login_html(request: Request) -> bool:
    """Whether a rejected request came from the native, server-rendered login form."""
    path = getattr(getattr(request, "url", None), "path", "") or ""
    if path != "/login":
        return False
    return "text/html" in request.headers.get("accept", "").lower()


def _json_error(status_code: int, detail: str):
    response = JSONResponse(status_code=status_code, content={"detail": detail})
    response.headers[NOSNIFF_HEADER_NAME] = "nosniff"
    return response


async def _csrf_rejection(request: Request):
    if _wants_login_html(request):
        return await _login_html_error(request, "CSRF token missing or invalid", 403)
    return _json_error(403, "CSRF token missing or invalid")


async def _login_form_too_large(request: Request):
    if _wants_login_html(request):
        return await _login_html_error(request, "Login form is too large", 413)
    return _json_error(413, "Login form is too large")


async def _read_bounded_login_body(request: Request) -> tuple[bytes, bool]:
    """Read a login POST incrementally, enforcing a hard byte cap.

    Content-Length is attacker controlled (and absent for chunked bodies), so
    it is never trusted as the size check: every byte is counted while it is
    read. The buffered body is installed on Starlette's ``_CachedRequest`` so
    ``form()`` here and the downstream route both parse exactly what we
    measured, instead of an already-consumed stream.
    """
    chunks: list[bytes] = []
    total = 0
    too_large = False
    try:
        async for chunk in request.stream():
            total += len(chunk)
            if total > LOGIN_FORM_MAX_BYTES:
                too_large = True
                break
            chunks.append(chunk)
    except Exception:
        # A disconnect leaves no usable token; the CSRF check fails closed.
        pass
    body = b"".join(chunks)
    cast(Any, request)._body = body
    return body, too_large


async def _login_form_csrf_token(request: Request) -> tuple[str, bool]:
    """Return the native login form's CSRF token from the buffered body.

    The size guard runs in ``_read_bounded_login_body`` for every login POST,
    including requests with a valid header token, so this helper only parses
    the already measured bytes. The boolean is kept in the return signature for
    callers that still expect the historical ``(token, too_large)`` shape.
    """
    content_type = request.headers.get("content-type", "").lower()
    if (
        "application/x-www-form-urlencoded" not in content_type
        and "multipart/form-data" not in content_type
    ):
        return "", False
    try:
        form = await request.form()
    except Exception:
        return "", False
    return str(form.get("csrf_token") or ""), False


class CSRFMiddleware(BaseHTTPMiddleware):
    """Require double-submit tokens for cookie-authenticated state changes."""

    SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
    WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
    UNPROTECTED_PREFIXES = ("/api/", "/rest/", "/static/")
    PROTECTED_PATHS = ("/login", "/logout")

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        csrf_cookie = request.cookies.get(CSRF_COOKIE_NAME, "")
        has_session_cookie = bool(request.cookies.get(SESSION_COOKIE_NAME))
        supplied = request.headers.get(CSRF_HEADER_NAME, "")
        header_valid = bool(
            csrf_cookie and supplied and hmac.compare_digest(csrf_cookie, supplied)
        )

        api_write = (
            path.startswith("/api/")
            and request.method in self.WRITE_METHODS
            and has_session_cookie
        )
        logout_write = (
            path == "/logout" and request.method in self.WRITE_METHODS and has_session_cookie
        )
        # GET /login plants the cookie; a cross-site POST cannot read it. Enforce
        # the token even when no cookie exists so an attacker cannot skip the
        # check by sending a direct POST without ever visiting /login.
        login_write = path == "/login" and request.method == "POST"
        login_token_valid = header_valid
        if login_write:
            # Without the cookie there is no token to match, so reject before
            # touching the request body. Otherwise the byte cap applies even
            # when the header token is valid: a valid header must not bypass
            # the 413 guard.
            if not csrf_cookie:
                return await _csrf_rejection(request)
            _, too_large = await _read_bounded_login_body(request)
            if too_large:
                return await _login_form_too_large(request)
            if not header_valid:
                form_token, _ = await _login_form_csrf_token(request)
                login_token_valid = bool(
                    form_token and hmac.compare_digest(csrf_cookie, form_token)
                )

        if (api_write or logout_write) and not header_valid:
            return await _csrf_rejection(request)
        if login_write and not login_token_valid:
            return await _csrf_rejection(request)

        response = await call_next(request)
        response.headers[NOSNIFF_HEADER_NAME] = "nosniff"
        secure_cookies = _cookies_need_secure_flag(request)
        content_type = response.headers.get("content-type", "")
        if (
            request.method in self.SAFE_METHODS
            and not path.startswith(self.UNPROTECTED_PREFIXES)
            and not csrf_cookie
            and not _response_has_cookie(response, CSRF_COOKIE_NAME)
            and "text/html" in content_type
        ):
            response.set_cookie(
                CSRF_COOKIE_NAME,
                secrets.token_urlsafe(32),
                httponly=False,  # readable by the same-origin fetch wrapper
                secure=secure_cookies,
                samesite="lax",
                path="/",
            )
        if secure_cookies:
            _mark_secure_cookies(
                response, {SESSION_COOKIE_NAME.encode(), CSRF_COOKIE_NAME.encode()}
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


async def _login_html_error(request: Request, message: str, status_code: int):
    """Render the styled login banner for middleware-level login rejections."""
    from Backend.web.router import LOGIN_CSRF_COOKIE_NAME, _login_context

    context = _login_context(request, message, plant_csrf=True)
    response = error_templates.TemplateResponse(
        request=request,
        name="login.html",
        context=context,
        status_code=status_code,
    )
    if context["csrf_token"] and not _response_has_cookie(response, LOGIN_CSRF_COOKIE_NAME):
        response.set_cookie(
            LOGIN_CSRF_COOKIE_NAME,
            context["csrf_token"],
            httponly=False,  # readable by the same-origin fetch wrapper
            secure=_cookies_need_secure_flag(request),
            samesite="lax",
            path="/",
        )
    response.headers[NOSNIFF_HEADER_NAME] = "nosniff"
    return response


def _rest_error_code(status_code: int) -> int:
    """Map an HTTP failure to the repo's Subsonic error-code conventions."""
    return {
        400: 10,
        401: 40,
        403: 40,
        404: 70,
        405: 50,
        503: 0,
    }.get(status_code, 0)


def _public_rest_detail(status_code: int, detail: Any) -> str:
    """Keep deliberate messages, but never expose exception internals."""
    if status_code == 500:
        return "Internal server error"
    if isinstance(detail, (dict, list)):
        return "The request could not be completed"
    text = str(detail or "").strip()
    if not text:
        return "Internal server error" if status_code >= 500 else "The request could not be completed"
    return text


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
    path = getattr(getattr(request, "url", None), "path", "") or ""
    if path.startswith("/rest/"):
        return subsonic_error(
            _rest_error_code(exc.status_code),
            _public_rest_detail(exc.status_code, exc.detail),
        )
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


def _validation_error_message(exc: RequestValidationError) -> str:
    """Flatten FastAPI's raw validation arrays into one readable message."""
    parts = []
    for error in exc.errors()[:3]:
        location = ".".join(
            str(part) for part in error.get("loc", ()) if part not in ("body", "query", "path")
        )
        message = str(error.get("msg") or "Invalid value")
        parts.append(f"{location}: {message}" if location else message)
    return "Invalid request: " + ("; ".join(parts) if parts else "check the submitted values")


@app.exception_handler(RequestValidationError)
async def request_validation_error_handler(request, exc: RequestValidationError):
    message = _validation_error_message(exc)
    path = getattr(getattr(request, "url", None), "path", "") or ""
    if path.startswith("/rest/"):
        return subsonic_error(10, message)
    if path == "/login" and _wants_login_html(request):
        return await _login_html_error(request, message, 422)
    if _wants_json_error(request):
        return JSONResponse(status_code=422, content={"detail": message})
    return error_templates.TemplateResponse(
        request=request,
        name="error.html",
        context=_error_context(request, 400, message),
        status_code=400,
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request, exc: Exception):
    LOGGER.exception("Unhandled error on %s %s", request.method, request.url.path, exc_info=exc)
    path = getattr(getattr(request, "url", None), "path", "") or ""
    if path.startswith("/rest/"):
        return subsonic_error(0, "Internal server error")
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
        # Stop deferred reload watchers before the loop starts cancelling
        # tasks; otherwise their finally block spawns orphan replacements.
        mark_reload_shutdown()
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


async def _initialize_database() -> None:
    """Initialise Mongo, skipping weak env-credential seeding when it is stale.

    ``init_db`` owns the seeding of a configured Subsonic password into Mongo.
    When the environment still holds a known placeholder, seeding it first
    would lock out a strong password saved later through settings; the DB layer
    therefore gets an explicit skip flag. The signature check keeps lightweight
    test doubles (and older DB layers) working without changing the call for
    the real implementation.
    """
    init_db_call = cast(Callable[..., Any], init_db)
    if is_insecure_subsonic_password(Config.SUBSONIC_PASS):
        try:
            accepts_skip = "skip_weak_credential_seed" in inspect.signature(init_db).parameters
        except (TypeError, ValueError):
            accepts_skip = False
        if accepts_skip:
            await init_db_call(skip_weak_credential_seed=True)
            return
    await init_db_call()


def build_uvicorn_config() -> uvicorn.Config:
    """Build the HTTP server config without leaking credentials into logs.

    Subsonic clients legitimately send ``u``/``p``/``t`` in the query string.
    Uvicorn's access log would record those values verbatim, so access logging
    is disabled while application/error logging stays at ``info``.

    Proxy headers are deliberately not trusted here: Uvicorn's
    ProxyHeadersMiddleware would rewrite ``request.client.host`` from XFF on a
    loopback peer, defeating the app's explicit TRUSTED_PROXY_IPS opt-in and
    allowing identity/bucket spoofing (including a forged ``testclient``
    exemption). The app must always see the raw peer address.
    """
    return uvicorn.Config(
        app=app,
        host=Config.HOST,
        port=Config.PORT,
        log_level="info",
        timeout_keep_alive=60,
        access_log=False,
        proxy_headers=False,
        forwarded_allow_ips=[],
    )


async def start_services():
    global server, server_task, idle_task
    LOGGER.info("Starting Telegram Music Server...")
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
        await scan_manager.resume_incomplete_scans()

    if Config.SUBSONIC_USER == "admin" and Config.SUBSONIC_PASS == "admin":
        LOGGER.warning(
            "Default SUBSONIC_USER/SUBSONIC_PASS (admin/admin) are still in use! "
            "Set strong credentials in config.env before exposing this server."
        )

    config = build_uvicorn_config()
    server = uvicorn.Server(config)
    server_task = asyncio.create_task(server.serve())
    idle_task = asyncio.create_task(idle())
    LOGGER.info(f"Telegram Music Server running on http://{Config.HOST}:{Config.PORT}")

    # Leave the remaining task running: stop_services() drains both tasks
    # before the database client is closed.
    done, _ = await asyncio.wait([server_task, idle_task], return_when=asyncio.FIRST_COMPLETED)
    for task in done:
        if not task.cancelled():
            exc = task.exception()
            if exc is not None:
                LOGGER.error("Service task exited unexpectedly: %s", exc, exc_info=exc)
                raise exc


async def stop_services():
    global server_task, idle_task
    LOGGER.info("Shutting down Telegram Music Server...")
    # Mark shutdown before any cancellation so a deferred-reload watcher does
    # not replace itself while the loop is being torn down.
    mark_reload_shutdown()
    scan_manager.shutdown()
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


async def run_startup_security_checks() -> None:
    """Fail fast on insecure runtime/subsonic settings after DB initialisation."""
    try:
        Config.validate_runtime_security()
    except RuntimeError as exc:
        # A leftover sample in config.env must not block a strong password that
        # is actually in effect from Mongo. Retry without the env-only check;
        # the effective-credential validator below is the final authority.
        if "SUBSONIC_PASS" not in str(exc):
            raise
        Config.validate_runtime_security(check_subsonic_pass=False)
    # Imported directly at module load: a missing validator must break startup
    # rather than silently disabling the credential check.
    await validate_effective_subsonic_credentials()


async def main():
    _install_shutdown_handlers()
    try:
        # Database settings back the effective Subsonic credentials, so startup
        # validation must run after init_db() has loaded them.
        await _initialize_database()
        await run_startup_security_checks()
        await start_services()
    finally:
        await stop_services()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        LOGGER.info("Service stopping...")

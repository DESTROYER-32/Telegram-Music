import io
import math
import os
import secrets
import time
from typing import Any, Dict, Optional
from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, StreamingResponse
from fastapi.templating import Jinja2Templates
from PIL import Image, ImageOps, UnidentifiedImageError

from Backend.config import Config, normalize_admin_role, validate_subsonic_password_strength
from Backend.database.db import MusicDB
from Backend.logger import LOGGER
from Backend.metadata.enricher import LyricsEngine, MetadataEngine
from Backend.telegram import bot
from Backend.security import verify_password
from Backend.subsonic.auth import (
    cache_user,
    get_effective_subsonic_creds,
    is_ip_rate_limited,
    record_auth_failure,
    record_auth_success,
    safe_str_compare,
)
from Backend.streaming.analytics import (
    StreamMonitor,
    detect_client_app,
    detect_client_device,
    extract_client_ip,
)
from Backend.streaming.utils import (
    normalize_audio_mime,
    parse_range_header,
    safe_content_disposition,
)

template_dir = os.path.join(os.path.dirname(__file__), "templates")
templates = Jinja2Templates(directory=template_dir)

web_router = APIRouter(tags=["Web Console"])

# When a track has no persisted size and no Range length is available, charge
# a conservative upper bound instead of letting an unlimited stream bypass a
# token's bandwidth quota.
UNKNOWN_STREAM_RESERVE_BYTES = 32 * 1024 * 1024

# Mirrors Backend.__main__.CSRF_COOKIE_NAME; kept here so GET /login can plant
# the token on its own response without importing the ASGI module (cycle).
LOGIN_CSRF_COOKIE_NAME = "tgmusic_csrf"


def _require_json_dict(data: Any) -> Dict[str, Any]:
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="JSON object expected")
    return data


def _require_optional_str(value: Any, field: str) -> Optional[str]:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise HTTPException(status_code=400, detail=f"Invalid {field}")
    return value


def is_authenticated(request: Request) -> bool:
    return bool(request.session.get("authenticated"))


def is_admin(request: Request) -> bool:
    return bool(request.session.get("authenticated") and request.session.get("is_admin"))


def session_username(request: Request) -> str:
    return (request.session.get("username") or "guest").lower().strip() or "guest"


def _allowed_cors_origin(request: Request) -> Optional[str]:
    """Echo an Origin only when it is explicitly trusted for credentialed CORS."""
    origin = request.headers.get("origin")
    if not origin:
        return None
    normalized = origin.strip().rstrip("/").lower()
    trusted = {str(item).strip().rstrip("/").lower() for item in Config.ALLOWED_ORIGINS}
    return origin if normalized in trusted else None


def current_session_id(request: Request) -> str:
    return str(request.session.get("session_id") or "")


async def _session_auth_token(request: Request) -> str:
    """Return the raw API token backing this web session, if there is one."""
    if not is_authenticated(request):
        return ""
    cached = getattr(request.state, "auth_token_value", None)
    if cached is not None:
        return str(cached or "")
    token = ""
    session_id = current_session_id(request)
    if session_id:
        doc = await MusicDB.get_session(session_id)
        token = str((doc or {}).get("auth_token") or "")
    request.state.auth_token_value = token
    return token


async def _admin_identity(username: str) -> tuple[bool, Optional[Dict[str, Any]]]:
    """Resolve live admin status and return the user document that decided it.

    Login and :func:`get_effective_subsonic_creds` prefer Mongo-backed settings,
    so a renamed admin must not be locked out by a stale ``Config.SUBSONIC_USER``
    nor may an old configured name retain admin on a docless account. A user
    document without an ``adminRole`` key (e.g. created by a profile upsert) is
    not an explicit demotion and still falls back to the env identity.
    """
    clean = str(username or "").strip().lower()
    if not clean:
        return False, None
    user_doc = await MusicDB.get_user(clean)
    if user_doc is not None and "adminRole" in user_doc:
        # An explicit role is authoritative: adminRole:false denies even the
        # env admin, and adminRole:true promotes a local account.
        return normalize_admin_role(user_doc["adminRole"]), user_doc
    effective_admin, _ = get_effective_subsonic_creds()
    env_admin = str(effective_admin or "").strip().lower()
    # No document at all, or a profile/avatar upsert that created one without
    # a role field: neither is an explicit demotion of the effective env admin.
    return bool(env_admin) and clean == env_admin, user_doc


async def _identity_allows_admin(username: str) -> bool:
    allowed, _ = await _admin_identity(username)
    return allowed


async def _token_owner_is_admin(token_doc: Dict[str, Any]) -> bool:
    """Re-check the token owner's live adminRole instead of trusting the token.

    Admin tokens can outlive a role change. The token document is only evidence
    that the token was *minted* with admin privileges; the user document is the
    authority for whether those privileges still exist. The effective environment
    admin has no user document until a local password is set; only that exact
    owner may fall back to the environment role.
    """
    owner = str(
        token_doc.get("username") or token_doc.get("owner") or ""
    ).strip().lower()
    return await _identity_allows_admin(owner)


async def session_is_valid(request: Request) -> bool:
    if not is_authenticated(request):
        return False

    username = session_username(request)
    token = await _session_auth_token(request)
    if token:
        # Token-as-password sessions inherit the token's lifetime, revocation,
        # and quota. A stale is_admin cookie must never outrank the token, and
        # neither may an admin token outrank a demoted user document.
        verdict = await MusicDB.verify_token_access(token)
        if not verdict.get("valid"):
            return False
        token_doc = verdict.get("token") or {}
        token_owner = str(
            token_doc.get("username") or token_doc.get("owner") or ""
        ).strip().lower()
        if token_owner != username:
            return False
        token_admin = bool(token_doc.get("is_admin")) and await _token_owner_is_admin(token_doc)
        request.session["is_admin"] = token_admin
        expected_admin = token_admin or None
    else:
        expected_admin = is_admin(request) or None

    identity_doc: Optional[Dict[str, Any]] = None
    if expected_admin:
        allowed, identity_doc = await _admin_identity(username)
        if not allowed:
            return False

    effective_admin, _ = get_effective_subsonic_creds()
    if (
        expected_admin
        and username == str(effective_admin or "").strip().lower()
        and username != str(Config.SUBSONIC_USER or "").strip().lower()
    ):
        # MusicDB's docless env-admin fallback still compares against the
        # environment value. The router has already revalidated this identity
        # against the effective (possibly Mongo-backed) username, so skip the
        # stale Config check while still requiring an admin session document.
        session_doc = await MusicDB.get_session(current_session_id(request))
        if not session_doc or not bool(session_doc.get("is_admin")):
            return False
        expected_admin = None

    if expected_admin and identity_doc is not None and "adminRole" not in identity_doc:
        # The router already revalidated this identity against the effective
        # env admin. A roleless profile doc is not an explicit demotion, so the
        # DB gate must not reject it for lacking adminRole; its session document
        # and expiry are still checked below.
        expected_admin = None

    return await MusicDB.is_session_valid(
        current_session_id(request),
        username,
        expected_admin=expected_admin,
    )


async def require_session(request: Request):
    if not is_authenticated(request):
        raise HTTPException(status_code=401, detail="Authentication required")
    if not await session_is_valid(request):
        request.session.clear()
        raise HTTPException(status_code=401, detail="Session expired. Please sign in again.")
    return True


async def _start_web_session(
    request: Request,
    username: str,
    *,
    is_admin_user: bool,
    auth_method: str = "password",
    auth_token: str = "",
):
    session = await MusicDB.create_session(
        username,
        is_admin=is_admin_user,
        auth_method=auth_method,
        ip=request.client.host if request.client else "",
        user_agent=request.headers.get("user-agent", ""),
        auth_token=auth_token,
    )
    request.session["authenticated"] = True
    request.session["username"] = username
    request.session["is_admin"] = bool(is_admin_user)
    request.session["session_id"] = session["session_id"]
    return session


async def _display_subsonic_password(username: str, fallback: str) -> str:
    """Hide the environment password once an account uses a local password."""
    doc = await MusicDB.get_user(username)
    if doc and (doc.get("password_hash") or doc.get("password_source") == "db"):
        return ""
    return fallback


def quota_denial(reason: str) -> HTTPException:
    """Map a quota reservation failure to the existing stream error contract."""
    if reason == "expired":
        return HTTPException(status_code=403, detail="Subscription / Access token has expired")
    if "limit_exceeded" in reason:
        return HTTPException(status_code=429, detail="Bandwidth quota exceeded. Please try again later.")
    return HTTPException(status_code=401, detail="Invalid API token")


async def require_stream_access(request: Request):
    if request.method == "OPTIONS":
        return True

    if is_authenticated(request) and await session_is_valid(request):
        # Revalidation stays here, but bandwidth is reserved only by the stream
        # route after it has confirmed the engine and track exist. Otherwise a
        # 503/404 would silently consume a token's quota.
        session_token = await _session_auth_token(request)
        if session_token and request.method != "HEAD":
            request.state.token_value = session_token
        return True
    if is_authenticated(request):
        request.session.clear()

    # 1. API Token / OpenSubsonic API Key Check
    token = (
        request.query_params.get("apiKey")
        or request.query_params.get("token")
        or request.headers.get("X-API-Key")
        or request.headers.get("X-API-Token")
    )
    if token:
        res = await MusicDB.verify_token_access(token)
        if res.get("valid"):
            request.state.token = res.get("token")
            request.state.token_value = token
            return True
        reason = res.get("reason", "unauthorized")
        if reason == "expired":
            raise HTTPException(status_code=403, detail="Subscription / Access token has expired")
        if "limit_exceeded" in reason:
            raise HTTPException(status_code=429, detail="Bandwidth quota exceeded. Please try again later.")
        raise HTTPException(status_code=401, detail="Invalid API token")

    # 2. Subsonic Query Param Check
    u = request.query_params.get("u")
    p = request.query_params.get("p")
    t = request.query_params.get("t")
    s = request.query_params.get("s")
    if u and (p or (t and s)):
        from Backend.subsonic.auth import resolve_subsonic_token, verify_subsonic_auth_async
        client_ip = extract_client_ip(request)
        if await verify_subsonic_auth_async(u=u, p=p, t=t, s=s, client_ip=client_ip):
            tok_doc, tok_secret = await resolve_subsonic_token(u=u, p=p, t=t, s=s)
            if tok_secret:
                res = await MusicDB.verify_token_access(tok_secret)
                if not res.get("valid"):
                    raise quota_denial(res.get("reason", "unauthorized"))
                request.state.token = res.get("token") or tok_doc
                request.state.token_value = tok_secret
            return True

    raise HTTPException(status_code=401, detail="Authentication required")


async def is_admin_request(request: Request) -> bool:
    # 1. Session admin check. Validate first: a token-backed session may have
    #    a stale is_admin cookie that session_is_valid() refreshes from token.
    if is_authenticated(request) and await session_is_valid(request) and is_admin(request):
        return True

    # 2. Check X-API-Token or Bearer Authorization token with admin privilege
    token = request.headers.get("X-API-Token")
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        token = auth_header[7:].strip()
    if not token:
        token = request.query_params.get("token")

    if token:
        client_ip = extract_client_ip(request)
        if client_ip and is_ip_rate_limited(client_ip):
            return False
        # verify_token_access enforces expiry and bandwidth quotas for admin
        # tokens too; get_api_token alone only proved the token existed. Even a
        # valid admin token is powerless once its owner loses adminRole.
        result = await MusicDB.verify_token_access(token)
        if result.get("valid"):
            tok_doc = result.get("token") or await MusicDB.get_api_token(token)
            if (
                tok_doc
                and tok_doc.get("is_admin")
                and await _token_owner_is_admin(tok_doc)
            ):
                if client_ip:
                    record_auth_success(client_ip)
                return True
        if client_ip:
            record_auth_failure(client_ip)

    return False


async def require_admin(request: Request):
    if not await is_admin_request(request):
        if not is_authenticated(request):
            raise HTTPException(status_code=401, detail="Authentication required")
        raise HTTPException(status_code=403, detail="Administrator privileges required")
    return True


api_router = APIRouter(dependencies=[Depends(require_session)])
admin_api_router = APIRouter(dependencies=[Depends(require_admin)])
stream_api_router = APIRouter(dependencies=[Depends(require_stream_access)])


@web_router.api_route("/favicon.ico", methods=["GET", "HEAD"], include_in_schema=False)
async def favicon_ico():
    path = os.path.join(os.path.dirname(__file__), "static", "favicon.ico")
    if os.path.exists(path):
        return FileResponse(path, media_type="image/x-icon")
    return Response(status_code=204)


@web_router.api_route("/favicon.svg", methods=["GET", "HEAD"], include_in_schema=False)
async def favicon_svg():
    path = os.path.join(os.path.dirname(__file__), "static", "favicon.svg")
    if os.path.exists(path):
        return FileResponse(path, media_type="image/svg+xml")
    return Response(status_code=204)


def _login_context(request: Request, error: Optional[str] = None, *, plant_csrf: bool = False) -> dict:
    token = request.cookies.get(LOGIN_CSRF_COOKIE_NAME, "")
    if plant_csrf and not token:
        token = secrets.token_urlsafe(32)
    return {
        "is_authenticated": False,
        "is_admin": False,
        "error": error,
        "csrf_token": token,
    }


@web_router.get("/login", response_class=HTMLResponse)
async def login_get(request: Request):
    if is_authenticated(request):
        if await session_is_valid(request):
            target = "/" if is_admin(request) else "/player"
            return RedirectResponse(url=target, status_code=302)
        request.session.clear()

    # Plant the cookie on this very response so the hidden form field can carry
    # the same token on the first POST. CSRFMiddleware must not overwrite it.
    context = _login_context(request, plant_csrf=True)
    response = templates.TemplateResponse(
        request=request,
        name="login.html",
        context=context,
    )
    response.set_cookie(
        LOGIN_CSRF_COOKIE_NAME,
        context["csrf_token"],
        httponly=False,  # readable by the same-origin fetch wrapper
        samesite="lax",
        path="/",
    )
    return response


@web_router.post("/login", response_class=HTMLResponse)
async def login_post(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
):
    client_ip = extract_client_ip(request)
    if is_ip_rate_limited(client_ip):
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context=_login_context(
                request, "Too many failed attempts. Please try again later."
            ),
            status_code=429,
        )

    expected_user, expected_pass = get_effective_subsonic_creds()
    clean_username = username.strip()
    clean_password = password.strip()
    if not clean_username or not clean_password:
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context=_login_context(request, "Username and password are required."),
            status_code=400,
        )
    env_user_match = safe_str_compare(clean_username.lower(), expected_user.lower())

    # Local accounts take priority once a password has been set in the app.
    db_user = await MusicDB.get_user(clean_username)
    db_auth, needs_upgrade = await MusicDB.authenticate_user(clean_username, clean_password)
    if db_auth:
        if needs_upgrade:
            await MusicDB.migrate_user_password(db_auth["username"], clean_password)
        fresh_user = await MusicDB.get_user(db_auth["username"]) or db_auth
        cache_user(fresh_user)
        record_auth_success(client_ip)
        user_is_admin = normalize_admin_role(fresh_user.get("adminRole", False))
        await _start_web_session(
            request,
            fresh_user["username"],
            is_admin_user=user_is_admin,
            auth_method="local",
        )
        return RedirectResponse(url="/" if user_is_admin else "/player", status_code=302)

    local_password_claimed = bool(
        db_user and (db_user.get("password_hash") or db_user.get("password_source") == "db")
    )

    # Environment administrator (until a local password is explicitly set).
    if env_user_match and not local_password_claimed and safe_str_compare(clean_password, expected_pass):
        if db_user and db_user.get("password"):
            await MusicDB.migrate_user_password(db_user["username"], clean_password)
            migrated_user = await MusicDB.get_user(db_user["username"])
            if migrated_user:
                cache_user(migrated_user)
                db_user = migrated_user
        env_is_admin = (
            normalize_admin_role(db_user["adminRole"])
            if db_user is not None and "adminRole" in db_user
            else True
        )
        record_auth_success(client_ip)
        await _start_web_session(
            request,
            clean_username.lower(),
            is_admin_user=env_is_admin,
            auth_method="environment",
        )
        return RedirectResponse(url="/" if env_is_admin else "/player", status_code=302)

    # API tokens can also be used as a one-factor web login password, but only
    # for their own account and only while they are active and unexpired.
    token_value = clean_password or clean_username
    tok = await MusicDB.get_api_token(token_value)
    token_owner = str(tok.get("username") or "").strip().lower() if tok else ""
    token_usable = bool(tok and tok.get("is_active", True) and token_owner == clean_username.lower())
    if tok and token_usable and tok.get("expires_at"):
        try:
            token_usable = time.time() < float(tok["expires_at"])
        except (TypeError, ValueError):
            token_usable = False
    if token_usable and tok:
        record_auth_success(client_ip)
        token_is_admin = bool(tok.get("is_admin", False))
        await _start_web_session(
            request,
            token_owner,
            is_admin_user=token_is_admin,
            auth_method="token",
            auth_token=token_value,
        )
        return RedirectResponse(url="/" if token_is_admin else "/player", status_code=302)

    record_auth_failure(client_ip)
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context=_login_context(request, "Invalid username or password."),
        status_code=401,
    )


@web_router.post("/logout")
async def logout_post(request: Request):
    """Sign out. Protected by CSRF double-submit in CSRFMiddleware."""
    await MusicDB.delete_session(current_session_id(request))
    request.session.clear()
    return RedirectResponse(url="/login", status_code=302)


@web_router.get("/logout")
async def logout_get_redirect(request: Request):
    """Backwards-compatible link: GET must not perform a state change."""
    return RedirectResponse(url="/login", status_code=302)


@web_router.get("/", response_class=HTMLResponse)
async def dashboard_page(request: Request):
    if not is_authenticated(request) or not await session_is_valid(request):
        request.session.clear()
        return RedirectResponse(url="/login", status_code=302)
    if not is_admin(request):
        return RedirectResponse(url="/player", status_code=302)

    expected_user, expected_pass = get_effective_subsonic_creds()
    stats = await MusicDB.get_stats()
    channels = await MusicDB.get_channels()
    return templates.TemplateResponse(
        request=request,
        name="dashboard.html",
        context={
            "is_authenticated": True,
            "is_admin": True,
            "username": request.session.get("username", "admin"),
            "active_page": "dashboard",
            "stats": stats,
            "subsonic_user": expected_user,
            "subsonic_pass": await _display_subsonic_password(session_username(request), expected_pass),
            "music_channels": [ch["channel_id"] for ch in channels] if channels else Config.MUSIC_CHANNELS,
        },
    )


@web_router.get("/player", response_class=HTMLResponse)
async def player_page(request: Request):
    if not is_authenticated(request) or not await session_is_valid(request):
        request.session.clear()
        return RedirectResponse(url="/login", status_code=302)

    admin_status = is_admin(request)
    expected_user, expected_pass = get_effective_subsonic_creds() if admin_status else ("", "")
    stats = await MusicDB.get_stats()
    return templates.TemplateResponse(
        request=request,
        name="player.html",
        context={
            "is_authenticated": True,
            "is_admin": admin_status,
            "username": request.session.get("username", "user"),
            "active_page": "player",
            "stats": stats,
            "subsonic_user": expected_user,
            "subsonic_pass": await _display_subsonic_password(session_username(request), expected_pass),
            "music_channels": Config.MUSIC_CHANNELS,
        },
    )


@web_router.get("/profile", response_class=HTMLResponse)
async def profile_page(request: Request):
    if not is_authenticated(request) or not await session_is_valid(request):
        request.session.clear()
        return RedirectResponse(url="/login", status_code=302)

    username = session_username(request)
    profile = await MusicDB.get_user_profile(username)
    return templates.TemplateResponse(
        request=request,
        name="profile.html",
        context={
            "is_authenticated": True,
            "is_admin": is_admin(request),
            "username": request.session.get("username", username),
            "active_page": "profile",
            "profile": profile,
        },
    )


@web_router.get("/media", response_class=HTMLResponse)
async def media_page(request: Request):
    if not is_authenticated(request) or not await session_is_valid(request):
        request.session.clear()
        return RedirectResponse(url="/login", status_code=302)
    if not is_admin(request):
        return RedirectResponse(url="/player", status_code=302)

    return templates.TemplateResponse(
        request=request,
        name="media.html",
        context={
            "is_authenticated": True,
            "is_admin": True,
            "username": request.session.get("username", "admin"),
            "active_page": "media",
            "config": Config,
        },
    )


@web_router.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request):
    if not is_authenticated(request) or not await session_is_valid(request):
        request.session.clear()
        return RedirectResponse(url="/login", status_code=302)
    if not is_admin(request):
        return RedirectResponse(url="/player", status_code=302)

    return templates.TemplateResponse(
        request=request,
        name="settings.html",
        context={
            "is_authenticated": True,
            "is_admin": True,
            "username": request.session.get("username", "admin"),
            "active_page": "settings",
            "config": Config,
        },
    )


@web_router.get("/access", response_class=HTMLResponse)
async def access_page(request: Request):
    if not is_authenticated(request) or not await session_is_valid(request):
        request.session.clear()
        return RedirectResponse(url="/login", status_code=302)
    if not is_admin(request):
        return RedirectResponse(url="/player", status_code=302)

    expected_user, expected_pass = get_effective_subsonic_creds()
    tokens = await MusicDB.get_api_tokens()
    users = await MusicDB.get_users()
    return templates.TemplateResponse(
        request=request,
        name="access_manage.html",
        context={
            "is_authenticated": True,
            "is_admin": True,
            "username": request.session.get("username", "admin"),
            "active_page": "access",
            "tokens": tokens,
            "users": users,
            "subsonic_user": expected_user,
            "subsonic_pass": await _display_subsonic_password(session_username(request), expected_pass),
            "config": Config,
        },
    )


# --- REST API for Player ---

@api_router.get("/api/tracks")
async def api_get_tracks(
    album_id: Optional[str] = None,
    q: str = Query("", description="Search query"),
    limit: int = Query(500, ge=1, le=2000),
    offset: int = Query(0, ge=0),
):
    if album_id:
        return await MusicDB.get_tracks_by_album(album_id)
    if q.strip():
        res = await MusicDB.search(q.strip(), song_limit=limit, song_offset=offset)
        return res["tracks"]
    return await MusicDB.get_tracks(limit=limit, offset=offset)


@api_router.get("/api/resolve-tracks")
async def api_resolve_tracks(
    ids: str = Query("", description="Comma-separated source track IDs"),
):
    """Resolve legacy source IDs to the best variant of each canonical song."""
    track_ids = [item.strip() for item in ids.split(",") if item.strip()][:200]
    resolved = await MusicDB.resolve_track_ids(track_ids)
    return [
        {"requested_id": track_id, "track": resolved[track_id]}
        for track_id in track_ids
        if track_id in resolved
    ]


# --- Authenticated User Profile ---

AVATAR_MAX_BYTES = 2 * 1024 * 1024
AVATAR_ALLOWED_FORMATS = {"PNG", "JPEG", "WEBP"}


def _size_label(size: int) -> str:
    if size >= 1024 * 1024:
        return f"{size / (1024 * 1024):.1f} MB"
    return f"{max(1, round(size / 1024))} KB"


def _prepare_avatar(raw: bytes) -> bytes:
    """Validate an uploaded image and return a square 256px PNG."""
    if not raw:
        raise HTTPException(status_code=400, detail="Avatar file is empty")
    if len(raw) > AVATAR_MAX_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"Image is {_size_label(len(raw))}. The limit is 2 MB.",
        )

    try:
        with Image.open(io.BytesIO(raw)) as source:
            image_format = (source.format or "").upper()
            if image_format not in AVATAR_ALLOWED_FORMATS:
                raise HTTPException(status_code=400, detail="Use a PNG, JPEG, or WebP image")
            if getattr(source, "n_frames", 1) > 1:
                raise HTTPException(status_code=400, detail="Animated avatars are not supported")

            image = ImageOps.exif_transpose(source)
            if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
                rgba = image.convert("RGBA")
                background = Image.new("RGB", rgba.size, (20, 20, 24))
                background.paste(rgba, mask=rgba.getchannel("A"))
                image = background
            else:
                image = image.convert("RGB")

            image = ImageOps.fit(image, (256, 256), method=Image.Resampling.LANCZOS)
            output = io.BytesIO()
            image.save(output, format="PNG", optimize=True)
            return output.getvalue()
    except (UnidentifiedImageError, OSError, ValueError):
        raise HTTPException(status_code=400, detail="The uploaded file is not a valid image")


@api_router.get("/api/profile")
async def api_get_profile(request: Request):
    return {"profile": await MusicDB.get_user_profile(session_username(request))}


@api_router.patch("/api/profile")
async def api_update_profile(request: Request):
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="Invalid profile payload")

    try:
        profile = await MusicDB.update_user_profile(session_username(request), data)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"status": "ok", "profile": profile}


@api_router.get("/api/profile/avatar")
async def api_get_profile_avatar(request: Request):
    avatar = await MusicDB.get_user_avatar(session_username(request))
    if not avatar or not avatar.get("content"):
        raise HTTPException(status_code=404, detail="No profile avatar")
    return Response(
        content=avatar["content"],
        media_type=avatar.get("content_type") or "image/png",
        headers={"Cache-Control": "private, max-age=0, must-revalidate"},
    )


@api_router.post("/api/profile/avatar")
async def api_upload_profile_avatar(request: Request, file: UploadFile = File(...)):
    raw = await file.read(AVATAR_MAX_BYTES + 1)
    content = _prepare_avatar(raw)
    profile = await MusicDB.save_user_avatar(
        session_username(request), content, content_type="image/png"
    )
    return {"status": "ok", "profile": profile}


@api_router.delete("/api/profile/avatar")
async def api_delete_profile_avatar(request: Request):
    profile = await MusicDB.delete_user_avatar(session_username(request))
    return {"status": "ok", "profile": profile}


# --- Self-service security: password, sessions, and personal tokens ---

def _validate_new_password(new_password: str, confirm_password: str) -> None:
    if len(new_password) < 8:
        raise HTTPException(status_code=400, detail="New password must be at least 8 characters")
    if new_password != confirm_password:
        raise HTTPException(status_code=400, detail="New passwords do not match")
    strong, reason = validate_subsonic_password_strength(new_password)
    if not strong:
        raise HTTPException(status_code=400, detail=reason or "New password is not strong enough")


async def _verify_current_password(username: str, current_password: str) -> None:
    doc = await MusicDB.get_user(username)
    if doc and (doc.get("password_hash") or doc.get("password_source") == "db"):
        stored = str(doc.get("password_hash") or doc.get("password") or "")
        if verify_password(current_password, stored):
            return
        raise HTTPException(status_code=400, detail="Current password is incorrect")

    expected_user, expected_pass = get_effective_subsonic_creds()
    if safe_str_compare(username, expected_user.lower()) and safe_str_compare(current_password, expected_pass):
        return
    raise HTTPException(status_code=400, detail="Current password is incorrect")


@api_router.post("/api/profile/password")
async def api_change_profile_password(request: Request):
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="Invalid password payload")

    current_password = str(data.get("current_password") or "")
    new_password = str(data.get("new_password") or "")
    confirm_password = (
        str(data["confirm_password"])
        if "confirm_password" in data and data["confirm_password"] is not None
        else new_password
    )
    _validate_new_password(new_password, confirm_password)

    username = session_username(request)
    await _verify_current_password(username, current_password)
    if verify_password(new_password, current_password):
        raise HTTPException(status_code=400, detail="Choose a password different from the current one")

    # Retire credentials minted under the old secret BEFORE storing the new
    # password. Otherwise a failed deactivation would leave a "changed"
    # password still usable through old tokens.
    try:
        await MusicDB.deactivate_tokens_for_username(username)
    except Exception as exc:
        LOGGER.error(
            f"Password change aborted for {username}: token revocation failed: {type(exc).__name__}"
        )
        raise HTTPException(
            status_code=500, detail="Unable to revoke existing tokens; password was not changed"
        )
    try:
        await MusicDB.delete_user_sessions(username, except_session_id=current_session_id(request))
    except Exception as exc:
        LOGGER.error(
            f"Password change aborted for {username}: session revocation failed: {type(exc).__name__}"
        )
        raise HTTPException(
            status_code=500, detail="Unable to revoke existing sessions; password was not changed"
        )

    try:
        await MusicDB.set_user_password(
            username,
            new_password,
            is_admin=is_admin(request),
            create_if_missing=True,
        )
    except Exception as exc:
        LOGGER.error(f"Password write failed for {username}: {type(exc).__name__}")
        raise HTTPException(
            status_code=500, detail="Password could not be saved; existing tokens were revoked"
        )
    fresh_user = await MusicDB.get_user(username)
    if fresh_user:
        cache_user(fresh_user)
    return {"status": "ok", "message": "Password changed. Other sessions were signed out."}


@api_router.get("/api/profile/sessions")
async def api_list_profile_sessions(request: Request):
    current = current_session_id(request)
    sessions = await MusicDB.list_user_sessions(session_username(request))
    for session in sessions:
        session["is_current"] = session.get("session_id") == current
    return {"sessions": sessions}


@api_router.delete("/api/profile/sessions/{session_id}")
async def api_revoke_profile_session(request: Request, session_id: str):
    session = await MusicDB.get_session(session_id)
    if not session or session.get("username") != session_username(request):
        raise HTTPException(status_code=404, detail="Session not found")
    await MusicDB.delete_session(session_id)
    return {"status": "ok"}


@api_router.post("/api/profile/sessions/revoke-all")
async def api_revoke_all_profile_sessions(request: Request):
    revoked = await MusicDB.delete_user_sessions(
        session_username(request), except_session_id=current_session_id(request)
    )
    return {"status": "ok", "revoked": revoked}


@api_router.get("/api/profile/tokens")
async def api_list_profile_tokens(request: Request):
    tokens = await MusicDB.get_api_tokens(session_username(request))
    return {"tokens": [token for token in tokens if token.get("is_personal")]}


@api_router.post("/api/profile/tokens")
async def api_create_profile_token(request: Request):
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="Invalid token payload")

    name = str(data.get("name") or "").strip()[:80]
    if not name:
        raise HTTPException(status_code=400, detail="Token name is required")
    try:
        expires_days = float(data.get("expires_days") or 0)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid expiration")
    if expires_days < 0 or expires_days > 3650:
        raise HTTPException(status_code=400, detail="Expiration must be between 0 and 3650 days")

    token_info, raw_token = await MusicDB.create_personal_token(
        session_username(request), name, expires_days=expires_days
    )
    return {"status": "ok", "token": raw_token, "token_info": token_info}


@api_router.delete("/api/profile/tokens/{token_id}")
async def api_revoke_profile_token(request: Request, token_id: str):
    ok = await MusicDB.delete_api_token_by_id(token_id, session_username(request))
    if not ok:
        raise HTTPException(status_code=404, detail="Token not found")
    return {"status": "ok"}


@api_router.get("/api/artists")
async def api_get_artists():
    return await MusicDB.get_artists()


@api_router.get("/api/albums")
async def api_get_albums(artist_id: Optional[str] = None):
    return await MusicDB.get_albums(artist_id)


@api_router.get("/api/search")
async def api_search(q: str = Query(...)):
    return await MusicDB.search(q, limit=30)


@api_router.get("/api/me/wrap")
async def api_get_my_wrap(request: Request, period: str = Query("30d")):
    return await MusicDB.get_user_wrap(session_username(request), period=period)


@api_router.get("/api/me/recently-played")
async def api_get_recently_played(request: Request, limit: int = Query(50, ge=1, le=200)):
    pl = await MusicDB.get_smart_playlist("smart-recently-played", username=session_username(request))
    tracks = (pl or {}).get("tracks", [])[:limit]
    return {"tracks": tracks}


@api_router.get("/api/discover")
async def api_discover(request: Request):
    """Home/discovery payload: smart mixes + genres for the current user."""
    u = session_username(request)
    smart_ids = [
        "smart-on-repeat", "smart-your-top", "smart-recently-played",
        "smart-recently-added", "smart-top-played", "smart-never-played",
        "smart-new-this-week", "smart-throwback", "smart-random-100",
    ]
    mixes = []
    for sid in smart_ids:
        pl = await MusicDB.get_smart_playlist(sid, username=u)
        if pl:
            mixes.append({
                "id": pl["id"], "name": pl["name"], "comment": pl.get("comment", ""),
                "song_count": pl.get("song_count", 0), "cover_art": pl.get("cover_art", ""),
            })
    # add top genres as mixes
    try:
        genres = await MusicDB.get_genres()
    except Exception:
        genres = []
    for g in (genres or [])[:6]:
        name = g.get("name") or g.get("_id")
        if not name:
            continue
        slug = str(name).lower().strip().replace(" ", "-")
        mixes.append({
            "id": f"smart-genre-{slug}",
            "name": f"{name} Mix",
            "comment": f"Tracks in {name}",
            "song_count": int(g.get("songCount") or g.get("count") or 0),
            "cover_art": "pl-smart-genre",
        })
    return {"mixes": mixes, "genres": genres[:20]}


@admin_api_router.get("/api/channels")
async def api_get_channels():
    from Backend.telegram.scanner import scan_manager
    channels = await MusicDB.get_channels()
    for ch in channels:
        cid = ch["channel_id"]
        ch["scan_progress"] = scan_manager.get_progress(cid)
    return channels


def _parse_channel_input(raw):
    import re
    s = str(raw).strip()
    if not s:
        return None, None
    c_match = re.search(r"t\.me/c/(\d+)", s)
    if c_match:
        return int(f"-100{c_match.group(1)}"), None

    u_match = re.search(r"t\.me/([a-zA-Z0-9_]+)", s)
    if u_match:
        return None, u_match.group(1)

    try:
        val = int(s)
        if val > 0 and len(s) >= 9:
            return int(f"-100{s}"), None
        return val, None
    except ValueError:
        pass

    return None, s.lstrip("@").strip()


@admin_api_router.post("/api/channels")
async def api_add_channel(request: Request):
    try:
        raw = await request.json()
    except Exception:
        raw = {}
    data = raw if isinstance(raw, dict) else {}
    channel_id_raw = data.get("channel_id") or data.get("identifier")
    if not channel_id_raw:
        raise HTTPException(status_code=400, detail="Missing channel_id or username")

    cid, uname = _parse_channel_input(channel_id_raw)
    title = str(data.get("title") or "").strip()
    username = str(data.get("username") or "").strip() or (uname or "")

    stream_bot = getattr(bot, "StreamBot", None)
    target = cid if cid is not None else (f"@{uname}" if uname else None)
    if stream_bot and getattr(stream_bot, "is_connected", False) and target:
        try:
            chat = await stream_bot.get_chat(target)
            cid = chat.id
            if not title and getattr(chat, "title", None):
                title = chat.title
            if not username and getattr(chat, "username", None):
                username = chat.username
        except Exception as e:
            if cid is None:
                raise HTTPException(
                    status_code=400,
                    detail=f"Could not resolve Telegram channel '{channel_id_raw}': {e}. Ensure the bot is added as an administrator to the channel, or enter the numeric channel ID.",
                )

    if cid is None:
        raise HTTPException(
            status_code=400,
            detail="Could not determine channel ID. Please provide a numeric ID (e.g. -1001737335544) or @username.",
        )

    if not title:
        title = f"Channel {cid}"

    doc = await MusicDB.add_channel(cid, title=title, username=username)

    from Backend.telegram.scanner import invalidate_channel_cache, scan_manager
    invalidate_channel_cache()

    start_scan = data.get("start_scan") or data.get("scan_now")
    if start_scan:
        import asyncio
        asyncio.create_task(scan_manager.start_scan(cid, resume=True))

    return {"status": "ok", "channel": doc, "scan_started": bool(start_scan)}


@admin_api_router.delete("/api/channels/{channel_id}")
async def api_delete_channel(channel_id: int):
    from Backend.telegram.scanner import invalidate_channel_cache, scan_manager
    scan_manager.cancel_scan(channel_id)
    success = await MusicDB.remove_channel(channel_id)
    invalidate_channel_cache()
    return {"status": "ok" if success else "not_found", "channel_id": channel_id}


@admin_api_router.post("/api/channels/{channel_id}/scan")
async def api_channel_scan(channel_id: int):
    from Backend.telegram.scanner import scan_manager
    res = await scan_manager.start_scan(channel_id, resume=True)
    return res


@admin_api_router.post("/api/channels/{channel_id}/pause")
async def api_channel_pause(channel_id: int):
    from Backend.telegram.scanner import scan_manager
    success = scan_manager.pause_scan(channel_id)
    return {"status": "paused" if success else "not_scanning", "channel_id": channel_id}


@admin_api_router.post("/api/channels/{channel_id}/cancel")
async def api_channel_cancel(channel_id: int):
    from Backend.telegram.scanner import scan_manager
    success = scan_manager.cancel_scan(channel_id)
    return {"status": "cancelled" if success else "not_found", "channel_id": channel_id}


@admin_api_router.get("/api/channels/scan_status")
async def api_scan_status():
    from Backend.telegram.scanner import scan_manager
    return scan_manager.get_all_progress()


@admin_api_router.get("/api/clients")
async def api_get_clients():
    from Backend.telegram.clients import get_clients_status
    return get_clients_status()


SETTINGS_PUBLIC_KEYS = (
    "subsonic_user",
    "base_url",
    "streaming_chunk_size_kb",
    "prefetch_chunks",
    "multi_tokens",
)


def _redacted_settings(settings: Dict[str, Any]) -> Dict[str, Any]:
    """Never expose stored credentials or the encryption key through the console."""
    return {key: settings.get(key, "") for key in SETTINGS_PUBLIC_KEYS}


@admin_api_router.get("/api/settings")
async def api_get_settings():
    return _redacted_settings(await MusicDB.get_settings())


@admin_api_router.post("/api/settings")
async def api_update_settings(request: Request):
    try:
        data = _require_json_dict(await request.json())
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")

    current_user, current_pass = get_effective_subsonic_creds()
    submitted_user = (
        str(data.get("subsonic_user") or "").strip() if "subsonic_user" in data else ""
    )
    submitted_pass = (
        str(data.get("subsonic_pass") or "").strip() if "subsonic_pass" in data else ""
    )
    if "subsonic_user" in data and not submitted_user:
        raise HTTPException(status_code=400, detail="Subsonic username cannot be empty")
    if "subsonic_pass" in data and not submitted_pass:
        raise HTTPException(status_code=400, detail="Subsonic password cannot be empty")
    effective_user = submitted_user or current_user
    user_changed = bool(submitted_user and submitted_user.lower() != str(current_user or "").strip().lower())
    password_changed = bool(submitted_pass and submitted_pass != current_pass)

    if password_changed:
        strong, reason = validate_subsonic_password_strength(submitted_pass)
        if not strong:
            raise HTTPException(
                status_code=400, detail=reason or "Subsonic password is not strong enough"
            )
    if password_changed or user_changed:
        # Credentials minted under the previous username/password must die before
        # the update is stored. De-duplicate case-insensitively so one owner is retired once.
        owners = dict.fromkeys(
            str(name).strip().lower()
            for name in (current_user, effective_user)
            if str(name).strip()
        )
        for owner in owners:
            try:
                await MusicDB.delete_user_sessions(owner)
                await MusicDB.deactivate_tokens_for_username(owner)
            except Exception as exc:
                LOGGER.error(
                    f"Settings update aborted for {owner}: credential revocation failed: "
                    f"{type(exc).__name__}"
                )
                raise HTTPException(
                    status_code=500,
                    detail="Unable to revoke existing credentials; settings were not saved",
                )

    updated = await MusicDB.update_settings(data)

    # If multi_tokens updated, hot-reload auxiliary clients
    if "multi_tokens" in data:
        from Backend.telegram.clients import reload_multi_token_clients
        await reload_multi_token_clients(data["multi_tokens"])

    return {"status": "ok", "settings": _redacted_settings(updated)}


@admin_api_router.post("/api/scan")
async def api_trigger_scan():
    from Backend.telegram.scanner import scan_manager
    channels = await MusicDB.get_channels()
    results = []
    for ch in channels:
        if ch.get("is_active", True):
            r = await scan_manager.start_scan(ch["channel_id"], resume=True)
            results.append(r)
    return {"status": "scans_started", "channels": results}


@admin_api_router.post("/api/scan/clear")
async def api_clear_scan_database(request: Request):
    """Clear all scanned tracks, albums, artists, and reset channel scan cursors."""
    from Backend.telegram.scanner import scan_manager
    try:
        raw = await request.json()
    except Exception:
        raw = {}
    data = raw if isinstance(raw, dict) else {}

    channel_id = data.get("channel_id")
    if channel_id:
        try:
            cid = int(channel_id)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid channel_id")
        scan_manager.reset_channel_progress(cid)
        res = await MusicDB.clear_scan_database(channel_id=cid)
        return res

    # Clear all channels
    scan_manager.reset_all_progress()
    res = await MusicDB.clear_scan_database()
    return res


@admin_api_router.post("/api/channels/{channel_id}/clear")
async def api_clear_channel_scan(channel_id: int):
    """Clear scanned tracks and reset scan cursor for a specific channel."""
    from Backend.telegram.scanner import scan_manager
    scan_manager.reset_channel_progress(channel_id)
    res = await MusicDB.clear_scan_database(channel_id=channel_id)
    return res


@stream_api_router.api_route("/api/stream/{track_id}", methods=["GET", "HEAD"])
async def api_stream_audio(
    request: Request,
    track_id: str,
    range_header: Optional[str] = Header(None, alias="Range"),
):
    if not bot.streamer:
        raise HTTPException(
            status_code=503,
            detail="Telegram streaming engine is not initialized. Please verify Telegram bot credentials.",
        )

    track = await MusicDB.get_track(track_id)
    if not track:
        raise HTTPException(status_code=404, detail="Track not found")

    try:
        file_size = max(0, int(track.get("size") or 0))
    except (TypeError, ValueError):
        file_size = 0
    has_range = bool(range_header and file_size > 0)
    if file_size > 0:
        start, end = parse_range_header(range_header or "", file_size)
        req_len = end - start + 1
    else:
        start, end = 0, 0
        req_len = None

    mime = normalize_audio_mime(track.get("file_name", "audio.mp3"), track.get("mime_type"))
    file_name = track.get("file_name", "audio.mp3")

    allowed_origin = _allowed_cors_origin(request)
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Type": mime,
        "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
        "Access-Control-Allow-Headers": "Range, Content-Type, Accept, Authorization, X-API-Token",
        "Access-Control-Expose-Headers": "Content-Length, Content-Range, Accept-Ranges",
        "Content-Disposition": safe_content_disposition(file_name, "inline"),
        "Cache-Control": "private, max-age=3600",
    }
    if allowed_origin:
        headers["Access-Control-Allow-Origin"] = allowed_origin
        headers["Access-Control-Allow-Credentials"] = "true"
        headers["Vary"] = "Origin"
    if req_len is not None:
        headers["Content-Length"] = str(req_len)
    if has_range:
        headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"

    if request.method == "HEAD":
        return Response(status_code=206 if has_range else 200, headers=headers, media_type=mime)

    client_ip = extract_client_ip(request)
    client_name = detect_client_app(user_agent=request.headers.get("user-agent", ""))
    client_device = detect_client_device(request.headers.get("user-agent", ""))
    stream_user = (
        request.session.get("username")
        or (getattr(request.state, "token", {}).get("username") if hasattr(request.state, "token") and isinstance(getattr(request.state, "token", None), dict) else None)
        or request.query_params.get("u")
        or "anonymous"
    )

    token_obj = getattr(request.state, "token", None)
    token_value = getattr(request.state, "token_value", "") or (
        token_obj.get("token", "") if isinstance(token_obj, dict) else ""
    )
    token_owner = (
        str(token_obj.get("username") or token_obj.get("owner") or "")
        if isinstance(token_obj, dict)
        else ""
    ) or stream_user
    # A prior layer may already have reserved (e.g. a pre-reserved stream);
    # never reserve twice for the same token-backed request.
    reserved_bytes = int(getattr(request.state, "token_reserved_bytes", 0) or 0)
    reserved_at = float(getattr(request.state, "token_reserved_at", 0.0) or 0.0)

    # Reservation happens only after the engine and track checks above, so a
    # 503/404 never consumes a token's quota. It still happens before any data
    # is sent, keeping concurrent streams from oversubscribing the quota.
    if token_value and not reserved_bytes:
        reserve = req_len if req_len and req_len > 0 else UNKNOWN_STREAM_RESERVE_BYTES
        allowed, reason = await MusicDB.check_and_reserve_token_quota(token_value, reserve)
        if not allowed:
            raise quota_denial(reason)
        reserved_bytes = reserve
        reserved_at = time.time()
        request.state.token_reserved_bytes = reserved_bytes
        request.state.token_reserved_at = reserved_at

    reservation_settled = False
    # One stable idempotency key for this reservation. An ambiguous write that
    # committed before raising must not be applied a second time on retry.
    settlement_id = secrets.token_hex(16)

    async def settle_reservation(streamed: int) -> None:
        """Charge a reservation at most once, even if setup and stream both fail."""
        nonlocal reservation_settled
        if reservation_settled or not token_value:
            return
        reservation_settled = True
        # A transient database error must not turn a finished stream into a
        # failed or truncated response. Retry once, then make the loss visible:
        # a DEBUG-only log leaves operators unaware of leaked quota.
        for attempt in range(2):
            try:
                await MusicDB.record_token_usage(
                    token_value,
                    streamed,
                    reserved_bytes=reserved_bytes,
                    reserved_at=reserved_at,
                    settlement_id=settlement_id,
                )
                return
            except Exception as exc:
                if attempt == 0:
                    continue
                # Log the owner and counts only: the raw token is a credential.
                LOGGER.error(
                    f"Failed to settle stream token quota after retry: "
                    f"token_owner={token_owner} streamed_bytes={streamed} "
                    f"reserved_bytes={reserved_bytes} settlement_id={settlement_id} "
                    f"error={type(exc).__name__}"
                )

    try:
        stream_id = StreamMonitor.create_stream_session(
            track=track,
            client_ip=client_ip,
            client_name=client_name,
            client_device=client_device,
            range_start=start,
            range_end=end if end > 0 else file_size,
            total_size=file_size,
            username=stream_user,
        )

        generator = bot.streamer.stream_range(
            chat_id=track["channel_id"],
            message_id=track["message_id"],
            start_byte=start,
            end_byte=end if end > 0 else (file_size - 1 if file_size > 0 else 0),
            stream_id=stream_id,
        )

        async def metered_generator():
            streamed = 0
            try:
                async for chunk in generator:
                    if isinstance(chunk, (bytes, bytearray, memoryview)):
                        streamed += len(chunk)
                    yield chunk
            finally:
                await settle_reservation(streamed)

        status_code = 206 if has_range else 200
        response = StreamingResponse(
            metered_generator(), status_code=status_code, headers=headers, media_type=mime
        )
    except Exception:
        # Setup failed after the quota was reserved; release it immediately so
        # a failed stream does not strand bytes against the token's quota.
        await settle_reservation(0)
        raise

    return response


@stream_api_router.options("/api/stream/{track_id}")
async def options_stream_audio(request: Request, track_id: str):
    headers = {
        "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
        "Access-Control-Allow-Headers": "Range, Content-Type, Accept, Authorization, X-API-Token",
        "Access-Control-Expose-Headers": "Content-Length, Content-Range, Accept-Ranges",
    }
    allowed_origin = _allowed_cors_origin(request)
    if allowed_origin:
        headers["Access-Control-Allow-Origin"] = allowed_origin
        headers["Access-Control-Allow-Credentials"] = "true"
    return Response(status_code=200, headers=headers)


# --- Live Stream Monitor & Telemetry Endpoints ---

@admin_api_router.get("/api/streams/active")
async def api_get_active_streams():
    """Return list of real-time active audio streams."""
    return StreamMonitor.get_active_streams()


@admin_api_router.get("/api/streams/recent")
async def api_get_recent_streams(limit: int = 15):
    """Return recently finished or disconnected playback sessions."""
    return StreamMonitor.get_recent_streams(limit=limit)


@admin_api_router.get("/api/analytics/summary")
async def api_get_analytics_summary():
    """Return aggregated audio playback analytics and bandwidth stats."""
    summary = await MusicDB.get_analytics_summary()
    summary["active_streams_count"] = len(StreamMonitor.get_active_streams())
    return summary


# --- Metadata & Lyrics Endpoints ---

@api_router.get("/api/tracks/{track_id}/lyrics")
async def api_get_lyrics(track_id: str):
    """Fetch synchronized LRC or plain lyrics for a track."""
    track = await MusicDB.get_track(track_id)
    if not track:
        raise HTTPException(status_code=404, detail="Track not found")
    return await LyricsEngine.get_lyrics(
        artist=track.get("artist_name", ""),
        title=track.get("title", ""),
        album=track.get("album_name", ""),
        duration=track.get("duration", 0),
    )


@api_router.get("/api/artists/{artist_id}/info")
async def api_get_artist_info(artist_id: str):
    """Fetch enriched artist biography, MusicBrainz ID, and photo."""
    artist = await MusicDB.get_artist(artist_id)
    if not artist:
        raise HTTPException(status_code=404, detail="Artist not found")
    details = await MetadataEngine.get_artist_details(artist["name"])
    details["artist"] = artist
    return details


@api_router.get("/api/albums/{album_id}/info")
async def api_get_album_info(album_id: str):
    """Fetch enriched album notes, release date, and high-res cover art."""
    album = await MusicDB.get_album(album_id)
    if not album:
        raise HTTPException(status_code=404, detail="Album not found")
    details = await MetadataEngine.get_album_details(album["title"], album.get("artist_name", ""))
    details["album"] = album
    return details


# --- Home Feed ---

@api_router.get("/api/home")
async def api_get_home():
    """Return aggregated home feed: Recently Added, Top Albums, Popular Artists, FLAC Showcase."""
    return await MusicDB.get_home_feed()


# --- Playlists Endpoints (Ported for Web Player) ---

async def _require_playlist_access(
    request: Request, playlist_id: str, *, for_write: bool = False
) -> Dict[str, Any]:
    """Only the owner (or an admin) may change a playlist; reads may be public."""
    caller = session_username(request)
    admin = is_admin(request)
    pl = await MusicDB.get_playlist(playlist_id, None if admin else caller)
    if not pl:
        raise HTTPException(status_code=404, detail="Playlist not found")
    owner = str(pl.get("owner") or "").strip().lower()
    if owner == caller or admin or (not for_write and bool(pl.get("public"))):
        return pl
    raise HTTPException(status_code=403, detail="You do not have permission to access this playlist")


@api_router.get("/api/playlists")
async def api_get_playlists(request: Request):
    user = request.session.get("username", "admin")
    return await MusicDB.get_playlists(owner=user)


@api_router.post("/api/playlists")
async def api_create_playlist(request: Request):
    try:
        data = _require_json_dict(await request.json())
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")
    name = (data.get("name") or "").strip() if isinstance(data.get("name"), str) else ""
    if not name:
        raise HTTPException(status_code=400, detail="Playlist name is required")
    raw_song_ids = data.get("song_ids", [])
    if isinstance(raw_song_ids, str):
        raw_song_ids = [raw_song_ids]
    elif not isinstance(raw_song_ids, list) or not all(isinstance(s, str) for s in raw_song_ids):
        raise HTTPException(status_code=400, detail="Invalid song_ids")
    public_val = _normalize_role_bool(data["public"], "public") if "public" in data else True
    # Playlist lookups normalize owners with lower().strip(); persist the same
    # form so mixed-case session names can still find their private playlists.
    user = str(request.session.get("username") or "admin").strip().lower()
    pl_id = await MusicDB.create_playlist(
        name=name,
        song_ids=raw_song_ids,
        comment=str(data.get("comment") or ""),
        owner=user,
        public=public_val,
    )
    doc = await MusicDB.get_playlist(pl_id)
    return {"status": "ok", "playlist": doc}


@api_router.get("/api/playlists/smart/{smart_id}")
async def api_get_smart_playlist(smart_id: str, request: Request):
    user = request.session.get("username", "admin")
    pl = await MusicDB.get_smart_playlist(smart_id, username=user)
    if not pl:
        raise HTTPException(status_code=404, detail="Smart playlist not found")
    return pl


@api_router.get("/api/playlists/{playlist_id}")
async def api_get_playlist_detail(playlist_id: str, request: Request):
    pl = await _require_playlist_access(request, playlist_id)
    track_ids = pl.get("tracks", [])
    tracks = await MusicDB.get_tracks_by_ids(track_ids)
    pl["track_list"] = tracks
    return pl


@api_router.put("/api/playlists/{playlist_id}")
async def api_update_playlist(playlist_id: str, request: Request):
    await _require_playlist_access(request, playlist_id, for_write=True)
    try:
        data = _require_json_dict(await request.json())
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")
    public_val = _normalize_role_bool(data["public"], "public") if "public" in data else None
    ok = await MusicDB.update_playlist(
        playlist_id=playlist_id,
        name=data.get("name"),
        comment=data.get("comment"),
        public=public_val,
        owner=None if is_admin(request) else session_username(request),
    )
    if not ok:
        raise HTTPException(status_code=404, detail="Playlist not found")
    return {"status": "ok"}


@api_router.post("/api/playlists/{playlist_id}/tracks")
async def api_add_playlist_tracks(playlist_id: str, request: Request):
    await _require_playlist_access(request, playlist_id, for_write=True)
    try:
        data = _require_json_dict(await request.json())
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")
    song_ids = data.get("song_ids", [])
    if isinstance(song_ids, str):
        song_ids = [song_ids]
    elif not isinstance(song_ids, list) or not all(isinstance(s, str) for s in song_ids):
        raise HTTPException(status_code=400, detail="Invalid song_ids")
    ok = await MusicDB.update_playlist(
        playlist_id=playlist_id,
        song_ids_to_add=song_ids,
        owner=None if is_admin(request) else session_username(request),
    )
    if not ok:
        raise HTTPException(status_code=404, detail="Playlist not found")
    return {"status": "ok", "added_count": len(song_ids)}


@api_router.delete("/api/playlists/{playlist_id}/tracks/{track_index}")
async def api_remove_playlist_track(playlist_id: str, track_index: int, request: Request):
    await _require_playlist_access(request, playlist_id, for_write=True)
    ok = await MusicDB.update_playlist(
        playlist_id=playlist_id,
        song_indices_to_remove=[track_index],
        owner=None if is_admin(request) else session_username(request),
    )
    if not ok:
        raise HTTPException(status_code=404, detail="Playlist not found")
    return {"status": "ok"}


@api_router.delete("/api/playlists/{playlist_id}")
async def api_delete_playlist(playlist_id: str, request: Request):
    await _require_playlist_access(request, playlist_id, for_write=True)
    ok = await MusicDB.delete_playlist(
        playlist_id, owner=None if is_admin(request) else session_username(request)
    )
    if not ok:
        raise HTTPException(status_code=404, detail="Playlist not found")
    return {"status": "ok"}


# --- Starred / Favorites ---

@api_router.get("/api/starred")
async def api_get_starred(request: Request):
    user = str(request.session.get("username") or "admin").strip().lower()
    return await MusicDB.get_starred(user)


@api_router.post("/api/starred")
async def api_star_item(request: Request):
    try:
        data = _require_json_dict(await request.json())
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")
    user = str(request.session.get("username") or "admin").strip().lower()
    sid = _require_optional_str(data.get("song_id"), "song_id")
    aid = _require_optional_str(data.get("album_id"), "album_id")
    arid = _require_optional_str(data.get("artist_id"), "artist_id")
    await MusicDB.star_items(
        username=user,
        song_ids=[sid] if sid else None,
        album_ids=[aid] if aid else None,
        artist_ids=[arid] if arid else None,
    )
    return {"status": "ok", "starred": True}


@api_router.delete("/api/starred")
async def api_unstar_item(request: Request):
    try:
        data = _require_json_dict(await request.json())
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")
    user = str(request.session.get("username") or "admin").strip().lower()
    sid = _require_optional_str(data.get("song_id"), "song_id")
    aid = _require_optional_str(data.get("album_id"), "album_id")
    arid = _require_optional_str(data.get("artist_id"), "artist_id")
    await MusicDB.unstar_items(
        username=user,
        song_ids=[sid] if sid else None,
        album_ids=[aid] if aid else None,
        artist_ids=[arid] if arid else None,
    )
    return {"status": "ok", "starred": False}


# --- API Tokens & Quota Management ---

def _token_number(value: Any, field: str) -> float:
    try:
        number = float(value if value not in (None, "") else 0)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail=f"Invalid {field}")
    if not math.isfinite(number) or number < 0:
        raise HTTPException(status_code=400, detail=f"Invalid {field}")
    return number


@admin_api_router.get("/api/tokens")
async def api_list_tokens():
    return await MusicDB.get_api_tokens()


@admin_api_router.post("/api/tokens")
async def api_create_token(request: Request):
    try:
        data = _require_json_dict(await request.json())
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    raw_name = data.get("name")
    name = raw_name.strip() if isinstance(raw_name, str) else ""
    if not name:
        raise HTTPException(status_code=400, detail="Token name is required")

    raw_user = data.get("username", "admin")
    token_user = raw_user.strip() if isinstance(raw_user, str) else ""
    if not token_user:
        raise HTTPException(status_code=400, detail="Username is required")

    is_admin_flag = (
        _normalize_role_bool(data["is_admin"], "is_admin")
        if "is_admin" in data
        else False
    )

    expires_days = _token_number(data.get("expires_days"), "expiration")
    daily_limit_gb = _token_number(data.get("daily_limit_gb"), "daily limit")
    monthly_limit_gb = _token_number(data.get("monthly_limit_gb"), "monthly limit")
    if expires_days > 3650:
        raise HTTPException(status_code=400, detail="Expiration must be between 0 and 3650 days")

    expires_at = time.time() + (expires_days * 86400) if expires_days > 0 else None
    token_doc = await MusicDB.create_api_token(
        name=name,
        username=token_user,
        daily_limit_gb=daily_limit_gb,
        monthly_limit_gb=monthly_limit_gb,
        expires_at=expires_at,
        is_admin=is_admin_flag,
    )
    return {"status": "ok", "token": token_doc}


@admin_api_router.delete("/api/tokens/id/{token_id}")
async def api_delete_token_by_id(token_id: str):
    ok = await MusicDB.delete_api_token_by_id(token_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Token not found")
    return {"status": "ok"}


@admin_api_router.delete("/api/tokens/{token_str}")
async def api_delete_token(token_str: str):
    ok = await MusicDB.delete_api_token(token_str)
    if not ok:
        raise HTTPException(status_code=404, detail="Token not found")
    return {"status": "ok"}


# --- Multi-User Management (Subsonic Accounts) ---

_ROLE_TRUE_VALUES = frozenset({"true", "1", "yes", "on"})
_ROLE_FALSE_VALUES = frozenset({"false", "0", "no", "off"})


def _normalize_role_bool(value: Any, field: str) -> bool:
    """Accept explicit UI strings but persist only a real boolean."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().casefold()
        if normalized in _ROLE_TRUE_VALUES:
            return True
        if normalized in _ROLE_FALSE_VALUES:
            return False
    raise HTTPException(status_code=400, detail=f"Invalid {field} value")


def _normalize_role_flags(data: Dict[str, Any]) -> None:
    for field in (
        "adminRole", "settingsRole", "scrobblingEnabled", "downloadRole",
        "uploadRole", "playlistRole", "coverArtRole", "commentRole",
        "podcastRole", "streamRole", "jukeboxRole", "shareRole",
    ):
        if field in data:
            data[field] = _normalize_role_bool(data[field], field)


@admin_api_router.get("/api/users")
async def api_list_users():
    return await MusicDB.get_users()


@admin_api_router.post("/api/users")
async def api_create_user(request: Request):
    try:
        data = _require_json_dict(await request.json())
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    username = (data.get("username") or "").strip() if isinstance(data.get("username"), str) else ""
    password = (data.get("password") or "").strip() if isinstance(data.get("password"), str) else ""
    if not username or not password:
        raise HTTPException(status_code=400, detail="Username and password are required")
    data["username"] = username
    data["password"] = password
    _normalize_role_flags(data)
    confirm_password = (
        str(data["confirm_password"])
        if "confirm_password" in data and data["confirm_password"] is not None
        else password
    )
    _validate_new_password(password, confirm_password)

    try:
        created = await MusicDB.create_user(data)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc) or "Username already exists")
    from Backend.subsonic.auth import cache_user
    user_doc = await MusicDB.get_user(created)
    if user_doc:
        cache_user(user_doc)
    return {"status": "ok", "username": created}


@admin_api_router.put("/api/users/{username}")
async def api_update_user(username: str, request: Request):
    try:
        data = _require_json_dict(await request.json())
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    _normalize_role_flags(data)
    password = str(data.get("password") or "") if "password" in data else ""
    if password:
        confirm_password = (
            str(data["confirm_password"])
            if "confirm_password" in data and data["confirm_password"] is not None
            else password
        )
        _validate_new_password(password, confirm_password)

    before = await MusicDB.get_user(username)
    roles_changed = any(
        field in data and bool(data[field]) != bool((before or {}).get(field, False))
        for field in ("adminRole", "settingsRole")
    )
    explicit_demotion = "adminRole" in data and not bool(data["adminRole"])
    admin_demoted = explicit_demotion and bool((before or {}).get("adminRole", False))
    password_changed = bool(password)
    if password_changed and before:
        stored = str(before.get("password_hash") or "")
        old_password = str(before.get("password") or "")
        if (stored and verify_password(password, stored)) or (
            old_password and safe_str_compare(password, old_password)
        ):
            password_changed = False

    async def revoke_existing_credentials() -> None:
        """Retire credentials derived from the old secret before any write."""
        if password_changed:
            # Tokens issued under the previous password stay valid credentials
            # until explicitly deactivated, even after every session is deleted.
            try:
                await MusicDB.deactivate_tokens_for_username(username)
            except Exception as exc:
                LOGGER.error(
                    f"User update aborted for {username}: token revocation failed: "
                    f"{type(exc).__name__}"
                )
                raise HTTPException(
                    status_code=500,
                    detail="Unable to revoke existing tokens; password was not changed",
                )
        if "password" in data or roles_changed:
            # Old cookies still carry the previous is_admin/password state;
            # invalidate server-side sessions except the caller's own.
            try:
                await MusicDB.delete_user_sessions(
                    username, except_session_id=current_session_id(request)
                )
            except Exception as exc:
                LOGGER.error(
                    f"User update aborted for {username}: session revocation failed: "
                    f"{type(exc).__name__}"
                )
                raise HTTPException(
                    status_code=500,
                    detail="Unable to revoke existing sessions; password was not changed",
                )
        if admin_demoted:
            # Revoking sessions is not enough: admin API tokens would otherwise
            # keep elevated privileges after the user loses adminRole.
            try:
                await MusicDB.revoke_admin_tokens(username)
            except Exception as exc:
                LOGGER.error(
                    f"User update aborted for {username}: admin token revocation failed: "
                    f"{type(exc).__name__}"
                )
                raise HTTPException(
                    status_code=500,
                    detail="Unable to revoke existing admin tokens; password was not changed",
                )

    # For an existing user the write happens here, so revocation must precede
    # it: a failed deactivation must never leave the new password protected by
    # tokens minted under the old one.
    if before is not None:
        await revoke_existing_credentials()

    try:
        ok = await MusicDB.update_user(username, data)
    except Exception as exc:
        LOGGER.error(f"User update failed for {username}: {type(exc).__name__}")
        if password_changed:
            raise HTTPException(
                status_code=500,
                detail="Password could not be saved; existing tokens were revoked",
            )
        raise

    docless_demotion = False
    if not ok:
        # An env-only admin has no user document to update. An explicit
        # demotion must still stick: persist a passwordless non-admin doc so
        # already-issued admin tokens cannot keep using the env fallback.
        if before is not None or not explicit_demotion:
            raise HTTPException(status_code=404, detail="User not found")
        created = await MusicDB.ensure_local_user_document(
            username, {"adminRole": False, "username": username}
        )
        if not created:
            raise HTTPException(status_code=404, detail="User not found")
        ok = True
        admin_demoted = True
        roles_changed = True
        docless_demotion = True
        # The first update found no document, so no password was stored by it.
        # Revoke before the retry actually writes the supplied password.
        await revoke_existing_credentials()

    if docless_demotion and password:
        try:
            stored_ok = await MusicDB.update_user(username, data)
        except Exception as exc:
            LOGGER.error(f"Password write failed for {username}: {type(exc).__name__}")
            raise HTTPException(
                status_code=500,
                detail="Password could not be saved; existing tokens were revoked",
            )
        if not stored_ok:
            raise HTTPException(
                status_code=500,
                detail="Password could not be saved; existing tokens were revoked",
            )

    user_doc = await MusicDB.get_user(username)
    if user_doc:
        cache_user(user_doc)
    return {"status": "ok"}


@admin_api_router.delete("/api/users/{username}")
async def api_delete_user(username: str):
    ok = await MusicDB.delete_user(username)
    if not ok:
        raise HTTPException(status_code=404, detail="User not found")
    from Backend.subsonic.auth import uncache_user
    uncache_user(username)
    return {"status": "ok"}


web_router.include_router(api_router)
web_router.include_router(admin_api_router)
web_router.include_router(stream_api_router)

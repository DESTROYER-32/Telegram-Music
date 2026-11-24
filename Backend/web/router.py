import io
import math
import os
import time
from typing import Any, Dict, Optional
from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, StreamingResponse
from fastapi.templating import Jinja2Templates
from PIL import Image, ImageOps, UnidentifiedImageError

from Backend.config import Config
from Backend.database.db import MusicDB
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


async def session_is_valid(request: Request) -> bool:
    if not is_authenticated(request):
        return False
    return await MusicDB.is_session_valid(current_session_id(request), session_username(request))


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
):
    session = await MusicDB.create_session(
        username,
        is_admin=is_admin_user,
        auth_method=auth_method,
        ip=request.client.host if request.client else "",
        user_agent=request.headers.get("user-agent", ""),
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


async def require_stream_access(request: Request):
    if request.method == "OPTIONS":
        return True

    if is_authenticated(request) and await session_is_valid(request):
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
            raise HTTPException(status_code=429, detail=f"Bandwidth quota exceeded: {reason}")
        raise HTTPException(status_code=401, detail="Invalid API token")

    # 2. Subsonic Query Param Check
    u = request.query_params.get("u")
    p = request.query_params.get("p")
    t = request.query_params.get("t")
    s = request.query_params.get("s")
    if u and (p or (t and s)):
        from Backend.subsonic.auth import verify_subsonic_auth_async
        client_ip = extract_client_ip(request)
        if await verify_subsonic_auth_async(u=u, p=p, t=t, s=s, client_ip=client_ip):
            return True

    raise HTTPException(status_code=401, detail="Authentication required")


async def is_admin_request(request: Request) -> bool:
    # 1. Session admin check
    if is_admin(request) and await session_is_valid(request):
        return True

    # 2. Check X-API-Token or Bearer Authorization token with admin privilege
    token = request.headers.get("X-API-Token")
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        token = auth_header[7:].strip()
    if not token:
        token = request.query_params.get("token")

    if token:
        # verify_token_access enforces expiry and bandwidth quotas for admin
        # tokens too; get_api_token alone only proved the token existed.
        result = await MusicDB.verify_token_access(token)
        if result.get("valid"):
            tok_doc = result.get("token") or await MusicDB.get_api_token(token)
            if tok_doc and tok_doc.get("is_admin"):
                return True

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


@web_router.get("/login", response_class=HTMLResponse)
async def login_get(request: Request):
    if is_authenticated(request):
        if await session_is_valid(request):
            target = "/" if is_admin(request) else "/player"
            return RedirectResponse(url=target, status_code=302)
        request.session.clear()
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={"is_authenticated": False, "is_admin": False, "error": None},
    )


@web_router.post("/login", response_class=HTMLResponse)
async def login_post(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
):
    client_ip = extract_client_ip(request)
    if is_ip_rate_limited(client_ip):
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={"is_authenticated": False, "is_admin": False, "error": "Too many failed attempts. Please try again later."},
            status_code=429,
        )

    expected_user, expected_pass = get_effective_subsonic_creds()
    clean_username = username.strip()
    clean_password = password.strip()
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
        user_is_admin = bool(fresh_user.get("adminRole", False))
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
        record_auth_success(client_ip)
        await _start_web_session(request, clean_username, is_admin_user=True, auth_method="environment")
        return RedirectResponse(url="/", status_code=302)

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
        )
        return RedirectResponse(url="/" if token_is_admin else "/player", status_code=302)

    record_auth_failure(client_ip)
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={"is_authenticated": False, "is_admin": False, "error": "Invalid username or password."},
        status_code=401,
    )


@web_router.get("/logout")
async def logout(request: Request):
    await MusicDB.delete_session(current_session_id(request))
    request.session.clear()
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
    confirm_password = str(data.get("confirm_password") or new_password)
    _validate_new_password(new_password, confirm_password)

    username = session_username(request)
    await _verify_current_password(username, current_password)
    if verify_password(new_password, current_password):
        raise HTTPException(status_code=400, detail="Choose a password different from the current one")

    await MusicDB.set_user_password(
        username,
        new_password,
        is_admin=is_admin(request),
        create_if_missing=True,
    )
    await MusicDB.delete_user_sessions(username, except_session_id=current_session_id(request))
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
        data = await request.json()
    except Exception:
        data = {}
    channel_id_raw = data.get("channel_id") or data.get("identifier")
    if not channel_id_raw:
        raise HTTPException(status_code=400, detail="Missing channel_id or username")

    cid, uname = _parse_channel_input(channel_id_raw)
    title = data.get("title", "").strip()
    username = data.get("username", "").strip() or (uname or "")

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


@admin_api_router.get("/api/settings")
async def api_get_settings():
    settings = await MusicDB.get_settings()
    # Never expose stored credentials or the encryption key through the console.
    return {
        key: settings.get(key, "")
        for key in (
            "subsonic_user",
            "base_url",
            "streaming_chunk_size_kb",
            "prefetch_chunks",
            "multi_tokens",
        )
    }


@admin_api_router.post("/api/settings")
async def api_update_settings(request: Request):
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")

    updated = await MusicDB.update_settings(data)

    # If multi_tokens updated, hot-reload auxiliary clients
    if "multi_tokens" in data:
        from Backend.telegram.clients import reload_multi_token_clients
        await reload_multi_token_clients(data["multi_tokens"])

    return {"status": "ok", "settings": updated}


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
        data = await request.json()
    except Exception:
        data = {}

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

    file_size = track.get("size", 0)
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
        "Cache-Control": "public, max-age=3600",
    }
    if allowed_origin:
        headers["Access-Control-Allow-Origin"] = allowed_origin
        headers["Access-Control-Allow-Credentials"] = "true"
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

    # Record token usage asynchronously if streaming via access token
    token_obj = getattr(request.state, "token", None)
    token_value = getattr(request.state, "token_value", "") or (token_obj or {}).get("token", "")
    if token_obj and token_value and req_len:
        import asyncio
        asyncio.create_task(MusicDB.record_token_usage(token_value, req_len))

    status_code = 206 if has_range else 200
    return StreamingResponse(generator, status_code=status_code, headers=headers, media_type=mime)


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

async def _require_playlist_access(request: Request, playlist_id: str) -> Dict[str, Any]:
    """Only the owner (or an admin) may read or change a playlist."""
    pl = await MusicDB.get_playlist(playlist_id)
    if not pl:
        raise HTTPException(status_code=404, detail="Playlist not found")
    owner = str(pl.get("owner") or "").strip().lower()
    if owner == session_username(request) or is_admin(request):
        return pl
    raise HTTPException(status_code=403, detail="You do not have permission to access this playlist")


@api_router.get("/api/playlists")
async def api_get_playlists(request: Request):
    user = request.session.get("username", "admin")
    return await MusicDB.get_playlists(owner=user)


@api_router.post("/api/playlists")
async def api_create_playlist(request: Request):
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")
    name = (data.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Playlist name is required")
    user = request.session.get("username", "admin")
    pl_id = await MusicDB.create_playlist(
        name=name,
        song_ids=data.get("song_ids", []),
        comment=data.get("comment", ""),
        owner=user,
        public=bool(data.get("public", True)),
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
    await _require_playlist_access(request, playlist_id)
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")
    ok = await MusicDB.update_playlist(
        playlist_id=playlist_id,
        name=data.get("name"),
        comment=data.get("comment"),
        public=data.get("public"),
    )
    if not ok:
        raise HTTPException(status_code=404, detail="Playlist not found")
    return {"status": "ok"}


@api_router.post("/api/playlists/{playlist_id}/tracks")
async def api_add_playlist_tracks(playlist_id: str, request: Request):
    await _require_playlist_access(request, playlist_id)
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")
    song_ids = data.get("song_ids", [])
    if isinstance(song_ids, str):
        song_ids = [song_ids]
    ok = await MusicDB.update_playlist(playlist_id=playlist_id, song_ids_to_add=song_ids)
    if not ok:
        raise HTTPException(status_code=404, detail="Playlist not found")
    return {"status": "ok", "added_count": len(song_ids)}


@api_router.delete("/api/playlists/{playlist_id}/tracks/{track_index}")
async def api_remove_playlist_track(playlist_id: str, track_index: int, request: Request):
    await _require_playlist_access(request, playlist_id)
    ok = await MusicDB.update_playlist(playlist_id=playlist_id, song_indices_to_remove=[track_index])
    if not ok:
        raise HTTPException(status_code=404, detail="Playlist not found")
    return {"status": "ok"}


@api_router.delete("/api/playlists/{playlist_id}")
async def api_delete_playlist(playlist_id: str, request: Request):
    await _require_playlist_access(request, playlist_id)
    ok = await MusicDB.delete_playlist(playlist_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Playlist not found")
    return {"status": "ok"}


# --- Starred / Favorites ---

@api_router.get("/api/starred")
async def api_get_starred(request: Request):
    user = request.session.get("username", "admin")
    return await MusicDB.get_starred(user)


@api_router.post("/api/starred")
async def api_star_item(request: Request):
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")
    user = request.session.get("username", "admin")
    sid = data.get("song_id")
    aid = data.get("album_id")
    arid = data.get("artist_id")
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
        data = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")
    user = request.session.get("username", "admin")
    sid = data.get("song_id")
    aid = data.get("album_id")
    arid = data.get("artist_id")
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
        data = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    name = (data.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Token name is required")

    expires_days = _token_number(data.get("expires_days"), "expiration")
    daily_limit_gb = _token_number(data.get("daily_limit_gb"), "daily limit")
    monthly_limit_gb = _token_number(data.get("monthly_limit_gb"), "monthly limit")
    if expires_days > 3650:
        raise HTTPException(status_code=400, detail="Expiration must be between 0 and 3650 days")

    expires_at = time.time() + (expires_days * 86400) if expires_days > 0 else None
    token_doc = await MusicDB.create_api_token(
        name=name,
        username=data.get("username", "admin"),
        daily_limit_gb=daily_limit_gb,
        monthly_limit_gb=monthly_limit_gb,
        expires_at=expires_at,
        is_admin=bool(data.get("is_admin", False)),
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

@admin_api_router.get("/api/users")
async def api_list_users():
    return await MusicDB.get_users()


@admin_api_router.post("/api/users")
async def api_create_user(request: Request):
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    username = (data.get("username") or "").strip()
    password = (data.get("password") or "").strip()
    if not username or not password:
        raise HTTPException(status_code=400, detail="Username and password are required")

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
        data = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    ok = await MusicDB.update_user(username, data)
    if not ok:
        raise HTTPException(status_code=404, detail="User not found")
    if "password" in data:
        await MusicDB.delete_user_sessions(username, except_session_id=current_session_id(request))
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

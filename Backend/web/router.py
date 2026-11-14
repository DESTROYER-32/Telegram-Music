import os
from typing import Optional
from fastapi import APIRouter, Form, Header, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from fastapi.templating import Jinja2Templates

from Backend.config import Config
from Backend.database.db import MusicDB
from Backend.metadata.enricher import LyricsEngine, MetadataEngine
from Backend.telegram import bot, scanner
from Backend.streaming.analytics import (
    StreamMonitor,
    detect_client_app,
    detect_client_device,
    extract_client_ip,
)
from Backend.streaming.utils import (
    guess_audio_mime,
    parse_range_header,
    safe_content_disposition,
)

template_dir = os.path.join(os.path.dirname(__file__), "templates")
templates = Jinja2Templates(directory=template_dir)

web_router = APIRouter(tags=["Web Console"])


def is_authenticated(request: Request) -> bool:
    return bool(request.session.get("authenticated"))


@web_router.get("/login", response_class=HTMLResponse)
async def login_get(request: Request):
    if is_authenticated(request):
        return RedirectResponse(url="/", status_code=302)
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={"is_authenticated": False, "error": None},
    )


@web_router.post("/login", response_class=HTMLResponse)
async def login_post(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
):
    valid_user = (username.strip().lower() == Config.SUBSONIC_USER.lower())
    valid_pass = (password.strip() == Config.SUBSONIC_PASS)

    if valid_user and valid_pass:
        request.session["authenticated"] = True
        request.session["username"] = username.strip()
        return RedirectResponse(url="/", status_code=302)

    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={"is_authenticated": False, "error": "Invalid username or password."},
        status_code=401,
    )


@web_router.get("/logout")
async def logout(request: Request):
    request.session.clear()
    return RedirectResponse(url="/login", status_code=302)


@web_router.get("/", response_class=HTMLResponse)
async def dashboard_page(request: Request):
    if not is_authenticated(request):
        return RedirectResponse(url="/login", status_code=302)

    stats = await MusicDB.get_stats()
    channels = await MusicDB.get_channels()
    return templates.TemplateResponse(
        request=request,
        name="dashboard.html",
        context={
            "is_authenticated": True,
            "active_page": "dashboard",
            "stats": stats,
            "subsonic_user": Config.SUBSONIC_USER,
            "subsonic_pass": Config.SUBSONIC_PASS,
            "music_channels": [ch["channel_id"] for ch in channels] if channels else Config.MUSIC_CHANNELS,
        },
    )


@web_router.get("/player", response_class=HTMLResponse)
async def player_page(request: Request):
    if not is_authenticated(request):
        return RedirectResponse(url="/login", status_code=302)

    stats = await MusicDB.get_stats()
    return templates.TemplateResponse(
        request=request,
        name="player.html",
        context={
            "is_authenticated": True,
            "active_page": "player",
            "stats": stats,
            "subsonic_user": Config.SUBSONIC_USER,
            "subsonic_pass": Config.SUBSONIC_PASS,
            "music_channels": Config.MUSIC_CHANNELS,
        },
    )


@web_router.get("/media", response_class=HTMLResponse)
async def media_page(request: Request):
    if not is_authenticated(request):
        return RedirectResponse(url="/login", status_code=302)

    return templates.TemplateResponse(
        request=request,
        name="media.html",
        context={
            "is_authenticated": True,
            "active_page": "media",
            "config": Config,
        },
    )


@web_router.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request):
    if not is_authenticated(request):
        return RedirectResponse(url="/login", status_code=302)

    return templates.TemplateResponse(
        request=request,
        name="settings.html",
        context={
            "is_authenticated": True,
            "active_page": "settings",
            "config": Config,
        },
    )


# --- REST API for Player ---

@web_router.get("/api/tracks")
async def api_get_tracks(album_id: Optional[str] = None):
    if album_id:
        return await MusicDB.get_tracks_by_album(album_id)
    res = await MusicDB.search("", limit=100)
    return res["tracks"]


@web_router.get("/api/artists")
async def api_get_artists():
    return await MusicDB.get_artists()


@web_router.get("/api/albums")
async def api_get_albums(artist_id: Optional[str] = None):
    return await MusicDB.get_albums(artist_id)


@web_router.get("/api/search")
async def api_search(q: str = Query(...)):
    return await MusicDB.search(q, limit=30)


@web_router.get("/api/channels")
async def api_get_channels():
    from Backend.telegram.scanner import scan_manager
    channels = await MusicDB.get_channels()
    for ch in channels:
        cid = ch["channel_id"]
        ch["scan_progress"] = scan_manager.get_progress(cid)
    return channels


@web_router.post("/api/channels")
async def api_add_channel(request: Request):
    try:
        data = await request.json()
    except Exception:
        data = {}
    channel_id_raw = data.get("channel_id")
    if not channel_id_raw:
        raise HTTPException(status_code=400, detail="Missing channel_id")

    try:
        channel_id = int(str(channel_id_raw).strip())
    except ValueError:
        raise HTTPException(status_code=400, detail="channel_id must be an integer (e.g. -1001737335544)")

    title = data.get("title", "").strip()
    username = data.get("username", "").strip()
    doc = await MusicDB.add_channel(channel_id, title=title, username=username)
    return {"status": "ok", "channel": doc}


@web_router.delete("/api/channels/{channel_id}")
async def api_delete_channel(channel_id: int):
    from Backend.telegram.scanner import scan_manager
    scan_manager.cancel_scan(channel_id)
    success = await MusicDB.remove_channel(channel_id)
    return {"status": "ok" if success else "not_found", "channel_id": channel_id}


@web_router.post("/api/channels/{channel_id}/scan")
async def api_channel_scan(channel_id: int):
    from Backend.telegram.scanner import scan_manager
    res = await scan_manager.start_scan(channel_id, resume=True)
    return res


@web_router.post("/api/channels/{channel_id}/pause")
async def api_channel_pause(channel_id: int):
    from Backend.telegram.scanner import scan_manager
    success = scan_manager.pause_scan(channel_id)
    return {"status": "paused" if success else "not_scanning", "channel_id": channel_id}


@web_router.post("/api/channels/{channel_id}/cancel")
async def api_channel_cancel(channel_id: int):
    from Backend.telegram.scanner import scan_manager
    success = scan_manager.cancel_scan(channel_id)
    return {"status": "cancelled" if success else "not_found", "channel_id": channel_id}


@web_router.get("/api/channels/scan_status")
async def api_scan_status():
    from Backend.telegram.scanner import scan_manager
    return scan_manager.get_all_progress()


@web_router.get("/api/clients")
async def api_get_clients():
    from Backend.telegram.clients import get_clients_status
    return get_clients_status()


@web_router.get("/api/settings")
async def api_get_settings():
    return await MusicDB.get_settings()


@web_router.post("/api/settings")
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


@web_router.post("/api/scan")
async def api_trigger_scan():
    from Backend.telegram.scanner import scan_manager
    channels = await MusicDB.get_channels()
    results = []
    for ch in channels:
        if ch.get("is_active", True):
            r = await scan_manager.start_scan(ch["channel_id"], resume=True)
            results.append(r)
    return {"status": "scans_started", "channels": results}


@web_router.api_route("/api/stream/{track_id}", methods=["GET", "HEAD"])
async def api_stream_audio(
    request: Request,
    track_id: str,
    range_header: Optional[str] = Header(None, alias="Range"),
):
    track = await MusicDB.get_track(track_id)
    if not track:
        raise HTTPException(status_code=404, detail="Track not found")

    file_size = track.get("size", 0)
    start, end = parse_range_header(range_header, file_size)
    req_len = end - start + 1
    mime = track.get("mime_type") or guess_audio_mime(track.get("file_name", "song.mp3"))
    file_name = track.get("file_name", "audio.mp3")

    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(req_len),
        "Content-Type": mime,
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Expose-Headers": "Content-Length, Content-Range, Accept-Ranges",
        "Content-Disposition": safe_content_disposition(file_name, "inline"),
    }
    if range_header:
        headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"

    if request.method == "HEAD":
        return Response(status_code=206 if range_header else 200, headers=headers)

    client_ip = extract_client_ip(request)
    client_name = detect_client_app(user_agent=request.headers.get("user-agent", ""))
    client_device = detect_client_device(request.headers.get("user-agent", ""))

    stream_id = StreamMonitor.create_stream_session(
        track=track,
        client_ip=client_ip,
        client_name=client_name,
        client_device=client_device,
        range_start=start,
        range_end=end,
        total_size=file_size,
    )

    generator = bot.streamer.stream_range(
        chat_id=track["channel_id"],
        message_id=track["message_id"],
        start_byte=start,
        end_byte=end,
        stream_id=stream_id,
    )

    status_code = 206 if range_header else 200
    return StreamingResponse(generator, status_code=status_code, headers=headers)


# --- Live Stream Monitor & Telemetry Endpoints ---

@web_router.get("/api/streams/active")
async def api_get_active_streams():
    """Return list of real-time active audio streams."""
    return StreamMonitor.get_active_streams()


@web_router.get("/api/streams/recent")
async def api_get_recent_streams(limit: int = 15):
    """Return recently finished or disconnected playback sessions."""
    return StreamMonitor.get_recent_streams(limit=limit)


@web_router.get("/api/analytics/summary")
async def api_get_analytics_summary():
    """Return aggregated audio playback analytics and bandwidth stats."""
    summary = await MusicDB.get_analytics_summary()
    summary["active_streams_count"] = len(StreamMonitor.get_active_streams())
    return summary


# --- Metadata & Lyrics Endpoints ---

@web_router.get("/api/tracks/{track_id}/lyrics")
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


@web_router.get("/api/artists/{artist_id}/info")
async def api_get_artist_info(artist_id: str):
    """Fetch enriched artist biography, MusicBrainz ID, and photo."""
    artist = await MusicDB.get_artist(artist_id)
    if not artist:
        raise HTTPException(status_code=404, detail="Artist not found")
    details = await MetadataEngine.get_artist_details(artist["name"])
    details["artist"] = artist
    return details


@web_router.get("/api/albums/{album_id}/info")
async def api_get_album_info(album_id: str):
    """Fetch enriched album notes, release date, and high-res cover art."""
    album = await MusicDB.get_album(album_id)
    if not album:
        raise HTTPException(status_code=404, detail="Album not found")
    details = await MetadataEngine.get_album_details(album["title"], album.get("artist_name", ""))
    details["album"] = album
    return details

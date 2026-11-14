import os
from typing import Optional
from fastapi import APIRouter, Form, Header, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from fastapi.templating import Jinja2Templates

from Backend.config import Config
from Backend.database.db import MusicDB
from Backend.telegram import bot, scanner
from Backend.streaming.utils import guess_audio_mime, parse_range_header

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
    return templates.TemplateResponse(
        request=request,
        name="dashboard.html",
        context={
            "is_authenticated": True,
            "active_page": "dashboard",
            "stats": stats,
            "subsonic_user": Config.SUBSONIC_USER,
            "subsonic_pass": Config.SUBSONIC_PASS,
            "music_channels": Config.MUSIC_CHANNELS,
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


@web_router.get("/api/bot_status")
async def bot_status():
    from Backend.telegram.bot import StreamBot
    import asyncio
    
    # Try explicit load
    try:
        StreamBot.load_plugins()
        await asyncio.sleep(0.5)
    except Exception as e:
        load_err = str(e)
    else:
        load_err = None

    handlers_summary = {}
    for grp, h_list in StreamBot.dispatcher.groups.items():
        handlers_summary[str(grp)] = [f"{type(h).__name__}" for h in h_list]
    me = await StreamBot.get_me() if StreamBot.is_connected else None
    return {
        "is_connected": StreamBot.is_connected,
        "me": {"id": me.id, "username": me.username} if me else None,
        "groups": handlers_summary,
        "load_err": load_err,
        "plugins_config": StreamBot.plugins,
    }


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


@web_router.post("/api/scan")
async def api_trigger_scan():
    for ch in Config.MUSIC_CHANNELS:
        import asyncio
        asyncio.create_task(scanner.scan_channel(ch))
    return {"status": "scan_started", "channels": Config.MUSIC_CHANNELS}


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

    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(req_len),
        "Content-Type": mime,
        "Access-Control-Allow-Origin": "*",
    }
    if range_header:
        headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"

    if request.method == "HEAD":
        return Response(status_code=206 if range_header else 200, headers=headers)

    generator = bot.streamer.stream_range(
        chat_id=track["channel_id"],
        message_id=track["message_id"],
        start_byte=start,
        end_byte=end,
    )

    status_code = 206 if range_header else 200
    return StreamingResponse(generator, status_code=status_code, headers=headers)

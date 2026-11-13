import os
from typing import Optional
from fastapi import APIRouter, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.templating import Jinja2Templates
from Backend.config import Config
from Backend.database.db import MusicDB
from Backend.telegram import bot, scanner
from Backend.streaming.utils import guess_audio_mime, parse_range_header

template_dir = os.path.join(os.path.dirname(__file__), "templates")
templates = Jinja2Templates(directory=template_dir)

web_router = APIRouter(tags=["Web Player"])


@web_router.get("/", response_class=HTMLResponse)
async def home_page(request: Request):
    stats = await MusicDB.get_stats()
    return templates.TemplateResponse(
        "index.html",
        {
            "request": request,
            "stats": stats,
            "subsonic_user": Config.SUBSONIC_USER,
            "subsonic_port": Config.PORT,
            "music_channels": Config.MUSIC_CHANNELS,
        },
    )


@web_router.get("/api/tracks")
async def api_get_tracks(album_id: Optional[str] = None):
    if album_id:
        return await MusicDB.get_tracks_by_album(album_id)
    # Search all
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
        # Launch background scan
        import asyncio
        asyncio.create_task(scanner.scan_channel(ch))
    return {"status": "scan_started", "channels": Config.MUSIC_CHANNELS}


@web_router.get("/api/stream/{track_id}")
async def api_stream_audio(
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
        "Content-Range": f"bytes {start}-{end}/{file_size}",
        "Accept-Ranges": "bytes",
        "Content-Length": str(req_len),
        "Content-Type": mime,
    }

    generator = bot.streamer.stream_range(
        chat_id=track["channel_id"],
        message_id=track["message_id"],
        start_byte=start,
        end_byte=end,
    )

    status_code = 206 if range_header else 200
    return StreamingResponse(generator, status_code=status_code, headers=headers)

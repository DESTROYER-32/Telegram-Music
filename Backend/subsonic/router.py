from io import BytesIO
from typing import Optional
from fastapi import APIRouter, Header, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from Backend.config import Config
from Backend.database.db import MusicDB
from Backend.logger import LOGGER
from Backend.telegram import bot
from Backend.streaming.utils import guess_audio_mime, parse_range_header
from Backend.subsonic.auth import verify_subsonic_auth

router = APIRouter(prefix="/rest", tags=["Subsonic API"])

SUBSONIC_VERSION = "1.16.1"


def subsonic_response(data: dict, status: str = "ok") -> JSONResponse:
    payload = {
        "status": status,
        "version": SUBSONIC_VERSION,
        "type": "telegram-music",
        "serverVersion": "1.0.0",
        "openSubsonic": True,
    }
    payload.update(data)
    return JSONResponse(content={"subsonic-response": payload})


def subsonic_error(code: int, message: str) -> JSONResponse:
    return JSONResponse(
        content={
            "subsonic-response": {
                "status": "failed",
                "version": SUBSONIC_VERSION,
                "error": {"code": code, "message": message},
            }
        }
    )


def auth_guard(
    u: Optional[str] = Query(None),
    p: Optional[str] = Query(None),
    t: Optional[str] = Query(None),
    s: Optional[str] = Query(None),
):
    if not verify_subsonic_auth(u, p, t, s):
        raise HTTPException(status_code=403, detail="Wrong username or password")


@router.get("/ping.view")
@router.get("/ping")
async def ping(
    u: Optional[str] = None,
    p: Optional[str] = None,
    t: Optional[str] = None,
    s: Optional[str] = None,
):
    if not verify_subsonic_auth(u, p, t, s):
        return subsonic_error(40, "Wrong username or password")
    return subsonic_response({})


@router.get("/getLicense.view")
@router.get("/getLicense")
async def get_license():
    return subsonic_response({
        "license": {
            "valid": True,
            "email": "user@telegram-music.local",
            "licenseExpires": "2099-12-31T23:59:59Z",
        }
    })


@router.get("/getArtists.view")
@router.get("/getArtists")
async def get_artists(
    u: Optional[str] = None,
    p: Optional[str] = None,
    t: Optional[str] = None,
    s: Optional[str] = None,
):
    if not verify_subsonic_auth(u, p, t, s):
        return subsonic_error(40, "Wrong username or password")

    artists_list = await MusicDB.get_artists()
    index_map = {}
    for art in artists_list:
        name = art.get("name", "Unknown")
        first_letter = name[0].upper() if name else "#"
        if not first_letter.isalpha():
            first_letter = "#"
        if first_letter not in index_map:
            index_map[first_letter] = []
        index_map[first_letter].append({
            "id": art["id"],
            "name": name,
            "albumCount": art.get("album_count", 0),
            "coverArt": f"art-{art['id']}",
        })

    indexes = [
        {"name": letter, "artist": artists}
        for letter, artists in sorted(index_map.items())
    ]
    return subsonic_response({"artists": {"index": indexes}})


@router.get("/getArtist.view")
@router.get("/getArtist")
async def get_artist(
    id: str = Query(...),
    u: Optional[str] = None,
    p: Optional[str] = None,
    t: Optional[str] = None,
    s: Optional[str] = None,
):
    if not verify_subsonic_auth(u, p, t, s):
        return subsonic_error(40, "Wrong username or password")

    artist = await MusicDB.get_artist(id)
    if not artist:
        return subsonic_error(70, "Artist not found")

    albums = await MusicDB.get_albums(artist_id=id)
    sub_albums = [
        {
            "id": alb["id"],
            "name": alb["title"],
            "artist": alb.get("artist_name"),
            "artistId": alb.get("artist_id"),
            "songCount": alb.get("song_count", 0),
            "coverArt": f"al-{alb['id']}",
            "year": alb.get("year", 2024),
        }
        for alb in albums
    ]

    return subsonic_response({
        "artist": {
            "id": artist["id"],
            "name": artist["name"],
            "albumCount": len(sub_albums),
            "album": sub_albums,
        }
    })


@router.get("/getAlbum.view")
@router.get("/getAlbum")
async def get_album(
    id: str = Query(...),
    u: Optional[str] = None,
    p: Optional[str] = None,
    t: Optional[str] = None,
    s: Optional[str] = None,
):
    if not verify_subsonic_auth(u, p, t, s):
        return subsonic_error(40, "Wrong username or password")

    album = await MusicDB.get_album(id)
    if not album:
        return subsonic_error(70, "Album not found")

    tracks = await MusicDB.get_tracks_by_album(id)
    songs = [
        {
            "id": tr["id"],
            "parent": tr["album_id"],
            "title": tr["title"],
            "artist": tr.get("artist_name"),
            "artistId": tr.get("artist_id"),
            "album": tr.get("album_name"),
            "albumId": tr.get("album_id"),
            "track": tr.get("track_number", 1),
            "discNumber": tr.get("disc_number", 1),
            "duration": tr.get("duration", 0),
            "size": tr.get("size", 0),
            "suffix": tr.get("suffix", "mp3"),
            "contentType": tr.get("mime_type", "audio/mpeg"),
            "isVideo": False,
            "coverArt": f"tr-{tr['id']}",
        }
        for tr in tracks
    ]

    return subsonic_response({
        "album": {
            "id": album["id"],
            "name": album["title"],
            "artist": album.get("artist_name"),
            "artistId": album.get("artist_id"),
            "songCount": len(songs),
            "duration": sum(s.get("duration", 0) for s in songs),
            "song": songs,
        }
    })


@router.get("/getSong.view")
@router.get("/getSong")
async def get_song(
    id: str = Query(...),
    u: Optional[str] = None,
    p: Optional[str] = None,
    t: Optional[str] = None,
    s: Optional[str] = None,
):
    if not verify_subsonic_auth(u, p, t, s):
        return subsonic_error(40, "Wrong username or password")

    tr = await MusicDB.get_track(id)
    if not tr:
        return subsonic_error(70, "Song not found")

    return subsonic_response({
        "song": {
            "id": tr["id"],
            "title": tr["title"],
            "artist": tr.get("artist_name"),
            "artistId": tr.get("artist_id"),
            "album": tr.get("album_name"),
            "albumId": tr.get("album_id"),
            "track": tr.get("track_number", 1),
            "duration": tr.get("duration", 0),
            "size": tr.get("size", 0),
            "suffix": tr.get("suffix", "mp3"),
            "contentType": tr.get("mime_type", "audio/mpeg"),
            "coverArt": f"tr-{tr['id']}",
        }
    })


@router.get("/search3.view")
@router.get("/search3")
@router.get("/search2.view")
@router.get("/search2")
async def search(
    query: str = Query(...),
    u: Optional[str] = None,
    p: Optional[str] = None,
    t: Optional[str] = None,
    s: Optional[str] = None,
):
    if not verify_subsonic_auth(u, p, t, s):
        return subsonic_error(40, "Wrong username or password")

    res = await MusicDB.search(query)
    artists = [{"id": a["id"], "name": a["name"]} for a in res["artists"]]
    albums = [
        {"id": a["id"], "name": a["title"], "artist": a.get("artist_name")}
        for a in res["albums"]
    ]
    songs = [
        {
            "id": t["id"],
            "title": t["title"],
            "artist": t.get("artist_name"),
            "album": t.get("album_name"),
            "duration": t.get("duration", 0),
            "suffix": t.get("suffix", "mp3"),
        }
        for t in res["tracks"]
    ]

    return subsonic_response({"searchResult3": {"artist": artists, "album": albums, "song": songs}})


@router.get("/stream.view")
@router.get("/stream")
async def stream_song(
    request: Request,
    id: str = Query(...),
    range_header: Optional[str] = Header(None, alias="Range"),
    u: Optional[str] = None,
    p: Optional[str] = None,
    t: Optional[str] = None,
    s: Optional[str] = None,
):
    """
    Audio streaming endpoint supporting HTTP Range requests directly to Telegram DCs.
    """
    if not verify_subsonic_auth(u, p, t, s):
        raise HTTPException(status_code=403, detail="Authentication failed")

    track = await MusicDB.get_track(id)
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


@router.get("/getCoverArt.view")
@router.get("/getCoverArt")
async def get_cover_art(
    id: str = Query(...),
    u: Optional[str] = None,
    p: Optional[str] = None,
    t: Optional[str] = None,
    s: Optional[str] = None,
):
    # Lookup track or album
    track_id = id.replace("tr-", "").replace("al-", "").replace("art-", "")
    track = await MusicDB.get_track(track_id)
    if track and track.get("cover_file_id"):
        try:
            img_bytes = await bot.StreamBot.download_media(track["cover_file_id"], in_memory=True)
            if img_bytes:
                return Response(content=img_bytes.getbuffer(), media_type="image/jpeg")
        except Exception as e:
            LOGGER.warning(f"Error downloading cover for {track_id}: {e}")

    # Fallback default vinyl cover SVG
    svg = """<svg xmlns="http://www.w3.org/2000/svg" width="300" height="300" viewBox="0 0 100 100">
      <circle cx="50" cy="50" r="48" fill="#18181b"/>
      <circle cx="50" cy="50" r="44" fill="none" stroke="#27272a" stroke-width="2"/>
      <circle cx="50" cy="50" r="30" fill="none" stroke="#27272a" stroke-width="1"/>
      <circle cx="50" cy="50" r="18" fill="#8b5cf6"/>
      <circle cx="50" cy="50" r="6" fill="#09090b"/>
    </svg>"""
    return Response(content=svg, media_type="image/svg+xml")

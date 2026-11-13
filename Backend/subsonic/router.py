from typing import Any, Dict, Optional
from fastapi import APIRouter, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from Backend.config import Config
from Backend.database.db import MusicDB
from Backend.logger import LOGGER
from Backend.telegram import bot
from Backend.streaming.utils import guess_audio_mime, parse_range_header
from Backend.subsonic.auth import verify_subsonic_auth

router = APIRouter(tags=["Subsonic API"])

SUBSONIC_VERSION = "1.16.1"


async def get_params(request: Request) -> Dict[str, Any]:
    params = dict(request.query_params)
    if request.method in ("POST", "PUT"):
        try:
            content_type = request.headers.get("content-type", "")
            if "application/x-www-form-urlencoded" in content_type or "multipart/form-data" in content_type:
                form = await request.form()
                for k, v in form.items():
                    if isinstance(v, str):
                        params[k] = v
            elif "application/json" in content_type:
                data = await request.json()
                if isinstance(data, dict):
                    params.update(data)
        except Exception:
            pass
    return params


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


def check_auth(params: dict) -> bool:
    return verify_subsonic_auth(
        u=params.get("u"),
        p=params.get("p"),
        t=params.get("t"),
        s=params.get("s"),
    )


# Register routes for both /rest/{endpoint} and /rest/{endpoint}.view and handles both GET and POST
SUBSONIC_PATHS = [
    "/rest/{method}",
    "/rest/{method}.view",
    "/rest/rest/{method}",
    "/rest/rest/{method}.view",
]


@router.api_route("/rest/ping", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/ping.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/ping", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/ping.view", methods=["GET", "POST", "HEAD"])
async def ping(request: Request):
    if request.method == "HEAD":
        return Response(status_code=200)
    params = await get_params(request)
    if not check_auth(params):
        return subsonic_error(40, "Wrong username or password")
    return subsonic_response({})


@router.api_route("/rest/getLicense", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getLicense.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getLicense", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getLicense.view", methods=["GET", "POST", "HEAD"])
async def get_license(request: Request):
    return subsonic_response({
        "license": {
            "valid": True,
            "email": "user@telegram-music.local",
            "licenseExpires": "2099-12-31T23:59:59Z",
        }
    })


@router.api_route("/rest/getOpenSubsonicExtensions", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getOpenSubsonicExtensions.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getOpenSubsonicExtensions", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getOpenSubsonicExtensions.view", methods=["GET", "POST", "HEAD"])
async def get_open_subsonic_extensions(request: Request):
    params = await get_params(request)
    if not check_auth(params):
        return subsonic_error(40, "Wrong username or password")
    return subsonic_response({
        "openSubsonicExtensions": [
            {"name": "transcoding", "versions": [1]},
            {"name": "songLyrics", "versions": [1]},
        ]
    })


@router.api_route("/rest/getUser", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getUser.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getUser", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getUser.view", methods=["GET", "POST", "HEAD"])
async def get_user(request: Request):
    params = await get_params(request)
    if not check_auth(params):
        return subsonic_error(40, "Wrong username or password")
    return subsonic_response({
        "user": {
            "username": Config.SUBSONIC_USER,
            "email": "admin@local",
            "scrobblingEnabled": True,
            "adminRole": True,
            "settingsRole": True,
            "downloadRole": True,
            "uploadRole": False,
            "playlistRole": True,
            "coverArtRole": True,
            "commentRole": True,
            "podcastRole": False,
            "streamRole": True,
            "jukeboxRole": False,
            "shareRole": True,
        }
    })


@router.api_route("/rest/getMusicFolders", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getMusicFolders.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getMusicFolders", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getMusicFolders.view", methods=["GET", "POST", "HEAD"])
async def get_music_folders(request: Request):
    params = await get_params(request)
    if not check_auth(params):
        return subsonic_error(40, "Wrong username or password")
    return subsonic_response({
        "musicFolders": {
            "musicFolder": [
                {"id": 1, "name": "Telegram Music Cloud"}
            ]
        }
    })


@router.api_route("/rest/getScanStatus", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getScanStatus.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getScanStatus", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getScanStatus.view", methods=["GET", "POST", "HEAD"])
async def get_scan_status(request: Request):
    params = await get_params(request)
    if not check_auth(params):
        return subsonic_error(40, "Wrong username or password")
    stats = await MusicDB.get_stats()
    return subsonic_response({
        "scanStatus": {
            "scanning": False,
            "count": stats.get("tracks", 0),
        }
    })


@router.api_route("/rest/getIndexes", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getIndexes.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getIndexes", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getIndexes.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getArtists", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getArtists.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getArtists", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getArtists.view", methods=["GET", "POST", "HEAD"])
async def get_artists(request: Request):
    params = await get_params(request)
    if not check_auth(params):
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
    return subsonic_response({
        "artists": {"index": indexes},
        "indexes": {"index": indexes, "lastModified": 1700000000000},
    })


@router.api_route("/rest/getArtist", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getArtist.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getArtist", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getArtist.view", methods=["GET", "POST", "HEAD"])
async def get_artist(request: Request):
    params = await get_params(request)
    if not check_auth(params):
        return subsonic_error(40, "Wrong username or password")

    artist_id = params.get("id")
    if not artist_id:
        return subsonic_error(10, "Required parameter is missing: id")

    artist = await MusicDB.get_artist(artist_id)
    if not artist:
        return subsonic_error(70, "Artist not found")

    albums = await MusicDB.get_albums(artist_id=artist_id)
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


@router.api_route("/rest/getAlbum", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getAlbum.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getAlbum", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getAlbum.view", methods=["GET", "POST", "HEAD"])
async def get_album(request: Request):
    params = await get_params(request)
    if not check_auth(params):
        return subsonic_error(40, "Wrong username or password")

    album_id = params.get("id")
    if not album_id:
        return subsonic_error(10, "Required parameter is missing: id")

    album = await MusicDB.get_album(album_id)
    if not album:
        return subsonic_error(70, "Album not found")

    tracks = await MusicDB.get_tracks_by_album(album_id)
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


@router.api_route("/rest/getSong", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getSong.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getSong", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getSong.view", methods=["GET", "POST", "HEAD"])
async def get_song(request: Request):
    params = await get_params(request)
    if not check_auth(params):
        return subsonic_error(40, "Wrong username or password")

    song_id = params.get("id")
    if not song_id:
        return subsonic_error(10, "Required parameter is missing: id")

    tr = await MusicDB.get_track(song_id)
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


@router.api_route("/rest/search3", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/search3.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/search2", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/search2.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/search3", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/search3.view", methods=["GET", "POST", "HEAD"])
async def search(request: Request):
    params = await get_params(request)
    if not check_auth(params):
        return subsonic_error(40, "Wrong username or password")

    q = params.get("query", "")
    res = await MusicDB.search(q)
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

    return subsonic_response({
        "searchResult3": {"artist": artists, "album": albums, "song": songs},
        "searchResult2": {"artist": artists, "album": albums, "song": songs},
    })


@router.api_route("/rest/getGenres", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getGenres.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getGenres", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getGenres.view", methods=["GET", "POST", "HEAD"])
async def get_genres(request: Request):
    params = await get_params(request)
    if not check_auth(params):
        return subsonic_error(40, "Wrong username or password")
    return subsonic_response({"genres": {"genre": []}})


@router.api_route("/rest/getPlaylists", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getPlaylists.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getPlaylists", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getPlaylists.view", methods=["GET", "POST", "HEAD"])
async def get_playlists(request: Request):
    params = await get_params(request)
    if not check_auth(params):
        return subsonic_error(40, "Wrong username or password")
    return subsonic_response({"playlists": {"playlist": []}})


@router.api_route("/rest/scrobble", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/scrobble.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/scrobble", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/scrobble.view", methods=["GET", "POST", "HEAD"])
async def scrobble(request: Request):
    params = await get_params(request)
    if not check_auth(params):
        return subsonic_error(40, "Wrong username or password")
    return subsonic_response({})


@router.api_route("/rest/stream", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/stream.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/stream", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/stream.view", methods=["GET", "POST", "HEAD"])
async def stream_song(
    request: Request,
    range_header: Optional[str] = Header(None, alias="Range"),
):
    params = await get_params(request)
    if not check_auth(params):
        raise HTTPException(status_code=403, detail="Authentication failed")

    track_id = params.get("id")
    if not track_id:
        raise HTTPException(status_code=400, detail="Missing track id")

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


@router.api_route("/rest/getCoverArt", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getCoverArt.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getCoverArt", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getCoverArt.view", methods=["GET", "POST", "HEAD"])
async def get_cover_art(request: Request):
    params = await get_params(request)
    raw_id = params.get("id", "")
    track_id = raw_id.replace("tr-", "").replace("al-", "").replace("art-", "")

    if track_id and track_id != "default":
        track = await MusicDB.get_track(track_id)
        if track and track.get("cover_file_id"):
            try:
                img_bytes = await bot.StreamBot.download_media(track["cover_file_id"], in_memory=True)
                if img_bytes:
                    return Response(content=img_bytes.getbuffer(), media_type="image/jpeg")
            except Exception as e:
                LOGGER.warning(f"Error downloading cover: {e}")

    # Fallback default artwork SVG
    svg = """<svg xmlns="http://www.w3.org/2000/svg" width="300" height="300" viewBox="0 0 100 100">
      <circle cx="50" cy="50" r="48" fill="#18181b"/>
      <circle cx="50" cy="50" r="44" fill="none" stroke="#27272a" stroke-width="2"/>
      <circle cx="50" cy="50" r="30" fill="none" stroke="#27272a" stroke-width="1"/>
      <circle cx="50" cy="50" r="18" fill="#8b5cf6"/>
      <circle cx="50" cy="50" r="6" fill="#09090b"/>
    </svg>"""
    return Response(content=svg, media_type="image/svg+xml")

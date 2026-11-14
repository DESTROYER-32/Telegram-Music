from typing import Any, Dict, Optional
from fastapi import APIRouter, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from Backend.config import Config
from Backend.database.db import MusicDB
from Backend.logger import LOGGER
from Backend.metadata.enricher import LyricsEngine, MetadataEngine
from Backend.telegram import bot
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


def _format_song(tr: dict) -> dict:
    return {
        "id": tr["id"],
        "parent": tr.get("album_id", ""),
        "title": tr.get("title", "Unknown"),
        "artist": tr.get("artist_name", "Unknown Artist"),
        "artistId": tr.get("artist_id", ""),
        "album": tr.get("album_name", "Singles"),
        "albumId": tr.get("album_id", ""),
        "track": tr.get("track_number", 1),
        "discNumber": tr.get("disc_number", 1),
        "duration": tr.get("duration", 0),
        "size": tr.get("size", 0),
        "suffix": tr.get("suffix", "mp3"),
        "contentType": tr.get("mime_type", "audio/mpeg"),
        "isVideo": False,
        "coverArt": f"tr-{tr['id']}",
    }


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
    songs = [_format_song(tr) for tr in tracks]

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


@router.api_route("/rest/getAlbumList2", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getAlbumList2.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getAlbumList", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getAlbumList.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getAlbumList2", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getAlbumList2.view", methods=["GET", "POST", "HEAD"])
async def get_album_list(request: Request):
    params = await get_params(request)
    if not check_auth(params):
        return subsonic_error(40, "Wrong username or password")

    size = int(params.get("size", 500))
    offset = int(params.get("offset", 0))

    albums = await MusicDB.get_albums()
    sliced = albums[offset:offset + size]

    sub_albums = [
        {
            "id": alb["id"],
            "name": alb["title"],
            "title": alb["title"],
            "artist": alb.get("artist_name"),
            "artistId": alb.get("artist_id"),
            "songCount": alb.get("song_count", 0),
            "coverArt": f"al-{alb['id']}",
            "year": alb.get("year", 2024),
            "duration": 0,
        }
        for alb in sliced
    ]

    return subsonic_response({
        "albumList2": {"album": sub_albums},
        "albumList": {"album": sub_albums},
    })


@router.api_route("/rest/getStarred2", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getStarred2.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getStarred", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getStarred.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getStarred2", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getStarred2.view", methods=["GET", "POST", "HEAD"])
async def get_starred(request: Request):
    params = await get_params(request)
    if not check_auth(params):
        return subsonic_error(40, "Wrong username or password")
    return subsonic_response({
        "starred2": {"artist": [], "album": [], "song": []},
        "starred": {"artist": [], "album": [], "song": []},
    })


@router.api_route("/rest/getArtistInfo2", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getArtistInfo2.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getArtistInfo", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getArtistInfo.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getArtistInfo2", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getArtistInfo2.view", methods=["GET", "POST", "HEAD"])
async def get_artist_info2(request: Request):
    params = await get_params(request)
    if not check_auth(params):
        return subsonic_error(40, "Wrong username or password")

    artist_id = params.get("id")
    artist = await MusicDB.get_artist(artist_id) if artist_id else None
    artist_name = artist["name"] if artist else params.get("name", "")

    details = await MetadataEngine.get_artist_details(artist_name)
    return subsonic_response({
        "artistInfo2": details,
        "artistInfo": details,
    })


@router.api_route("/rest/getAlbumInfo2", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getAlbumInfo2.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getAlbumInfo", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getAlbumInfo.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getAlbumInfo2", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getAlbumInfo2.view", methods=["GET", "POST", "HEAD"])
async def get_album_info2(request: Request):
    params = await get_params(request)
    if not check_auth(params):
        return subsonic_error(40, "Wrong username or password")

    album_id = params.get("id")
    album = await MusicDB.get_album(album_id) if album_id else None
    album_title = album["title"] if album else ""
    artist_name = album.get("artist_name", "") if album else ""

    details = await MetadataEngine.get_album_details(album_title, artist_name)
    return subsonic_response({
        "albumInfo": details,
    })


@router.api_route("/rest/getTopSongs", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getTopSongs.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getTopSongs", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getTopSongs.view", methods=["GET", "POST", "HEAD"])
async def get_top_songs(request: Request):
    params = await get_params(request)
    if not check_auth(params):
        return subsonic_error(40, "Wrong username or password")
    return subsonic_response({"topSongs": {"song": []}})


@router.api_route("/rest/getSimilarSongs2", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getSimilarSongs2.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getSimilarSongs", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getSimilarSongs.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getSimilarSongs2", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getSimilarSongs2.view", methods=["GET", "POST", "HEAD"])
async def get_similar_songs2(request: Request):
    params = await get_params(request)
    if not check_auth(params):
        return subsonic_error(40, "Wrong username or password")
    return subsonic_response({
        "similarSongs2": {"song": []},
        "similarSongs": {"song": []}
    })


@router.api_route("/rest/getLyrics", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getLyrics.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getLyrics", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getLyrics.view", methods=["GET", "POST", "HEAD"])
async def get_lyrics(request: Request):
    params = await get_params(request)
    if not check_auth(params):
        return subsonic_error(40, "Wrong username or password")

    artist = params.get("artist", "")
    title = params.get("title", "")
    track_id = params.get("id")
    if track_id and (not artist or not title):
        track = await MusicDB.get_track(track_id)
        if track:
            artist = track.get("artist_name", "")
            title = track.get("title", "")

    lyrics_data = await LyricsEngine.get_lyrics(artist=artist, title=title)
    content = lyrics_data.get("plain_lyrics") or lyrics_data.get("synced_lyrics") or ""

    return subsonic_response({
        "lyrics": {
            "artist": artist,
            "title": title,
            "content": content,
        }
    })


@router.api_route("/rest/getLyricsBySongId", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getLyricsBySongId.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getLyricsBySongId", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getLyricsBySongId.view", methods=["GET", "POST", "HEAD"])
async def get_lyrics_by_song_id(request: Request):
    params = await get_params(request)
    if not check_auth(params):
        return subsonic_error(40, "Wrong username or password")

    track_id = params.get("id")
    if not track_id:
        return subsonic_error(10, "Missing song id")

    track = await MusicDB.get_track(track_id)
    if not track:
        return subsonic_error(70, "Song not found")

    lyrics_data = await LyricsEngine.get_lyrics(
        artist=track.get("artist_name", ""),
        title=track.get("title", ""),
        album=track.get("album_name", ""),
        duration=track.get("duration", 0),
    )

    structured_lyrics = []
    if lyrics_data.get("structured"):
        structured_lyrics.append({
            "lang": "eng",
            "synced": True,
            "offset": 0,
            "line": lyrics_data["structured"],
        })
    elif lyrics_data.get("plain_lyrics"):
        lines = [{"start": 0, "value": l} for l in lyrics_data["plain_lyrics"].splitlines() if l.strip()]
        structured_lyrics.append({
            "lang": "eng",
            "synced": False,
            "offset": 0,
            "line": lines,
        })

    return subsonic_response({
        "lyricsList": {
            "structuredLyrics": structured_lyrics
        }
    })


@router.api_route("/rest/getBookmarks", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getBookmarks.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getBookmarks", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getBookmarks.view", methods=["GET", "POST", "HEAD"])
async def get_bookmarks(request: Request):
    params = await get_params(request)
    if not check_auth(params):
        return subsonic_error(40, "Wrong username or password")
    return subsonic_response({"bookmarks": {"bookmark": []}})


@router.api_route("/rest/createBookmark", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/createBookmark.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/createBookmark", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/createBookmark.view", methods=["GET", "POST", "HEAD"])
async def create_bookmark(request: Request):
    params = await get_params(request)
    if not check_auth(params):
        return subsonic_error(40, "Wrong username or password")
    return subsonic_response({})


@router.api_route("/rest/deleteBookmark", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/deleteBookmark.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/deleteBookmark", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/deleteBookmark.view", methods=["GET", "POST", "HEAD"])
async def delete_bookmark(request: Request):
    params = await get_params(request)
    if not check_auth(params):
        return subsonic_error(40, "Wrong username or password")
    return subsonic_response({})


@router.api_route("/rest/getNowPlaying", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getNowPlaying.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getNowPlaying", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getNowPlaying.view", methods=["GET", "POST", "HEAD"])
async def get_now_playing(request: Request):
    params = await get_params(request)
    if not check_auth(params):
        return subsonic_error(40, "Wrong username or password")

    active = StreamMonitor.get_active_streams()
    entries = []
    for s in active:
        entries.append({
            "id": s["track_id"],
            "title": s["title"],
            "artist": s["artist_name"],
            "album": s["album_name"],
            "duration": s["duration"],
            "bitRate": s["bitrate"],
            "suffix": (s["suffix"] or "mp3").lower(),
            "username": s["client_name"],
            "minutesAgo": 0,
            "playerId": s["bot_index"],
        })
    return subsonic_response({"nowPlaying": {"entry": entries}})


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

    return subsonic_response({"song": _format_song(tr)})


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
    art_offset = int(params.get("artistOffset", 0))
    art_count = int(params.get("artistCount", 500))
    alb_offset = int(params.get("albumOffset", 0))
    alb_count = int(params.get("albumCount", 500))
    song_offset = int(params.get("songOffset", 0))
    song_count = int(params.get("songCount", 500))

    res = await MusicDB.search(
        query=q,
        artist_offset=art_offset,
        artist_limit=art_count if art_count > 0 else 500,
        album_offset=alb_offset,
        album_limit=alb_count if alb_count > 0 else 500,
        song_offset=song_offset,
        song_limit=song_count if song_count > 0 else 500,
    )

    artists = [{"id": a["id"], "name": a["name"], "albumCount": len(a.get("albums", [])), "coverArt": f"art-{a['id']}"} for a in res["artists"]] if art_count > 0 else []
    albums = [
        {"id": a["id"], "name": a["title"], "title": a["title"], "artist": a.get("artist_name"), "artistId": a.get("artist_id"), "songCount": len(a.get("tracks", [])), "coverArt": f"al-{a['id']}"}
        for a in res["albums"]
    ] if alb_count > 0 else []
    songs = [_format_song(t) for t in res["tracks"]] if song_count > 0 else []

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


@router.api_route("/rest/getTranscodeDecision", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getTranscodeDecision.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getTranscodeDecision", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getTranscodeDecision.view", methods=["GET", "POST", "HEAD"])
async def get_transcode_decision(request: Request):
    params = await get_params(request)
    if not check_auth(params):
        return subsonic_error(40, "Wrong username or password")
    return subsonic_response({
        "transcodeDecision": {
            "transcode": False
        }
    })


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
    client_name = detect_client_app(
        user_agent=request.headers.get("user-agent", ""),
        query_client=params.get("c", ""),
    )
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


_COVER_CACHE: Dict[str, bytes] = {}


@router.api_route("/rest/getCoverArt", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getCoverArt.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getCoverArt", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getCoverArt.view", methods=["GET", "POST", "HEAD"])
async def get_cover_art(request: Request):
    params = await get_params(request)
    raw_id = params.get("id", "")
    target_id = raw_id.replace("tr-", "").replace("al-", "").replace("art-", "")

    if target_id and target_id != "default":
        # 1. Check Track
        track = await MusicDB.get_track(target_id)
        if track:
            if track.get("cover_file_id"):
                try:
                    img_bytes = await bot.StreamBot.download_media(track["cover_file_id"], in_memory=True)
                    if img_bytes:
                        return Response(content=img_bytes.getbuffer(), media_type="image/jpeg")
                except Exception as e:
                    LOGGER.warning(f"Error downloading track cover: {e}")

            # Check album for track
            album = await MusicDB.get_album(track.get("album_id", ""))
            if album and album.get("cover_file_id"):
                try:
                    img_bytes = await bot.StreamBot.download_media(album["cover_file_id"], in_memory=True)
                    if img_bytes:
                        return Response(content=img_bytes.getbuffer(), media_type="image/jpeg")
                except Exception:
                    pass

        # 2. Check Album directly
        album = await MusicDB.get_album(target_id)
        if album:
            if album.get("cover_file_id"):
                try:
                    img_bytes = await bot.StreamBot.download_media(album["cover_file_id"], in_memory=True)
                    if img_bytes:
                        return Response(content=img_bytes.getbuffer(), media_type="image/jpeg")
                except Exception as e:
                    LOGGER.warning(f"Error downloading album cover: {e}")

            # Check enriched high-res artwork
            large_url = album.get("large_image_url")
            if not large_url and album.get("title") and album.get("artist_name"):
                details = await MetadataEngine.get_album_details(album["title"], album["artist_name"])
                large_url = details.get("largeImageUrl")

            if large_url:
                if large_url in _COVER_CACHE:
                    return Response(content=_COVER_CACHE[large_url], media_type="image/jpeg")
                try:
                    import httpx
                    async with httpx.AsyncClient(timeout=5.0) as client:
                        resp = await client.get(large_url)
                        if resp.status_code == 200:
                            _COVER_CACHE[large_url] = resp.content
                            return Response(content=resp.content, media_type="image/jpeg")
                except Exception as e:
                    LOGGER.debug(f"Error fetching remote album art: {e}")

        # 3. Check Artist directly
        artist = await MusicDB.get_artist(target_id)
        if artist:
            large_url = artist.get("large_image_url")
            if not large_url and artist.get("name"):
                details = await MetadataEngine.get_artist_details(artist["name"])
                large_url = details.get("largeImageUrl")

            if large_url:
                if large_url in _COVER_CACHE:
                    return Response(content=_COVER_CACHE[large_url], media_type="image/jpeg")
                try:
                    import httpx
                    async with httpx.AsyncClient(timeout=5.0) as client:
                        resp = await client.get(large_url)
                        if resp.status_code == 200:
                            _COVER_CACHE[large_url] = resp.content
                            return Response(content=resp.content, media_type="image/jpeg")
                except Exception as e:
                    LOGGER.debug(f"Error fetching remote artist photo: {e}")

    # Fallback default artwork SVG
    svg = """<svg xmlns="http://www.w3.org/2000/svg" width="300" height="300" viewBox="0 0 100 100">
      <circle cx="50" cy="50" r="48" fill="#18181b"/>
      <circle cx="50" cy="50" r="44" fill="none" stroke="#27272a" stroke-width="2"/>
      <circle cx="50" cy="50" r="30" fill="none" stroke="#27272a" stroke-width="1"/>
      <circle cx="50" cy="50" r="18" fill="#8b5cf6"/>
      <circle cx="50" cy="50" r="6" fill="#09090b"/>
    </svg>"""
    return Response(content=svg, media_type="image/svg+xml")

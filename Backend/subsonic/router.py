import hashlib
from typing import Any, Dict, List, Optional, Tuple, cast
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
    LRUCache,
    guess_audio_mime,
    parse_range_header,
    safe_content_disposition,
)

router = APIRouter(tags=["Subsonic API"])

SUBSONIC_VERSION = "1.16.1"


def _request_client_ip(request: Request) -> Optional[str]:
    """Return the real peer IP, ignoring any client-supplied ``_client_ip``."""
    try:
        ip = extract_client_ip(request)
    except Exception:
        ip = None
    if isinstance(ip, str) and ip.strip():
        return ip.strip()
    try:
        peer = getattr(getattr(request, "client", None), "host", None)
    except Exception:
        peer = None
    if isinstance(peer, str) and peer.strip():
        return peer.strip()
    return None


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
    # Never let a query/body parameter override the transport-level IP used
    # by auth rate limiting. Every authenticated endpoint goes through here.
    params.pop("_client_ip", None)
    client_ip = _request_client_ip(request)
    if client_ip:
        params["_client_ip"] = client_ip
    return params


def safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(val)
    except (ValueError, TypeError):
        return default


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


def _auth_client_ip(params: dict, client_ip: Optional[str]) -> Optional[str]:
    if client_ip is None:
        client_ip = params.get("_client_ip")
    return client_ip if isinstance(client_ip, str) and client_ip.strip() else None


async def check_auth(params: dict, client_ip: Optional[str] = None) -> bool:
    from Backend.subsonic.auth import verify_api_key, verify_subsonic_auth_async
    client_ip = _auth_client_ip(params, client_ip)
    api_key = params.get("apiKey")
    if api_key:
        return await verify_api_key(api_key, client_ip=client_ip)
    return await verify_subsonic_auth_async(
        u=params.get("u"),
        p=params.get("p"),
        t=params.get("t"),
        s=params.get("s"),
        client_ip=client_ip,
    )


def _token_secret_from_password(p: Any) -> Optional[str]:
    """Extract a raw API token when it is supplied as a Subsonic password."""
    if not p:
        return None
    secret = str(p).strip()
    if secret.startswith("enc:"):
        try:
            secret = bytes.fromhex(secret[4:]).decode("utf-8", errors="ignore")
        except Exception:
            return None
    return secret or None


async def authenticate_subsonic(
    params: dict, client_ip: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    """Authenticate a Subsonic request and return its *effective* identity.

    ``username`` is derived from validated credentials, never from a client
    supplied ``u`` when the request was authenticated with an API key/token.
    ``is_admin`` comes from the token document for token authentication and
    from the account role/configuration for password authentication.
    """
    from Backend.subsonic.auth import (
        _USERS_CACHE,
        cache_user,
        get_api_token_identity,
        get_effective_subsonic_creds,
        verify_api_key,
        verify_subsonic_auth_async,
    )

    client_ip = _auth_client_ip(params, client_ip)

    api_key = params.get("apiKey")
    if api_key:
        if not await verify_api_key(api_key, client_ip=client_ip):
            return None
        tok: Optional[Dict[str, Any]] = await get_api_token_identity(api_key)
        if not tok:
            return None
        owner = str(tok.get("username") or "").lower().strip()
        if not owner:
            return None
        return {
            "username": owner,
            "is_admin": bool(tok.get("is_admin")),
            "auth_method": "apiKey",
            "token": tok,
            "token_value": str(api_key).strip(),
        }

    u = params.get("u")
    p, t, s = params.get("p"), params.get("t"), params.get("s")
    if not await verify_subsonic_auth_async(u=u, p=p, t=t, s=s, client_ip=client_ip):
        return None

    u_clean = str(u or "").lower().strip()
    token_value: Optional[str] = None
    tok = None

    # A personal token may be passed in the classic password field.
    if p:
        candidate = _token_secret_from_password(p)
        if candidate:
            tok = await get_api_token_identity(candidate)
            if tok:
                token_value = candidate

    # Salted-token mode: find which of the user's tokens produced the hash.
    if tok is None and t and s and u_clean:
        from Backend.database.db import MusicDB
        try:
            entries = await MusicDB.get_token_auth_secrets(u_clean)
        except Exception:
            entries = []
        for entry in entries or []:
            secret = str(entry.get("secret") or "")
            if not secret:
                continue
            expected = hashlib.md5((secret + str(s)).encode("utf-8")).hexdigest()
            if str(t).lower() == expected.lower():
                tok = await get_api_token_identity(secret)
                if tok:
                    token_value = secret
                break

    if tok and tok.get("username"):
        owner = str(tok["username"]).lower().strip()
        # The validator only accepts a matching (or absent) username here;
        # re-check it so a mocked/partial validator cannot enable spoofing.
        if u_clean and u_clean != owner:
            return None
        return {
            "username": owner or u_clean,
            "is_admin": bool(tok.get("is_admin")),
            "auth_method": "token",
            "token": tok,
            "token_value": token_value,
        }

    if not u_clean:
        return None

    expected_user, _ = get_effective_subsonic_creds()
    is_admin = u_clean == str(expected_user).lower().strip()
    if not is_admin:
        user_doc = _USERS_CACHE.get(u_clean)
        if not user_doc:
            from Backend.database.db import MusicDB
            try:
                user_doc = await MusicDB.get_user(u_clean)
                if user_doc:
                    cache_user(user_doc)
            except Exception:
                user_doc = None
        is_admin = bool(user_doc and user_doc.get("adminRole"))
    return {
        "username": u_clean,
        "is_admin": is_admin,
        "auth_method": "password",
    }


async def _require_admin(
    params: dict,
) -> Tuple[Optional[Dict[str, Any]], Optional[JSONResponse]]:
    identity = await authenticate_subsonic(params)
    if not identity:
        return None, subsonic_error(40, "Wrong username or password")
    if not identity.get("is_admin"):
        return None, subsonic_error(50, "Administrator privileges required")
    return identity, None


def get_param_list(params: Dict[str, Any], request: Request, key: str) -> List[str]:
    vals = request.query_params.getlist(key)
    if not vals and key in params:
        v = params[key]
        if isinstance(v, list):
            vals = [str(x) for x in v]
        elif isinstance(v, str):
            vals = [v]
    return vals


def _format_song(tr: dict) -> dict:
    res = {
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
    if tr.get("estimated_bitrate"):
        res["bitRate"] = int(tr["estimated_bitrate"])
    if tr.get("year"):
        res["year"] = tr["year"]
    if tr.get("genre"):
        res["genre"] = tr["genre"]
    if tr.get("starred"):
        res["starred"] = int(tr["starred"] * 1000)
    if tr.get("replaygain_track_gain") is not None:
        rg: Dict[str, Any] = {"trackGain": tr["replaygain_track_gain"]}
        if tr.get("replaygain_track_peak") is not None:
            rg["trackPeak"] = tr["replaygain_track_peak"]
        res["replayGain"] = rg
    return res


def _format_user(u_doc: dict) -> dict:
    return {
        "username": u_doc.get("username", "admin"),
        "email": u_doc.get("email", "admin@local"),
        "scrobblingEnabled": u_doc.get("scrobblingEnabled", True),
        "adminRole": u_doc.get("adminRole", False),
        "settingsRole": u_doc.get("settingsRole", False),
        "downloadRole": u_doc.get("downloadRole", True),
        "uploadRole": u_doc.get("uploadRole", False),
        "playlistRole": u_doc.get("playlistRole", True),
        "coverArtRole": u_doc.get("coverArtRole", True),
        "commentRole": u_doc.get("commentRole", True),
        "podcastRole": u_doc.get("podcastRole", False),
        "streamRole": u_doc.get("streamRole", True),
        "jukeboxRole": u_doc.get("jukeboxRole", False),
        "shareRole": u_doc.get("shareRole", False),
    }


@router.api_route("/rest/ping", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/ping.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/ping", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/ping.view", methods=["GET", "POST", "HEAD"])
async def ping(request: Request):
    if request.method == "HEAD":
        return Response(status_code=200)
    params = await get_params(request)
    if not await check_auth(params):
        return subsonic_error(40, "Wrong username or password")
    return subsonic_response({})


@router.api_route("/rest/getLicense", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getLicense.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getLicense", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getLicense.view", methods=["GET", "POST", "HEAD"])
async def get_license(request: Request):
    params = await get_params(request)
    if not await check_auth(params):
        return subsonic_error(40, "Wrong username or password")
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
    if not await check_auth(params):
        return subsonic_error(40, "Wrong username or password")
    return subsonic_response({
        "openSubsonicExtensions": [
            {"name": "apiKey", "versions": [1]},
            {"name": "transcoding", "versions": [1]},
            {"name": "songLyrics", "versions": [1]},
            {"name": "replayGain", "versions": [1]},
        ]
    })


@router.api_route("/rest/getUser", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getUser.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getUser", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getUser.view", methods=["GET", "POST", "HEAD"])
async def get_user(request: Request):
    params = await get_params(request)
    if not await check_auth(params):
        return subsonic_error(40, "Wrong username or password")
    target_username = params.get("username") or params.get("u") or Config.SUBSONIC_USER
    u_clean = target_username.lower().strip()
    user_doc = await MusicDB.get_user(u_clean)
    if not user_doc:
        if u_clean == Config.SUBSONIC_USER.lower():
            user_doc = {
                "username": Config.SUBSONIC_USER,
                "email": "admin@local",
                "adminRole": True,
                "settingsRole": True,
                "downloadRole": True,
                "playlistRole": True,
                "coverArtRole": True,
                "streamRole": True,
                "shareRole": True,
            }
        else:
            return subsonic_error(70, "User not found")
    return subsonic_response({"user": _format_user(user_doc)})


@router.api_route("/rest/getUsers", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getUsers.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getUsers", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getUsers.view", methods=["GET", "POST", "HEAD"])
async def get_users(request: Request):
    params = await get_params(request)
    _, error = await _require_admin(params)
    if error:
        return error
    db_users = await MusicDB.get_users()
    user_map = {u["username"]: _format_user(u) for u in db_users}
    admin_key = Config.SUBSONIC_USER.lower()
    if admin_key not in user_map:
        user_map[admin_key] = _format_user({
            "username": Config.SUBSONIC_USER,
            "email": "admin@local",
            "adminRole": True,
            "settingsRole": True,
            "downloadRole": True,
            "playlistRole": True,
            "coverArtRole": True,
            "streamRole": True,
            "shareRole": True,
        })
    return subsonic_response({"users": {"user": list(user_map.values())}})


@router.api_route("/rest/createUser", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/createUser.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/createUser", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/createUser.view", methods=["GET", "POST", "HEAD"])
async def create_user(request: Request):
    params = await get_params(request)
    _, error = await _require_admin(params)
    if error:
        return error
    username = params.get("username")
    password = params.get("password")
    if not username or not password:
        return subsonic_error(10, "Required parameter missing: username or password")
    email = params.get("email", f"{username}@local")
    admin_role = params.get("adminRole") in ("true", "1", True)
    user_data = {
        "username": username,
        "password": password,
        "email": email,
        "adminRole": admin_role,
        "settingsRole": admin_role,
        "scrobblingEnabled": True,
        "downloadRole": True,
        "playlistRole": True,
        "coverArtRole": True,
        "streamRole": True,
    }
    try:
        await MusicDB.create_user(user_data)
    except ValueError as exc:
        return subsonic_error(70, str(exc) or "User already exists")
    from Backend.subsonic.auth import cache_user
    created = await MusicDB.get_user(username)
    if created:
        cache_user(created)
    return subsonic_response({})


@router.api_route("/rest/updateUser", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/updateUser.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/updateUser", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/updateUser.view", methods=["GET", "POST", "HEAD"])
async def update_user(request: Request):
    params = await get_params(request)
    _, error = await _require_admin(params)
    if error:
        return error
    username = params.get("username")
    if not username:
        return subsonic_error(10, "Required parameter missing: username")
    updates = {}
    if "password" in params:
        updates["password"] = params["password"]
    if "email" in params:
        updates["email"] = params["email"]
    if "adminRole" in params:
        updates["adminRole"] = params["adminRole"] in ("true", "1", True)
    if "scrobblingEnabled" in params:
        updates["scrobblingEnabled"] = params["scrobblingEnabled"] in ("true", "1", True)
    await MusicDB.update_user(username, updates)
    from Backend.subsonic.auth import cache_user
    user_doc = await MusicDB.get_user(username)
    if user_doc:
        cache_user(user_doc)
    return subsonic_response({})


@router.api_route("/rest/deleteUser", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/deleteUser.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/deleteUser", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/deleteUser.view", methods=["GET", "POST", "HEAD"])
async def delete_user(request: Request):
    params = await get_params(request)
    _, error = await _require_admin(params)
    if error:
        return error
    username = params.get("username")
    if not username:
        return subsonic_error(10, "Required parameter missing: username")
    await MusicDB.delete_user(username)
    from Backend.subsonic.auth import uncache_user
    uncache_user(username)
    return subsonic_response({})


@router.api_route("/rest/changePassword", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/changePassword.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/changePassword", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/changePassword.view", methods=["GET", "POST", "HEAD"])
async def change_password(request: Request):
    params = await get_params(request)
    identity = await authenticate_subsonic(params)
    if not identity:
        return subsonic_error(40, "Wrong username or password")
    effective_user = identity["username"]
    # Token/apiKey clients cannot choose an identity via ``u``; fall back to
    # the token owner instead of trusting the client-supplied username.
    if identity.get("auth_method") == "apiKey":
        username = params.get("username") or effective_user
    else:
        username = params.get("username") or params.get("u") or effective_user
    new_password = params.get("password")
    if not username or not new_password:
        return subsonic_error(10, "Required parameter missing: username or password")
    if not identity.get("is_admin") and str(username).lower().strip() != effective_user:
        return subsonic_error(50, "Administrator privileges required")
    await MusicDB.update_user(username, {"password": new_password})
    from Backend.subsonic.auth import cache_user
    user_doc = await MusicDB.get_user(username)
    if user_doc:
        cache_user(user_doc)
    return subsonic_response({})


@router.api_route("/rest/getMusicFolders", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getMusicFolders.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getMusicFolders", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getMusicFolders.view", methods=["GET", "POST", "HEAD"])
async def get_music_folders(request: Request):
    params = await get_params(request)
    if not await check_auth(params):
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
    if not await check_auth(params):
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
    if not await check_auth(params):
        return subsonic_error(40, "Wrong username or password")

    artists_list = await MusicDB.get_artists()
    index_map: Dict[str, List[Dict[str, Any]]] = {}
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
    last_mod = await MusicDB.get_last_modified()
    return subsonic_response({
        "artists": {"index": indexes},
        "indexes": {"index": indexes, "lastModified": last_mod},
    })


@router.api_route("/rest/getArtist", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getArtist.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getArtist", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getArtist.view", methods=["GET", "POST", "HEAD"])
async def get_artist(request: Request):
    params = await get_params(request)
    if not await check_auth(params):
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
    if not await check_auth(params):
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
    identity = await authenticate_subsonic(params)
    if not identity:
        return subsonic_error(40, "Wrong username or password")

    size = safe_int(params.get("size", 500), 500)
    offset = safe_int(params.get("offset", 0), 0)
    list_type = params.get("type", "newest")
    from_year = safe_int(params.get("fromYear", 0), 0) or None
    to_year = safe_int(params.get("toYear", 0), 0) or None
    genre = params.get("genre")
    u = identity["username"]

    albums = await MusicDB.get_album_list_by_type(
        list_type=list_type,
        size=size,
        offset=offset,
        from_year=from_year,
        to_year=to_year,
        genre=genre,
        username=u,
    )

    sub_albums = [
        {
            "id": alb["id"],
            "name": alb["title"],
            "title": alb["title"],
            "artist": alb.get("artist_name"),
            "artistId": alb.get("artist_id"),
            "songCount": alb.get("song_count") or len(alb.get("tracks", [])),
            "coverArt": f"al-{alb['id']}",
            "year": alb.get("year", 2024),
            "genre": alb.get("genre", ""),
            "duration": 0,
        }
        for alb in albums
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
    identity = await authenticate_subsonic(params)
    if not identity:
        return subsonic_error(40, "Wrong username or password")
    u = identity["username"]
    data = await MusicDB.get_starred(u)
    sub_songs = [_format_song(s) for s in data["songs"]]
    sub_albums = [
        {
            "id": alb["id"],
            "name": alb["title"],
            "title": alb["title"],
            "artist": alb.get("artist_name"),
            "artistId": alb.get("artist_id"),
            "songCount": alb.get("song_count") or len(alb.get("tracks", [])),
            "coverArt": f"al-{alb['id']}",
            "year": alb.get("year", 2024),
            "starred": int(alb.get("starred", 0) * 1000),
        }
        for alb in data["albums"]
    ]
    sub_artists = [
        {
            "id": art["id"],
            "name": art["name"],
            "albumCount": art.get("album_count") or len(art.get("albums", [])),
            "coverArt": f"art-{art['id']}",
            "starred": int(art.get("starred", 0) * 1000),
        }
        for art in data["artists"]
    ]
    return subsonic_response({
        "starred2": {"artist": sub_artists, "album": sub_albums, "song": sub_songs},
        "starred": {"artist": sub_artists, "album": sub_albums, "song": sub_songs},
    })


@router.api_route("/rest/star", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/star.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/star", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/star.view", methods=["GET", "POST", "HEAD"])
async def star(request: Request):
    params = await get_params(request)
    identity = await authenticate_subsonic(params)
    if not identity:
        return subsonic_error(40, "Wrong username or password")
    u = identity["username"]
    song_ids = get_param_list(params, request, "id")
    album_ids = get_param_list(params, request, "albumId")
    artist_ids = get_param_list(params, request, "artistId")
    await MusicDB.star_items(username=u, song_ids=song_ids, album_ids=album_ids, artist_ids=artist_ids)
    return subsonic_response({})


@router.api_route("/rest/unstar", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/unstar.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/unstar", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/unstar.view", methods=["GET", "POST", "HEAD"])
async def unstar(request: Request):
    params = await get_params(request)
    identity = await authenticate_subsonic(params)
    if not identity:
        return subsonic_error(40, "Wrong username or password")
    u = identity["username"]
    song_ids = get_param_list(params, request, "id")
    album_ids = get_param_list(params, request, "albumId")
    artist_ids = get_param_list(params, request, "artistId")
    await MusicDB.unstar_items(username=u, song_ids=song_ids, album_ids=album_ids, artist_ids=artist_ids)
    return subsonic_response({})


@router.api_route("/rest/getArtistInfo2", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getArtistInfo2.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getArtistInfo", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getArtistInfo.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getArtistInfo2", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getArtistInfo2.view", methods=["GET", "POST", "HEAD"])
async def get_artist_info2(request: Request):
    params = await get_params(request)
    if not await check_auth(params):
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
    if not await check_auth(params):
        return subsonic_error(40, "Wrong username or password")

    album_id = params.get("id")
    album = await MusicDB.get_album(album_id) if album_id else None
    album_title = album["title"] if album else ""
    artist_name = album.get("artist_name", "") if album else ""

    details = await MetadataEngine.get_album_details(album_title, artist_name)
    return subsonic_response({
        "albumInfo": details,
    })


@router.api_route("/rest/getSimilarSongs2", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getSimilarSongs2.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getSimilarSongs", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getSimilarSongs.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getSimilarSongs2", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getSimilarSongs2.view", methods=["GET", "POST", "HEAD"])
async def get_similar_songs2(request: Request):
    params = await get_params(request)
    if not await check_auth(params):
        return subsonic_error(40, "Wrong username or password")
    track_id = params.get("id")
    count = safe_int(params.get("count", 50), 50)
    songs = []
    if track_id:
        track = await MusicDB.get_track(track_id)
        if track:
            from Backend.database.db import _db
            or_conditions = []
            if track.get("artist_id"):
                or_conditions.append({"artist_id": track["artist_id"]})
            if track.get("genre"):
                or_conditions.append({"genre": track["genre"]})
            if or_conditions:
                query = {"id": {"$ne": track["id"]}, "$or": or_conditions}
                cursor = _db.tracks.find(query, {"_id": 0}).limit(count * 5)
                candidates = [t["id"] for t in await cursor.to_list(count * 5) if t.get("id")]
                res_tracks = await MusicDB.get_tracks_by_ids(candidates)
                songs = [_format_song(t) for t in res_tracks[:count]]

    return subsonic_response({
        "similarSongs2": {"song": songs},
        "similarSongs": {"song": songs},
    })


@router.api_route("/rest/getLyrics", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getLyrics.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getLyrics", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getLyrics.view", methods=["GET", "POST", "HEAD"])
async def get_lyrics(request: Request):
    params = await get_params(request)
    if not await check_auth(params):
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
    if not await check_auth(params):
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
        lines = [
            {"start": 0, "value": line}
            for line in lyrics_data["plain_lyrics"].splitlines() if line.strip()
        ]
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
    if not await check_auth(params):
        return subsonic_error(40, "Wrong username or password")
    return subsonic_response({"bookmarks": {"bookmark": []}})


@router.api_route("/rest/createBookmark", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/createBookmark.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/createBookmark", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/createBookmark.view", methods=["GET", "POST", "HEAD"])
async def create_bookmark(request: Request):
    params = await get_params(request)
    if not await check_auth(params):
        return subsonic_error(40, "Wrong username or password")
    return subsonic_response({})


@router.api_route("/rest/deleteBookmark", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/deleteBookmark.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/deleteBookmark", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/deleteBookmark.view", methods=["GET", "POST", "HEAD"])
async def delete_bookmark(request: Request):
    params = await get_params(request)
    if not await check_auth(params):
        return subsonic_error(40, "Wrong username or password")
    return subsonic_response({})


# --- Podcasts (Subsonic 1.16+ Compatibility) ---

@router.api_route("/rest/getPodcasts", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getPodcasts.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getPodcasts", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getPodcasts.view", methods=["GET", "POST", "HEAD"])
async def get_podcasts(request: Request):
    params = await get_params(request)
    if not await check_auth(params):
        return subsonic_error(40, "Wrong username or password")
    return subsonic_response({"podcasts": {"channel": []}})


@router.api_route("/rest/getNewestPodcasts", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getNewestPodcasts.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getNewestPodcasts", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getNewestPodcasts.view", methods=["GET", "POST", "HEAD"])
async def get_newest_podcasts(request: Request):
    params = await get_params(request)
    if not await check_auth(params):
        return subsonic_error(40, "Wrong username or password")
    return subsonic_response({"newestPodcasts": {"episode": []}})


@router.api_route("/rest/refreshPodcasts", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/refreshPodcasts.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/refreshPodcasts", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/refreshPodcasts.view", methods=["GET", "POST", "HEAD"])
async def refresh_podcasts(request: Request):
    params = await get_params(request)
    if not await check_auth(params):
        return subsonic_error(40, "Wrong username or password")
    return subsonic_response({})


@router.api_route("/rest/createPodcastChannel", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/createPodcastChannel.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/createPodcastChannel", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/createPodcastChannel.view", methods=["GET", "POST", "HEAD"])
async def create_podcast_channel(request: Request):
    params = await get_params(request)
    if not await check_auth(params):
        return subsonic_error(40, "Wrong username or password")
    return subsonic_response({})


@router.api_route("/rest/deletePodcastChannel", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/deletePodcastChannel.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/deletePodcastChannel", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/deletePodcastChannel.view", methods=["GET", "POST", "HEAD"])
async def delete_podcast_channel(request: Request):
    params = await get_params(request)
    if not await check_auth(params):
        return subsonic_error(40, "Wrong username or password")
    return subsonic_response({})


@router.api_route("/rest/deletePodcastEpisode", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/deletePodcastEpisode.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/deletePodcastEpisode", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/deletePodcastEpisode.view", methods=["GET", "POST", "HEAD"])
async def delete_podcast_episode(request: Request):
    params = await get_params(request)
    if not await check_auth(params):
        return subsonic_error(40, "Wrong username or password")
    return subsonic_response({})


@router.api_route("/rest/downloadPodcastEpisode", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/downloadPodcastEpisode.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/downloadPodcastEpisode", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/downloadPodcastEpisode.view", methods=["GET", "POST", "HEAD"])
async def download_podcast_episode(request: Request):
    params = await get_params(request)
    if not await check_auth(params):
        return subsonic_error(40, "Wrong username or password")
    return subsonic_response({})


@router.api_route("/rest/getNowPlaying", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getNowPlaying.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getNowPlaying", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getNowPlaying.view", methods=["GET", "POST", "HEAD"])
async def get_now_playing(request: Request):
    params = await get_params(request)
    if not await check_auth(params):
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
    if not await check_auth(params):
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
    if not await check_auth(params):
        return subsonic_error(40, "Wrong username or password")

    q = params.get("query", "")
    art_offset = safe_int(params.get("artistOffset", 0), 0)
    art_count = safe_int(params.get("artistCount", 500), 500)
    alb_offset = safe_int(params.get("albumOffset", 0), 0)
    alb_count = safe_int(params.get("albumCount", 500), 500)
    song_offset = safe_int(params.get("songOffset", 0), 0)
    song_count = safe_int(params.get("songCount", 500), 500)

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
    if not await check_auth(params):
        return subsonic_error(40, "Wrong username or password")
    genres = await MusicDB.get_genres()
    sub_genres = [
        {"value": g["name"], "songCount": g["songCount"], "albumCount": g["albumCount"]}
        for g in genres
    ]
    return subsonic_response({"genres": {"genre": sub_genres}})


@router.api_route("/rest/getRandomSongs", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getRandomSongs.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getRandomSongs", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getRandomSongs.view", methods=["GET", "POST", "HEAD"])
async def get_random_songs(request: Request):
    params = await get_params(request)
    if not await check_auth(params):
        return subsonic_error(40, "Wrong username or password")
    size = safe_int(params.get("size", 10), 10)
    genre = params.get("genre")
    from_year = safe_int(params.get("fromYear", 0), 0) or None
    to_year = safe_int(params.get("toYear", 0), 0) or None
    tracks = await MusicDB.get_random_songs(size=size, genre=genre, from_year=from_year, to_year=to_year)
    return subsonic_response({"randomSongs": {"song": [_format_song(tr) for tr in tracks]}})


@router.api_route("/rest/getSongsByGenre", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getSongsByGenre.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getSongsByGenre", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getSongsByGenre.view", methods=["GET", "POST", "HEAD"])
async def get_songs_by_genre(request: Request):
    params = await get_params(request)
    if not await check_auth(params):
        return subsonic_error(40, "Wrong username or password")
    genre = params.get("genre", "")
    count = safe_int(params.get("count", 10), 10)
    offset = safe_int(params.get("offset", 0), 0)
    tracks = await MusicDB.get_songs_by_genre(genre=genre, count=count, offset=offset)
    return subsonic_response({"songsByGenre": {"song": [_format_song(tr) for tr in tracks]}})


@router.api_route("/rest/getTopSongs", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getTopSongs.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getTopSongs", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getTopSongs.view", methods=["GET", "POST", "HEAD"])
async def get_top_songs(request: Request):
    params = await get_params(request)
    if not await check_auth(params):
        return subsonic_error(40, "Wrong username or password")
    artist = params.get("artist", "")
    count = safe_int(params.get("count", 50), 50)
    tracks = await MusicDB.get_top_songs(artist_name=artist, count=count)
    return subsonic_response({"topSongs": {"song": [_format_song(tr) for tr in tracks]}})


@router.api_route("/rest/getPlaylists", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getPlaylists.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getPlaylists", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getPlaylists.view", methods=["GET", "POST", "HEAD"])
async def get_playlists(request: Request):
    params = await get_params(request)
    identity = await authenticate_subsonic(params)
    if not identity:
        return subsonic_error(40, "Wrong username or password")
    u = identity["username"]
    playlists = await MusicDB.get_playlists(owner=u)

    # Dynamic Smart Playlists
    sub_pls = [
        {
            "id": "smart-top-played",
            "name": "⭐ Top 50 Most Played",
            "comment": "Most streamed tracks in library",
            "owner": "system",
            "public": True,
            "songCount": 50,
            "duration": 0,
            "created": 0,
            "changed": 0,
            "coverArt": "pl-smart-top-played",
        },
        {
            "id": "smart-recently-added",
            "name": "🆕 Recently Added",
            "comment": "Latest tracks indexed into library",
            "owner": "system",
            "public": True,
            "songCount": 50,
            "duration": 0,
            "created": 0,
            "changed": 0,
            "coverArt": "pl-smart-recently-added",
        },
        {
            "id": "smart-recently-played",
            "name": "🕒 Recently Played",
            "comment": "Recently streamed tracks",
            "owner": "system",
            "public": True,
            "songCount": 50,
            "duration": 0,
            "created": 0,
            "changed": 0,
            "coverArt": "pl-smart-recently-played",
        },
        {
            "id": "smart-random-100",
            "name": "🎲 Random 100",
            "comment": "Random 100-track mix",
            "owner": "system",
            "public": True,
            "songCount": 100,
            "duration": 0,
            "created": 0,
            "changed": 0,
            "coverArt": "pl-smart-random-100",
        },
    ]

    for pl in playlists:
        sub_pls.append({
            "id": pl["id"],
            "name": pl["name"],
            "comment": pl.get("comment", ""),
            "owner": pl.get("owner", "admin"),
            "public": pl.get("public", True),
            "songCount": pl.get("song_count", 0),
            "duration": pl.get("duration", 0),
            "created": pl.get("created_at", 0),
            "changed": pl.get("updated_at", 0),
            "coverArt": f"pl-{pl['id']}",
        })
    return subsonic_response({"playlists": {"playlist": sub_pls}})


@router.api_route("/rest/getPlaylist", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getPlaylist.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getPlaylist", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getPlaylist.view", methods=["GET", "POST", "HEAD"])
async def get_playlist(request: Request):
    params = await get_params(request)
    if not await check_auth(params):
        return subsonic_error(40, "Wrong username or password")
    pl_id = params.get("id")
    if not pl_id:
        return subsonic_error(10, "Required parameter is missing: id")

    if pl_id.startswith("smart-"):
        pl = await MusicDB.get_smart_playlist(pl_id)
        if not pl:
            return subsonic_error(70, "Playlist not found")
        songs = [_format_song(tr) for tr in pl.get("tracks", [])]
        return subsonic_response({
            "playlist": {
                "id": pl["id"],
                "name": pl["name"],
                "comment": pl.get("comment", ""),
                "owner": "system",
                "public": True,
                "songCount": len(songs),
                "duration": sum(s.get("duration", 0) for s in songs),
                "created": pl.get("created_at", 0),
                "changed": pl.get("updated_at", 0),
                "coverArt": f"pl-{pl['id']}",
                "entry": songs,
            }
        })

    pl = await MusicDB.get_playlist(pl_id)
    if not pl:
        return subsonic_error(70, "Playlist not found")
    track_ids = pl.get("tracks", [])
    tracks = await MusicDB.get_tracks_by_ids(track_ids)
    songs = [_format_song(tr) for tr in tracks]
    return subsonic_response({
        "playlist": {
            "id": pl["id"],
            "name": pl["name"],
            "comment": pl.get("comment", ""),
            "owner": pl.get("owner", "admin"),
            "public": pl.get("public", True),
            "songCount": len(songs),
            "duration": sum(s.get("duration", 0) for s in songs),
            "created": pl.get("created_at", 0),
            "changed": pl.get("updated_at", 0),
            "coverArt": f"pl-{pl['id']}",
            "entry": songs,
        }
    })


@router.api_route("/rest/createPlaylist", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/createPlaylist.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/createPlaylist", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/createPlaylist.view", methods=["GET", "POST", "HEAD"])
async def create_playlist(request: Request):
    params = await get_params(request)
    identity = await authenticate_subsonic(params)
    if not identity:
        return subsonic_error(40, "Wrong username or password")
    u = identity["username"]
    name = params.get("name")
    playlist_id = params.get("playlistId")
    song_ids = get_param_list(params, request, "songId")

    if playlist_id:
        await MusicDB.update_playlist(playlist_id=playlist_id, name=name, song_ids_to_add=song_ids)
        pl_id = playlist_id
    else:
        if not name:
            return subsonic_error(10, "Required parameter is missing: name")
        pl_id = await MusicDB.create_playlist(name=name, song_ids=song_ids, owner=u)

    pl = await MusicDB.get_playlist(pl_id)
    tracks = await MusicDB.get_tracks_by_ids(pl.get("tracks", []) if pl else [])
    songs = [_format_song(tr) for tr in tracks]
    return subsonic_response({
        "playlist": {
            "id": pl_id,
            "name": pl["name"] if pl else name,
            "comment": pl.get("comment", "") if pl else "",
            "owner": pl.get("owner", u) if pl else u,
            "public": pl.get("public", True) if pl else True,
            "songCount": len(songs),
            "duration": sum(s.get("duration", 0) for s in songs),
            "coverArt": f"pl-{pl_id}",
            "entry": songs,
        }
    })


@router.api_route("/rest/updatePlaylist", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/updatePlaylist.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/updatePlaylist", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/updatePlaylist.view", methods=["GET", "POST", "HEAD"])
async def update_playlist(request: Request):
    params = await get_params(request)
    if not await check_auth(params):
        return subsonic_error(40, "Wrong username or password")
    playlist_id = params.get("playlistId")
    if not playlist_id:
        return subsonic_error(10, "Required parameter is missing: playlistId")
    name = params.get("name")
    comment = params.get("comment")
    public = (params.get("public") in ("true", "1", True)) if "public" in params else None
    song_ids_to_add = get_param_list(params, request, "songIdToAdd")
    rem_strs = get_param_list(params, request, "songIndexToRemove")
    song_indices_to_remove = [int(x) for x in rem_strs if x.isdigit()]

    ok = await MusicDB.update_playlist(
        playlist_id=playlist_id,
        name=name,
        comment=comment,
        public=public,
        song_ids_to_add=song_ids_to_add,
        song_indices_to_remove=song_indices_to_remove,
    )
    if not ok:
        return subsonic_error(70, "Playlist not found")
    return subsonic_response({})


@router.api_route("/rest/deletePlaylist", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/deletePlaylist.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/deletePlaylist", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/deletePlaylist.view", methods=["GET", "POST", "HEAD"])
async def delete_playlist(request: Request):
    params = await get_params(request)
    if not await check_auth(params):
        return subsonic_error(40, "Wrong username or password")
    playlist_id = params.get("id")
    if not playlist_id:
        return subsonic_error(10, "Required parameter is missing: id")
    await MusicDB.delete_playlist(playlist_id)
    return subsonic_response({})


@router.api_route("/rest/getTranscodeDecision", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getTranscodeDecision.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getTranscodeDecision", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getTranscodeDecision.view", methods=["GET", "POST", "HEAD"])
async def get_transcode_decision(request: Request):
    params = await get_params(request)
    if not await check_auth(params):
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
    if not await check_auth(params):
        return subsonic_error(40, "Wrong username or password")
    track_id = params.get("id")
    submission = params.get("submission") in ("true", "1", True)
    if track_id and submission:
        track = await MusicDB.get_track(track_id)
        if track:
            client_ip = extract_client_ip(request)
            user_agent = request.headers.get("User-Agent", "Subsonic")
            session = {
                "track_id": track_id,
                "title": track.get("title"),
                "artist_name": track.get("artist_name"),
                "album_name": track.get("album_name"),
                "suffix": track.get("suffix"),
                "client_name": user_agent[:32],
                "client_ip": client_ip,
                "bytes_streamed": 0,
                "duration": track.get("duration", 0),
            }
            await MusicDB.record_playback(session)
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
    identity = await authenticate_subsonic(params)
    if not identity:
        raise HTTPException(status_code=403, detail="Authentication failed")

    # Token-authenticated streams must honour daily/monthly quotas, just like
    # the web streaming endpoint. Password streams have no token to account to.
    token_value = identity.get("token_value")
    if token_value:
        access = await MusicDB.verify_token_access(token_value)
        if not access.get("valid"):
            reason = access.get("reason", "invalid_token")
            if "limit_exceeded" in reason:
                raise HTTPException(status_code=429, detail=f"Bandwidth quota exceeded: {reason}")
            raise HTTPException(status_code=403, detail="Invalid or expired API token")

    track_id = params.get("id")
    if not track_id:
        raise HTTPException(status_code=400, detail="Missing track id")

    track = await MusicDB.get_track(track_id)
    if not track:
        raise HTTPException(status_code=404, detail="Track not found")

    if not bot.streamer:
        raise HTTPException(status_code=503, detail="Telegram streaming engine is not initialized")

    file_size = track.get("size", 0)
    has_range = bool(range_header and file_size > 0)
    if file_size > 0:
        start, end = parse_range_header(range_header or "", file_size)
        req_len = end - start + 1
    else:
        start, end = 0, 0
        req_len = None

    mime = track.get("mime_type") or guess_audio_mime(track.get("file_name", "song.mp3"))
    file_name = track.get("file_name", "audio.mp3")

    headers = {
        "Accept-Ranges": "bytes",
        "Content-Type": mime,
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Expose-Headers": "Content-Length, Content-Range, Accept-Ranges",
        "Content-Disposition": safe_content_disposition(file_name, "inline"),
    }
    if req_len is not None:
        headers["Content-Length"] = str(req_len)
    if has_range:
        headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"

    if request.method == "HEAD":
        return Response(status_code=206 if has_range else 200, headers=headers)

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
        username=identity["username"],
    )

    # Count the bytes this request is allowed to stream exactly once.
    if token_value and req_len and req_len > 0:
        await MusicDB.record_token_usage(token_value, req_len)

    generator = bot.streamer.stream_range(
        chat_id=track["channel_id"],
        message_id=track["message_id"],
        start_byte=start,
        end_byte=end,
        stream_id=stream_id,
    )

    status_code = 206 if range_header else 200
    return StreamingResponse(generator, status_code=status_code, headers=headers)


_COVER_CACHE: LRUCache[str, bytes] = LRUCache(maxsize=300, ttl=86400.0)


def cover_response(content: bytes, media_type: str = "image/jpeg") -> Response:
    etag = hashlib.md5(content).hexdigest()
    return Response(
        content=content,
        media_type=media_type,
        headers={
            "Cache-Control": "public, max-age=86400",
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
            "ETag": f'"{etag}"',
        },
    )


async def _download_thumb_from_track(track: dict) -> Optional[bytes]:
    if not track:
        return None
    cache_k = f"tr_{track['id']}"
    if cache_k in _COVER_CACHE:
        return _COVER_CACHE[cache_k]

    chat_id = track.get("channel_id")
    msg_id = track.get("message_id")
    if chat_id and msg_id:
        try:
            msg = await bot.StreamBot.get_messages(chat_id, msg_id)
            if msg:
                media = getattr(msg, "audio", None) or getattr(msg, "document", None)
                thumbs = getattr(media, "thumbs", None) if media else None
                if thumbs and len(thumbs) > 0:
                    buf = await bot.StreamBot.download_media(thumbs[0], in_memory=True)
                    if buf:
                        # download_media returns bytes-like data at runtime; its stub says BinaryIO.
                        data = buf.getvalue() if hasattr(buf, "getvalue") else bytes(cast(Any, buf))
                        if data and len(data) > 0:
                            _COVER_CACHE[cache_k] = data
                            return data
        except Exception as e:
            LOGGER.debug(f"Direct thumb download failed for {chat_id}/{msg_id}: {e}")

    # Fallback to stored thumb_fid
    thumb_fid = track.get("cover_file_id")
    if thumb_fid:
        try:
            buf = await bot.StreamBot.download_media(thumb_fid, in_memory=True)
            if buf:
                # See note above: the stub's BinaryIO/list type is inaccurate.
                data = buf.getvalue() if hasattr(buf, "getvalue") else bytes(cast(Any, buf))
                if data and len(data) > 0:
                    _COVER_CACHE[cache_k] = data
                    return data
        except Exception:
            pass
    return None


@router.api_route("/rest/getCoverArt", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getCoverArt.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getCoverArt", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getCoverArt.view", methods=["GET", "POST", "HEAD"])
async def get_cover_art(request: Request):
    params = await get_params(request)
    if not await check_auth(params):
        return subsonic_error(40, "Wrong username or password")
    raw_id = params.get("id", "")
    target_id = raw_id.replace("tr-", "").replace("al-", "").replace("art-", "")

    # Clean fallback SVG
    default_svg = (
        b'<svg xmlns="http://www.w3.org/2000/svg" width="300" height="300" viewBox="0 0 100 100">'
        b'<circle cx="50" cy="50" r="48" fill="#18181b"/>'
        b'<circle cx="50" cy="50" r="44" fill="none" stroke="#27272a" stroke-width="2"/>'
        b'<circle cx="50" cy="50" r="30" fill="none" stroke="#27272a" stroke-width="1"/>'
        b'<circle cx="50" cy="50" r="18" fill="#8b5cf6"/>'
        b'<circle cx="50" cy="50" r="6" fill="#09090b"/>'
        b'</svg>'
    )

    if not target_id or target_id == "default":
        return cover_response(default_svg, media_type="image/svg+xml")

    try:
        # 1. Check Track
        track = await MusicDB.get_track(target_id)
        if track:
            cache_k = f"tr_{track['id']}"
            if cache_k in _COVER_CACHE:
                return cover_response(_COVER_CACHE[cache_k])

            t_bytes = await _download_thumb_from_track(track)
            if t_bytes:
                return cover_response(t_bytes)

            # Check cached or enriched track cover URL
            cover_url = track.get("cover_image_url")
            if not cover_url:
                cover_url = await MetadataEngine.get_track_artwork(
                    title=track.get("title", ""),
                    artist=track.get("artist_name", ""),
                    album=track.get("album_name", ""),
                )
                if cover_url:
                    from Backend.database.db import _db
                    await _db.tracks.update_one({"id": track["id"]}, {"$set": {"cover_image_url": cover_url}})

            if cover_url:
                if cover_url in _COVER_CACHE:
                    return cover_response(_COVER_CACHE[cover_url])
                try:
                    import httpx
                    async with httpx.AsyncClient(timeout=5.0) as client:
                        resp = await client.get(cover_url)
                        if resp.status_code == 200:
                            _COVER_CACHE[cover_url] = resp.content
                            _COVER_CACHE[cache_k] = resp.content
                            return cover_response(resp.content)
                except Exception as e:
                    LOGGER.debug(f"Error fetching remote track art: {e}")

            # Check album for track
            album = await MusicDB.get_album(track.get("album_id", ""))
            if album:
                for tr_id in (album.get("tracks") or [])[:5]:
                    alb_tr = await MusicDB.get_track(tr_id)
                    if alb_tr:
                        alb_tr_bytes = await _download_thumb_from_track(alb_tr)
                        if alb_tr_bytes:
                            _COVER_CACHE[cache_k] = alb_tr_bytes
                            return cover_response(alb_tr_bytes)

                large_url = album.get("large_image_url")
                if not large_url and album.get("title") and album.get("artist_name"):
                    details = await MetadataEngine.get_album_details(album["title"], album["artist_name"])
                    large_url = details.get("largeImageUrl")

                if large_url:
                    if large_url in _COVER_CACHE:
                        return cover_response(_COVER_CACHE[large_url])
                    try:
                        import httpx
                        async with httpx.AsyncClient(timeout=5.0) as client:
                            resp = await client.get(large_url)
                            if resp.status_code == 200:
                                _COVER_CACHE[large_url] = resp.content
                                _COVER_CACHE[cache_k] = resp.content
                                return cover_response(resp.content)
                    except Exception as e:
                        LOGGER.debug(f"Error fetching remote album art for track: {e}")

            # Check artist for track fallback
            art_name = track.get("artist_name")
            if art_name:
                art_details = await MetadataEngine.get_artist_details(art_name)
                art_img = art_details.get("largeImageUrl")
                if art_img:
                    if art_img in _COVER_CACHE:
                        return cover_response(_COVER_CACHE[art_img])
                    try:
                        import httpx
                        async with httpx.AsyncClient(timeout=5.0) as client:
                            resp = await client.get(art_img)
                            if resp.status_code == 200:
                                _COVER_CACHE[art_img] = resp.content
                                _COVER_CACHE[cache_k] = resp.content
                                return cover_response(resp.content)
                    except Exception as e:
                        LOGGER.debug(f"Error fetching remote artist art for track: {e}")

        # 2. Check Album directly
        album = await MusicDB.get_album(target_id)
        if album:
            cache_k = f"al_{album['id']}"
            if cache_k in _COVER_CACHE:
                return cover_response(_COVER_CACHE[cache_k])

            # Check album tracks for fresh thumbnail
            for tr_id in (album.get("tracks") or [])[:5]:
                tr_doc = await MusicDB.get_track(tr_id)
                if tr_doc:
                    t_bytes = await _download_thumb_from_track(tr_doc)
                    if t_bytes:
                        _COVER_CACHE[cache_k] = t_bytes
                        return cover_response(t_bytes)

            # Check enriched high-res artwork
            large_url = album.get("large_image_url")
            if not large_url and album.get("title") and album.get("artist_name"):
                details = await MetadataEngine.get_album_details(album["title"], album["artist_name"])
                large_url = details.get("largeImageUrl")

            if not large_url and album.get("artist_name"):
                art_details = await MetadataEngine.get_artist_details(album["artist_name"])
                large_url = art_details.get("largeImageUrl")

            if large_url:
                if large_url in _COVER_CACHE:
                    return cover_response(_COVER_CACHE[large_url])
                try:
                    import httpx
                    async with httpx.AsyncClient(timeout=5.0) as client:
                        resp = await client.get(large_url)
                        if resp.status_code == 200:
                            _COVER_CACHE[large_url] = resp.content
                            return cover_response(resp.content)
                except Exception as e:
                    LOGGER.debug(f"Error fetching remote album art: {e}")

        # 3. Check Artist directly
        artist = await MusicDB.get_artist(target_id)
        if artist:
            cache_k = f"art_{artist['id']}"
            if cache_k in _COVER_CACHE:
                return cover_response(_COVER_CACHE[cache_k])

            for alb_id in (artist.get("albums") or [])[:3]:
                alb_doc = await MusicDB.get_album(alb_id)
                if alb_doc:
                    for tr_id in (alb_doc.get("tracks") or [])[:3]:
                        tr_doc = await MusicDB.get_track(tr_id)
                        if tr_doc:
                            t_bytes = await _download_thumb_from_track(tr_doc)
                            if t_bytes:
                                _COVER_CACHE[cache_k] = t_bytes
                                return cover_response(t_bytes)

            large_url = artist.get("large_image_url")
            if not large_url and artist.get("name"):
                details = await MetadataEngine.get_artist_details(artist["name"])
                large_url = details.get("largeImageUrl")

            if large_url:
                if large_url in _COVER_CACHE:
                    return cover_response(_COVER_CACHE[large_url])
                try:
                    import httpx
                    async with httpx.AsyncClient(timeout=5.0) as client:
                        resp = await client.get(large_url)
                        if resp.status_code == 200:
                            _COVER_CACHE[large_url] = resp.content
                            return cover_response(resp.content)
                except Exception as e:
                    LOGGER.debug(f"Error fetching remote artist photo: {e}")
    except Exception as e:
        LOGGER.warning(f"Unhandled error in get_cover_art: {e}")

    # Fallback default artwork SVG (never return XML/JSON error on image route)
    return cover_response(default_svg, media_type="image/svg+xml")

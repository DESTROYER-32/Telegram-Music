import hashlib
import json
import time
import uuid
from typing import Any, AsyncIterator, Callable, Dict, List, Optional, Tuple, Union, cast
from fastapi import APIRouter, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from Backend.config import (
    Config,
    normalize_admin_role,
    validate_subsonic_password_strength,
)
from Backend.database.db import MusicDB
from Backend.logger import LOGGER
from Backend.metadata.enricher import LyricsEngine, MetadataEngine
from Backend.subsonic.auth import get_effective_subsonic_creds, safe_str_compare
from Backend.telegram import bot
from Backend.streaming.analytics import (
    StreamMonitor,
    detect_client_app,
    detect_client_device,
    extract_client_ip,
)
from Backend.streaming.utils import (
    LRUCache,
    normalize_audio_mime,
    parse_range_header,
    safe_content_disposition,
)

router = APIRouter(tags=["Subsonic API"])

SUBSONIC_VERSION = "1.16.1"
MAX_LIST_COUNT = 500
# Unknown-size tracks must still reserve something up front so quota checks
# cannot be bypassed by a missing/corrupt size in the database.
FALLBACK_RESERVE_BYTES = 20 * 1024 * 1024
# Cover art has no reliable persisted size. A small bounded reservation keeps
# quota enforcement active without falsely denying normal artwork requests.
COVER_ART_RESERVE_BYTES = 1 * 1024 * 1024
# Subsonic parameter bodies are small (credentials, ids, names). Unauthenticated
# /rest/* POSTs must not be able to force the server to buffer an unbounded body
# before authentication has a chance to reject the request.
MAX_PARAM_BODY_BYTES = 1 * 1024 * 1024
# REST password changes are an easy target for credential stuffing; reject
# placeholders and very short values before touching the database.
MIN_REST_PASSWORD_LENGTH = 8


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


def _body_scalar(value: Any) -> Optional[str]:
    """Return a JSON scalar as a plain string, or None for non-scalars.

    JSON objects/arrays are rejected: a dict such as ``{"$ne": None}`` would
    otherwise be passed straight into a Mongo query as an operator.
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)):
        return str(value)
    return None


def _plain_string(value: Any) -> str:
    """Return a plain string for ID-like and other scalar parameters."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return ""
    return str(value).strip()


def _id_param(params: Dict[str, Any], key: str) -> str:
    """Read an ID parameter, rejecting structured/operator values."""
    return _plain_string(params.get(key))


def _string_param(params: Dict[str, Any], key: str, default: str = "") -> str:
    return _plain_string(params.get(key)) or default


def _too_large_param_body() -> JSONResponse:
    response = subsonic_error(
        413, f"Request body too large (limit {MAX_PARAM_BODY_BYTES} bytes)"
    )
    # Keep the Subsonic failure envelope while also signalling the HTTP-level
    # overflow to proxies/clients that inspect status codes.
    response.status_code = 413
    return response


def _declared_body_too_large(request: Request) -> bool:
    """Reject an oversized body before reading it when length is declared."""
    try:
        declared = request.headers.get("content-length")
    except Exception:
        return False
    if declared is None:
        return False
    try:
        return int(declared) > MAX_PARAM_BODY_BYTES
    except (TypeError, ValueError):
        return False


async def _cache_bounded_param_body(request: Request) -> Optional[bool]:
    """Cache a size-capped body for Starlette requests.

    ``None`` means no streaming read happened (e.g. a mocked request whose
    ``json()``/``form()`` is supplied directly); ``False`` means the body
    overflowed the cap. Caching into ``_body`` keeps ``request.json()`` and
    ``request.form()`` working without a second, unbounded read.
    """
    if not isinstance(request, Request):
        return None
    cached = getattr(request, "_body", None)
    if isinstance(cached, (bytes, bytearray)):
        return len(cached) <= MAX_PARAM_BODY_BYTES
    chunks: List[bytes] = []
    total = 0
    try:
        async for chunk in request.stream():
            total += len(chunk)
            if total > MAX_PARAM_BODY_BYTES:
                return False
            chunks.append(chunk)
    except Exception:
        return None
    setattr(request, "_body", b"".join(chunks))
    return True


def _serialized_body_too_large(value: Any) -> bool:
    """Fallback size check for mocked/non-streaming bodies."""
    try:
        serialized = json.dumps(value, ensure_ascii=False)
        return len(serialized.encode("utf-8")) > MAX_PARAM_BODY_BYTES
    except (TypeError, ValueError):
        return False


async def get_params(request: Request) -> Union[Dict[str, Any], JSONResponse]:
    params = dict(request.query_params)
    if request.method in ("POST", "PUT"):
        content_type = str(request.headers.get("content-type") or "").lower()
        # Only the two body shapes parsed below are capped. Endpoints that read
        # the body themselves (e.g. audio uploads) never come through here.
        parses_body = (
            "application/x-www-form-urlencoded" in content_type
            or "multipart/form-data" in content_type
            or "application/json" in content_type
        )
        if parses_body:
            if _declared_body_too_large(request):
                return _too_large_param_body()
            bounded = await _cache_bounded_param_body(request)
            if bounded is False:
                return _too_large_param_body()
            try:
                if (
                    "application/x-www-form-urlencoded" in content_type
                    or "multipart/form-data" in content_type
                ):
                    form = await request.form()
                    values = {k: v for k, v in form.items() if isinstance(v, str)}
                    if _serialized_body_too_large(values):
                        return _too_large_param_body()
                    multi_values: Dict[str, List[str]] = {}
                    for k, v in form.multi_items():
                        if isinstance(v, str):
                            multi_values.setdefault(k, []).append(v)
                    request.state.form_multi_params = multi_values
                    params.update(values)
                elif "application/json" in content_type:
                    data = await request.json()
                    if _serialized_body_too_large(data):
                        return _too_large_param_body()
                    if isinstance(data, dict):
                        # Only scalars survive: structured JSON values can carry
                        # NoSQL operators and no endpoint needs a JSON array/map.
                        # Repeated query params remain available via get_param_list().
                        for key, value in data.items():
                            scalar = _body_scalar(value)
                            if scalar is not None:
                                params[str(key)] = scalar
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


def bounded_count(
    value: Any, default: int = MAX_LIST_COUNT, maximum: int = MAX_LIST_COUNT
) -> int:
    """Clamp a client-supplied count to a safe upper bound."""
    return max(0, min(safe_int(value, default), maximum))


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


def _weak_password_error() -> JSONResponse:
    return subsonic_error(
        0,
        f"Password must be at least {MIN_REST_PASSWORD_LENGTH} characters and "
        "must not be a known placeholder",
    )


def _strong_rest_password(value: Any) -> bool:
    """Validate a REST password before any credential or token write."""
    strong, _ = validate_subsonic_password_strength(value)
    return strong


def _auth_client_ip(params: dict, client_ip: Optional[str]) -> Optional[str]:
    if client_ip is None:
        client_ip = params.get("_client_ip")
    return client_ip if isinstance(client_ip, str) and client_ip.strip() else None


def _auth_failure(params: dict, client_ip: Optional[str] = None) -> JSONResponse:
    """Return a Subsonic auth error with rate-limit/API-key specific copy."""
    from Backend.subsonic.auth import is_ip_rate_limited

    ip = _auth_client_ip(params, client_ip)
    if ip and is_ip_rate_limited(ip):
        return subsonic_error(40, "Too many failed attempts. Please try again later.")
    if params.get("apiKey"):
        return subsonic_error(44, "Invalid or expired API key")
    return subsonic_error(40, "Wrong username or password")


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


async def _current_admin_role(username: str) -> Optional[bool]:
    """Return the account's current adminRole, or None if it has no user doc.

    Tokens and the environment-admin shortcut both carry stale admin claims.
    The role is read from Mongo on every decision: the in-memory user cache has
    a 300s TTL, so trusting it here would keep other workers granting admin
    long after an explicit demotion. A missing document means "no override"
    (False/None are handled by the caller); a failed lookup fails closed.
    """
    u = str(username or "").lower().strip()
    if not u:
        return None
    try:
        doc = await MusicDB.get_user(u)
    except Exception as exc:
        LOGGER.debug(f"Could not read current admin role for {u}: {exc}")
        return False
    if doc is None:
        return None
    if "adminRole" not in doc:
        # A profile-like upsert can create a document without a role field.
        # That is "no local override", not an explicit demotion: let the token
        # owner inherit the environment admin role when it is the effective
        # account. An explicit ``adminRole: false`` still overrides it.
        return None
    return normalize_admin_role(doc.get("adminRole"))


def _token_admin_allowed(owner: str, current_admin: Optional[bool]) -> bool:
    """Decide whether a token's stale admin claim may still be honoured.

    A live user document is authoritative: ``adminRole: false`` (or a failed
    lookup, which fails closed) always strips admin. With no document at all,
    only the effective Subsonic username may inherit the environment admin
    role; any other docless token owner is denied even if its token says admin.
    """
    from Backend.subsonic.auth import is_effective_subsonic_username

    if current_admin is None:
        return is_effective_subsonic_username(owner)
    return current_admin is True


async def authenticate_subsonic(
    params: dict, client_ip: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    """Authenticate a Subsonic request and return its *effective* identity.

    ``username`` is derived from validated credentials, never from a client
    supplied ``u`` when the request was authenticated with an API key/token.
    ``is_admin`` comes from the token document for token authentication and
    from the account role/configuration for password authentication. A local
    user document with ``adminRole: false`` always revokes admin, and a token
    owner without any document only inherits the environment admin role when
    it is the effective Subsonic username.
    """
    from Backend.subsonic.auth import (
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
        current_admin = await _current_admin_role(owner)
        return {
            "username": owner,
            "is_admin": bool(tok.get("is_admin")) and _token_admin_allowed(owner, current_admin),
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
            if safe_str_compare(str(t).lower(), expected.lower()):
                tok = await get_api_token_identity(secret)
                if tok:
                    token_value = secret
                break

    if tok and not str(tok.get("username") or "").strip():
        # An ownerless token has no identity to adopt. Reject it outright so it
        # cannot fall through to the environment-admin shortcut based on ``u``.
        return None

    if tok and tok.get("username"):
        owner = str(tok["username"]).lower().strip()
        # The validator requires the owner to match ``u``; re-check it so a
        # mocked/partial validator cannot enable spoofing.
        if u_clean and u_clean != owner:
            return None
        current_admin = await _current_admin_role(owner)
        return {
            "username": owner or u_clean,
            "is_admin": bool(tok.get("is_admin")) and _token_admin_allowed(owner, current_admin),
            "auth_method": "token",
            "token": tok,
            "token_value": token_value,
        }

    if not u_clean:
        return None

    current_admin = await _current_admin_role(u_clean)
    if current_admin is not None:
        # An existing account's role wins over the environment-admin shortcut.
        is_admin = current_admin
    else:
        expected_user, _ = get_effective_subsonic_creds()
        is_admin = u_clean == str(expected_user).lower().strip()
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
        return None, _auth_failure(params)
    if not identity.get("is_admin"):
        return None, subsonic_error(50, "Administrator privileges required")
    return identity, None


async def _deactivate_tokens_for_username(username: str) -> bool:
    """Revoke API tokens after a password change; report whether it succeeded.

    The DB layer owns this hook; look it up at call time so a partial startup
    cannot hide a failed revocation behind an unqualified success response.
    A transient DB error gets exactly one retry before the caller is told that
    credentials changed but tokens may still be live.
    """
    deactivate = getattr(MusicDB, "deactivate_tokens_for_username", None)
    if deactivate is None:
        LOGGER.error(
            f"MusicDB.deactivate_tokens_for_username is unavailable; tokens for {username} were not revoked"
        )
        return False
    for attempt in range(2):
        try:
            await deactivate(username)
            return True
        except Exception as exc:
            if attempt == 0:
                LOGGER.warning(f"Token deactivation failed for {username}; retrying: {exc}")
                continue
            LOGGER.error(f"Failed to deactivate tokens for {username} after retry: {exc}")
            return False
    return False


def _demotion_document_fields() -> Dict[str, Any]:
    """Fields for the minimal non-admin doc used by an explicit demotion."""
    return {"adminRole": False, "settingsRole": False}


def _revocation_failed_error(action: str) -> JSONResponse:
    return subsonic_error(
        0,
        f"{action} aborted: API token revocation failed after retry; "
        "no password was changed and tokens may still be active. "
        "Ask an administrator to revoke them before retrying.",
    )


def _credential_write_failed_error(action: str) -> JSONResponse:
    """Report a failed hash write that follows a successful token revocation."""
    return subsonic_error(
        0,
        f"{action} failed after API tokens were revoked; the stored password "
        "was not changed. Retry with a strong password.",
    )


async def _write_password_after_revocation(
    username: str, updates: Dict[str, Any], action: str
) -> Optional[JSONResponse]:
    """Revoke credentials first, then persist a new password hash.

    Token deactivation must precede the hash write: once the hash is stored, a
    failed revocation would leave old tokens valid alongside the new password.
    Sessions and the hash are only touched after revocation is confirmed.
    """
    if not await _deactivate_tokens_for_username(username):
        return _revocation_failed_error(action)
    try:
        await MusicDB.delete_user_sessions(username)
        changed = await MusicDB.update_user(username, updates)
    except Exception as exc:
        LOGGER.error(f"{action} failed after token revocation for {username}: {exc}")
        return _credential_write_failed_error(action)
    if changed is False:
        return _credential_write_failed_error(action)
    return None


def _playlist_owner(identity: Dict[str, Any]) -> Optional[str]:
    """Owner filter for playlist DB calls; admins see/modify every playlist."""
    if identity.get("is_admin"):
        return None
    return str(identity.get("username") or "").lower().strip() or ""


async def _playlist_write_error(
    playlist_id: str, identity: Dict[str, Any]
) -> Optional[JSONResponse]:
    """Reject writes to playlists owned by somebody else.

    The DB owner filter permits reads of public playlists, so writes need an
    explicit owner comparison before the update/delete is issued.
    """
    if identity.get("is_admin"):
        return None
    owner = _playlist_owner(identity)
    pl = await MusicDB.get_playlist(playlist_id, owner=owner)
    if not pl:
        return subsonic_error(70, "Playlist not found")
    if str(pl.get("owner") or "").lower().strip() != owner:
        return subsonic_error(50, "Administrator privileges required")
    return None


def get_param_list(params: Dict[str, Any], request: Request, key: str) -> List[str]:
    vals = request.query_params.getlist(key)
    if not vals:
        form_multi = getattr(getattr(request, "state", None), "form_multi_params", None)
        if isinstance(form_multi, dict) and key in form_multi:
            vals = [_plain_string(x) for x in form_multi[key]]
    if not vals and key in params:
        v = params[key]
        if isinstance(v, list):
            vals = [_plain_string(x) for x in v]
        elif isinstance(v, str):
            vals = [v]
    return [v for v in vals if v]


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
    if isinstance(params, JSONResponse):
        return params
    if not await check_auth(params):
        return _auth_failure(params)
    return subsonic_response({})


@router.api_route("/rest/getLicense", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getLicense.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getLicense", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getLicense.view", methods=["GET", "POST", "HEAD"])
async def get_license(request: Request):
    params = await get_params(request)
    if isinstance(params, JSONResponse):
        return params
    if not await check_auth(params):
        return _auth_failure(params)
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
    if isinstance(params, JSONResponse):
        return params
    if not await check_auth(params):
        return _auth_failure(params)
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
    if isinstance(params, JSONResponse):
        return params
    identity = await authenticate_subsonic(params)
    if not identity:
        return _auth_failure(params)
    effective_user = identity["username"]
    # Token clients cannot select an identity via ``u``; the token owner is
    # the only "self" they may query without admin privileges.
    requested = params.get("username")
    if requested is None and identity.get("auth_method") != "apiKey":
        requested = params.get("u")
    admin_username, _ = get_effective_subsonic_creds()
    admin_name = str(admin_username or Config.SUBSONIC_USER or "admin").strip()
    admin_key = admin_name.lower()
    target_username = _plain_string(requested) or effective_user or admin_name
    u_clean = target_username.lower().strip()
    if not identity.get("is_admin") and u_clean != str(effective_user).lower().strip():
        return subsonic_error(50, "Administrator privileges required")
    user_doc = await MusicDB.get_user(u_clean)
    if not user_doc:
        if u_clean == admin_key:
            user_doc = {
                "username": admin_name,
                "email": f"{admin_key}@local",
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
    elif u_clean == admin_key and "adminRole" not in user_doc:
        user_doc = {**user_doc, "adminRole": True, "settingsRole": True}
    return subsonic_response({"user": _format_user(user_doc)})


@router.api_route("/rest/getUsers", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getUsers.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getUsers", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getUsers.view", methods=["GET", "POST", "HEAD"])
async def get_users(request: Request):
    params = await get_params(request)
    if isinstance(params, JSONResponse):
        return params
    _, error = await _require_admin(params)
    if error:
        return error
    admin_username, _ = get_effective_subsonic_creds()
    admin_name = str(admin_username or Config.SUBSONIC_USER or "admin").strip()
    admin_key = admin_name.lower()
    db_users = await MusicDB.get_users()
    user_map = {}
    for u in db_users:
        key = str(u.get("username") or "").lower().strip()
        if key == admin_key and "adminRole" not in u:
            u = {**u, "adminRole": True, "settingsRole": True}
        user_map[key] = _format_user(u)
    if admin_key not in user_map:
        user_map[admin_key] = _format_user({
            "username": admin_name,
            "email": f"{admin_key}@local",
            "adminRole": True,
            "settingsRole": True,
            "downloadRole": True,
            "playlistRole": True,
            "coverArtRole": True,
            "streamRole": True,
            "shareRole": True,
        })
    return subsonic_response({"users": {"user": list(user_map.values())}})


@router.api_route("/rest/createUser", methods=["GET", "POST"])
@router.api_route("/rest/createUser.view", methods=["GET", "POST"])
@router.api_route("/rest/rest/createUser", methods=["GET", "POST"])
@router.api_route("/rest/rest/createUser.view", methods=["GET", "POST"])
async def create_user(request: Request):
    if request.method == "HEAD":
        return Response(status_code=405)
    params = await get_params(request)
    if isinstance(params, JSONResponse):
        return params
    _, error = await _require_admin(params)
    if error:
        return error
    username = _string_param(params, "username")
    password = params.get("password")
    if not username or not password:
        return subsonic_error(10, "Required parameter missing: username or password")
    if not _strong_rest_password(password):
        return _weak_password_error()
    email = params.get("email", f"{username}@local")
    admin_role = normalize_admin_role(params.get("adminRole"))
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


@router.api_route("/rest/updateUser", methods=["GET", "POST"])
@router.api_route("/rest/updateUser.view", methods=["GET", "POST"])
@router.api_route("/rest/rest/updateUser", methods=["GET", "POST"])
@router.api_route("/rest/rest/updateUser.view", methods=["GET", "POST"])
async def update_user(request: Request):
    if request.method == "HEAD":
        return Response(status_code=405)
    params = await get_params(request)
    if isinstance(params, JSONResponse):
        return params
    _, error = await _require_admin(params)
    if error:
        return error
    username = params.get("username")
    if not username:
        return subsonic_error(10, "Required parameter missing: username")
    updates: Dict[str, Any] = {}
    if "password" in params:
        if not _strong_rest_password(params["password"]):
            return _weak_password_error()
        updates["password"] = params["password"]
    if "email" in params:
        updates["email"] = params["email"]
    demote_admin = False
    if "adminRole" in params:
        admin_role = normalize_admin_role(params["adminRole"])
        demote_admin = not admin_role
        updates["adminRole"] = admin_role
    if "scrobblingEnabled" in params:
        updates["scrobblingEnabled"] = params["scrobblingEnabled"] in ("true", "1", True)
    if demote_admin:
        # Env-only admins have no user doc to update. Persist a minimal
        # non-admin doc *before* any password write, so a password supplied
        # with an explicit demotion is stored by the following update instead
        # of being dropped into a passwordless doc. A requested grant is
        # deliberately not honoured here: fail closed rather than invent an
        # account.
        if not await MusicDB.ensure_local_user_document(
            username, _demotion_document_fields()
        ):
            return subsonic_error(70, "User not found or update failed")
    if "password" in updates:
        # A password reset must invalidate every already signed-in session and
        # every previously issued API token. Revocation happens first, then
        # the hash write; failures are reported instead of claiming success.
        error = await _write_password_after_revocation(username, updates, "Password update")
        if error:
            return error
    else:
        changed = await MusicDB.update_user(username, updates)
        if changed is False:
            return subsonic_error(70, "User not found or update failed")
    if demote_admin:
        # API tokens carry their own admin claim, so a demotion must strip it
        # as well; MusicDB owns the case-insensitive username matching here.
        await MusicDB.revoke_admin_tokens(username)
        if "password" not in updates:
            await MusicDB.delete_user_sessions(username)
    from Backend.subsonic.auth import cache_user, uncache_user
    uncache_user(username)
    user_doc = await MusicDB.get_user(username)
    if user_doc:
        cache_user(user_doc)
    return subsonic_response({})


@router.api_route("/rest/deleteUser", methods=["GET", "POST"])
@router.api_route("/rest/deleteUser.view", methods=["GET", "POST"])
@router.api_route("/rest/rest/deleteUser", methods=["GET", "POST"])
@router.api_route("/rest/rest/deleteUser.view", methods=["GET", "POST"])
async def delete_user(request: Request):
    if request.method == "HEAD":
        return Response(status_code=405)
    params = await get_params(request)
    if isinstance(params, JSONResponse):
        return params
    _, error = await _require_admin(params)
    if error:
        return error
    username = _string_param(params, "username")
    if not username:
        return subsonic_error(10, "Required parameter missing: username")
    deleted = await MusicDB.delete_user(username)
    if not deleted:
        return subsonic_error(70, "User not found")
    from Backend.subsonic.auth import uncache_user
    uncache_user(username)
    return subsonic_response({})


async def _ensure_env_admin_password_document(
    username: str, identity: Dict[str, Any]
) -> bool:
    """Give an env-only admin a user doc so its password can be rotated.

    This path is deliberately restricted to an authenticated admin acting on
    the effective Subsonic account. A non-admin can never create a doc (and thus
    cannot establish a local credential) through ``changePassword``. The doc is
    created *without* a password hash: revocation must succeed before the hash
    is written, and the shared write path persists it afterwards.
    """
    from Backend.subsonic.auth import is_effective_subsonic_username

    if not identity.get("is_admin") or not is_effective_subsonic_username(username):
        return False
    # The ensure API only applies $setOnInsert fields, so a concurrently created
    # doc keeps its own roles and credentials. The env admin stays an admin.
    return bool(
        await MusicDB.ensure_local_user_document(
            username, {"adminRole": True, "settingsRole": True}
        )
    )


@router.api_route("/rest/changePassword", methods=["GET", "POST"])
@router.api_route("/rest/changePassword.view", methods=["GET", "POST"])
@router.api_route("/rest/rest/changePassword", methods=["GET", "POST"])
@router.api_route("/rest/rest/changePassword.view", methods=["GET", "POST"])
async def change_password(request: Request):
    if request.method == "HEAD":
        return Response(status_code=405)
    params = await get_params(request)
    if isinstance(params, JSONResponse):
        return params
    identity = await authenticate_subsonic(params)
    if not identity:
        return _auth_failure(params)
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
    if not _strong_rest_password(new_password):
        return _weak_password_error()
    if not identity.get("is_admin") and str(username).lower().strip() != effective_user:
        return subsonic_error(50, "Administrator privileges required")
    # Establish whether the target can be written before revoking anything.
    # An environment-only admin has no document; bootstrap a role-only doc for
    # the effective account, never for an arbitrary username.
    try:
        existing = await MusicDB.get_user(username)
    except Exception as exc:
        LOGGER.debug(f"Could not look up password change target {username}: {exc}")
        return subsonic_error(70, "User not found or password change failed")
    if existing is None and not await _ensure_env_admin_password_document(username, identity):
        return subsonic_error(70, "User not found or password change failed")
    error = await _write_password_after_revocation(
        username, {"password": new_password}, "Password change"
    )
    if error:
        return error
    from Backend.subsonic.auth import cache_user, uncache_user
    uncache_user(username)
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
    if isinstance(params, JSONResponse):
        return params
    if not await check_auth(params):
        return _auth_failure(params)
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
    if isinstance(params, JSONResponse):
        return params
    if not await check_auth(params):
        return _auth_failure(params)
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
    if isinstance(params, JSONResponse):
        return params
    if not await check_auth(params):
        return _auth_failure(params)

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
    if isinstance(params, JSONResponse):
        return params
    if not await check_auth(params):
        return _auth_failure(params)

    artist_id = _id_param(params, "id")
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
    if isinstance(params, JSONResponse):
        return params
    if not await check_auth(params):
        return _auth_failure(params)

    album_id = _id_param(params, "id")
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
    if isinstance(params, JSONResponse):
        return params
    identity = await authenticate_subsonic(params)
    if not identity:
        return _auth_failure(params)

    size = bounded_count(params.get("size", MAX_LIST_COUNT))
    offset = max(0, safe_int(params.get("offset", 0), 0))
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
    if isinstance(params, JSONResponse):
        return params
    identity = await authenticate_subsonic(params)
    if not identity:
        return _auth_failure(params)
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


@router.api_route("/rest/star", methods=["GET", "POST"])
@router.api_route("/rest/star.view", methods=["GET", "POST"])
@router.api_route("/rest/rest/star", methods=["GET", "POST"])
@router.api_route("/rest/rest/star.view", methods=["GET", "POST"])
async def star(request: Request):
    if request.method == "HEAD":
        return Response(status_code=405)
    params = await get_params(request)
    if isinstance(params, JSONResponse):
        return params
    identity = await authenticate_subsonic(params)
    if not identity:
        return _auth_failure(params)
    u = identity["username"]
    song_ids = get_param_list(params, request, "id")
    album_ids = get_param_list(params, request, "albumId")
    artist_ids = get_param_list(params, request, "artistId")
    await MusicDB.star_items(username=u, song_ids=song_ids, album_ids=album_ids, artist_ids=artist_ids)
    return subsonic_response({})


@router.api_route("/rest/unstar", methods=["GET", "POST"])
@router.api_route("/rest/unstar.view", methods=["GET", "POST"])
@router.api_route("/rest/rest/unstar", methods=["GET", "POST"])
@router.api_route("/rest/rest/unstar.view", methods=["GET", "POST"])
async def unstar(request: Request):
    if request.method == "HEAD":
        return Response(status_code=405)
    params = await get_params(request)
    if isinstance(params, JSONResponse):
        return params
    identity = await authenticate_subsonic(params)
    if not identity:
        return _auth_failure(params)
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
    if isinstance(params, JSONResponse):
        return params
    if not await check_auth(params):
        return _auth_failure(params)

    artist_id = _id_param(params, "id")
    artist = await MusicDB.get_artist(artist_id) if artist_id else None
    artist_name = artist["name"] if artist else _string_param(params, "name")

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
    if isinstance(params, JSONResponse):
        return params
    if not await check_auth(params):
        return _auth_failure(params)

    album_id = _id_param(params, "id")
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
    if isinstance(params, JSONResponse):
        return params
    if not await check_auth(params):
        return _auth_failure(params)
    track_id = _id_param(params, "id")
    count = bounded_count(params.get("count", 50), default=50)
    songs = []
    if track_id and count > 0:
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
    if isinstance(params, JSONResponse):
        return params
    if not await check_auth(params):
        return _auth_failure(params)

    artist = _string_param(params, "artist")
    title = _string_param(params, "title")
    track_id = _id_param(params, "id")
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
    if isinstance(params, JSONResponse):
        return params
    if not await check_auth(params):
        return _auth_failure(params)

    track_id = _id_param(params, "id")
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
    if isinstance(params, JSONResponse):
        return params
    if not await check_auth(params):
        return _auth_failure(params)
    return subsonic_response({"bookmarks": {"bookmark": []}})


@router.api_route("/rest/createBookmark", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/createBookmark.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/createBookmark", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/createBookmark.view", methods=["GET", "POST", "HEAD"])
async def create_bookmark(request: Request):
    params = await get_params(request)
    if isinstance(params, JSONResponse):
        return params
    if not await check_auth(params):
        return _auth_failure(params)
    return subsonic_response({})


@router.api_route("/rest/deleteBookmark", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/deleteBookmark.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/deleteBookmark", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/deleteBookmark.view", methods=["GET", "POST", "HEAD"])
async def delete_bookmark(request: Request):
    params = await get_params(request)
    if isinstance(params, JSONResponse):
        return params
    if not await check_auth(params):
        return _auth_failure(params)
    return subsonic_response({})


# --- Podcasts (Subsonic 1.16+ Compatibility) ---

@router.api_route("/rest/getPodcasts", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getPodcasts.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getPodcasts", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getPodcasts.view", methods=["GET", "POST", "HEAD"])
async def get_podcasts(request: Request):
    params = await get_params(request)
    if isinstance(params, JSONResponse):
        return params
    if not await check_auth(params):
        return _auth_failure(params)
    return subsonic_response({"podcasts": {"channel": []}})


@router.api_route("/rest/getNewestPodcasts", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getNewestPodcasts.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getNewestPodcasts", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getNewestPodcasts.view", methods=["GET", "POST", "HEAD"])
async def get_newest_podcasts(request: Request):
    params = await get_params(request)
    if isinstance(params, JSONResponse):
        return params
    if not await check_auth(params):
        return _auth_failure(params)
    return subsonic_response({"newestPodcasts": {"episode": []}})


@router.api_route("/rest/refreshPodcasts", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/refreshPodcasts.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/refreshPodcasts", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/refreshPodcasts.view", methods=["GET", "POST", "HEAD"])
async def refresh_podcasts(request: Request):
    params = await get_params(request)
    if isinstance(params, JSONResponse):
        return params
    if not await check_auth(params):
        return _auth_failure(params)
    return subsonic_response({})


@router.api_route("/rest/createPodcastChannel", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/createPodcastChannel.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/createPodcastChannel", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/createPodcastChannel.view", methods=["GET", "POST", "HEAD"])
async def create_podcast_channel(request: Request):
    params = await get_params(request)
    if isinstance(params, JSONResponse):
        return params
    if not await check_auth(params):
        return _auth_failure(params)
    return subsonic_response({})


@router.api_route("/rest/deletePodcastChannel", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/deletePodcastChannel.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/deletePodcastChannel", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/deletePodcastChannel.view", methods=["GET", "POST", "HEAD"])
async def delete_podcast_channel(request: Request):
    params = await get_params(request)
    if isinstance(params, JSONResponse):
        return params
    if not await check_auth(params):
        return _auth_failure(params)
    return subsonic_response({})


@router.api_route("/rest/deletePodcastEpisode", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/deletePodcastEpisode.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/deletePodcastEpisode", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/deletePodcastEpisode.view", methods=["GET", "POST", "HEAD"])
async def delete_podcast_episode(request: Request):
    params = await get_params(request)
    if isinstance(params, JSONResponse):
        return params
    if not await check_auth(params):
        return _auth_failure(params)
    return subsonic_response({})


@router.api_route("/rest/downloadPodcastEpisode", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/downloadPodcastEpisode.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/downloadPodcastEpisode", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/downloadPodcastEpisode.view", methods=["GET", "POST", "HEAD"])
async def download_podcast_episode(request: Request):
    params = await get_params(request)
    if isinstance(params, JSONResponse):
        return params
    if not await check_auth(params):
        return _auth_failure(params)
    return subsonic_response({})


@router.api_route("/rest/getNowPlaying", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getNowPlaying.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getNowPlaying", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getNowPlaying.view", methods=["GET", "POST", "HEAD"])
async def get_now_playing(request: Request):
    params = await get_params(request)
    if isinstance(params, JSONResponse):
        return params
    if not await check_auth(params):
        return _auth_failure(params)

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
    if isinstance(params, JSONResponse):
        return params
    if not await check_auth(params):
        return _auth_failure(params)

    song_id = _id_param(params, "id")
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
    if isinstance(params, JSONResponse):
        return params
    if not await check_auth(params):
        return _auth_failure(params)

    q = _string_param(params, "query")
    art_offset = max(0, safe_int(params.get("artistOffset", 0), 0))
    art_count = bounded_count(params.get("artistCount", MAX_LIST_COUNT))
    alb_offset = max(0, safe_int(params.get("albumOffset", 0), 0))
    alb_count = bounded_count(params.get("albumCount", MAX_LIST_COUNT))
    song_offset = max(0, safe_int(params.get("songOffset", 0), 0))
    song_count = bounded_count(params.get("songCount", MAX_LIST_COUNT))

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
    if isinstance(params, JSONResponse):
        return params
    if not await check_auth(params):
        return _auth_failure(params)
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
    if isinstance(params, JSONResponse):
        return params
    if not await check_auth(params):
        return _auth_failure(params)
    size = bounded_count(params.get("size", 10), default=10)
    genre = _string_param(params, "genre")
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
    if isinstance(params, JSONResponse):
        return params
    if not await check_auth(params):
        return _auth_failure(params)
    genre = _string_param(params, "genre")
    count = bounded_count(params.get("count", 10), default=10)
    offset = max(0, safe_int(params.get("offset", 0), 0))
    tracks = await MusicDB.get_songs_by_genre(genre=genre, count=count, offset=offset)
    return subsonic_response({"songsByGenre": {"song": [_format_song(tr) for tr in tracks]}})


@router.api_route("/rest/getTopSongs", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getTopSongs.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getTopSongs", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getTopSongs.view", methods=["GET", "POST", "HEAD"])
async def get_top_songs(request: Request):
    params = await get_params(request)
    if isinstance(params, JSONResponse):
        return params
    if not await check_auth(params):
        return _auth_failure(params)
    artist = _string_param(params, "artist")
    count = bounded_count(params.get("count", 50), default=50)
    tracks = await MusicDB.get_top_songs(artist_name=artist, count=count)
    return subsonic_response({"topSongs": {"song": [_format_song(tr) for tr in tracks]}})


@router.api_route("/rest/getPlaylists", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getPlaylists.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getPlaylists", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getPlaylists.view", methods=["GET", "POST", "HEAD"])
async def get_playlists(request: Request):
    params = await get_params(request)
    if isinstance(params, JSONResponse):
        return params
    identity = await authenticate_subsonic(params)
    if not identity:
        return _auth_failure(params)
    playlists = await MusicDB.get_playlists(owner=_playlist_owner(identity))

    # Dynamic Smart Playlists
    sub_pls = [
        {"id": "smart-on-repeat", "name": "On Repeat", "comment": "Your most played tracks lately", "owner": "system", "public": True, "songCount": 50, "duration": 0, "created": 0, "changed": 0, "coverArt": "pl-smart-on-repeat"},
        {"id": "smart-your-top", "name": "Your Top Songs", "comment": "Your all-time most played tracks", "owner": "system", "public": True, "songCount": 50, "duration": 0, "created": 0, "changed": 0, "coverArt": "pl-smart-your-top"},
        {"id": "smart-recently-played", "name": "Recently Played", "comment": "Recently streamed tracks", "owner": "system", "public": True, "songCount": 50, "duration": 0, "created": 0, "changed": 0, "coverArt": "pl-smart-recently-played"},
        {"id": "smart-recently-added", "name": "Recently Added", "comment": "Latest tracks indexed into library", "owner": "system", "public": True, "songCount": 50, "duration": 0, "created": 0, "changed": 0, "coverArt": "pl-smart-recently-added"},
        {"id": "smart-top-played", "name": "Top 50 Most Played", "comment": "Most streamed tracks in library", "owner": "system", "public": True, "songCount": 50, "duration": 0, "created": 0, "changed": 0, "coverArt": "pl-smart-top-played"},
        {"id": "smart-never-played", "name": "Never Played", "comment": "Tracks you haven't streamed yet", "owner": "system", "public": True, "songCount": 50, "duration": 0, "created": 0, "changed": 0, "coverArt": "pl-smart-never-played"},
        {"id": "smart-new-this-week", "name": "New This Week", "comment": "Tracks added in the last 7 days", "owner": "system", "public": True, "songCount": 100, "duration": 0, "created": 0, "changed": 0, "coverArt": "pl-smart-new-this-week"},
        {"id": "smart-throwback", "name": "Throwback Mix", "comment": "A random mix from your older library", "owner": "system", "public": True, "songCount": 100, "duration": 0, "created": 0, "changed": 0, "coverArt": "pl-smart-throwback"},
        {"id": "smart-random-100", "name": "Dynamic Random Mix", "comment": "100 randomized tracks from your cloud", "owner": "system", "public": True, "songCount": 100, "duration": 0, "created": 0, "changed": 0, "coverArt": "pl-smart-random-100"},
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
    if isinstance(params, JSONResponse):
        return params
    identity = await authenticate_subsonic(params)
    if not identity or not identity.get("username"):
        return _auth_failure(params)
    pl_id = _id_param(params, "id")
    if not pl_id:
        return subsonic_error(10, "Required parameter is missing: id")

    if pl_id.startswith("smart-"):
        pl = await MusicDB.get_smart_playlist(pl_id, username=identity["username"])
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

    pl = await MusicDB.get_playlist(pl_id, owner=_playlist_owner(identity))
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


@router.api_route("/rest/createPlaylist", methods=["GET", "POST"])
@router.api_route("/rest/createPlaylist.view", methods=["GET", "POST"])
@router.api_route("/rest/rest/createPlaylist", methods=["GET", "POST"])
@router.api_route("/rest/rest/createPlaylist.view", methods=["GET", "POST"])
async def create_playlist(request: Request):
    if request.method == "HEAD":
        return Response(status_code=405)
    params = await get_params(request)
    if isinstance(params, JSONResponse):
        return params
    identity = await authenticate_subsonic(params)
    if not identity:
        return _auth_failure(params)
    u = identity["username"]
    if not u:
        return _auth_failure(params)
    name = _string_param(params, "name")
    playlist_id = _id_param(params, "playlistId")
    song_ids = get_param_list(params, request, "songId")
    owner = _playlist_owner(identity)

    if playlist_id:
        error = await _playlist_write_error(playlist_id, identity)
        if error:
            return error
        ok = await MusicDB.update_playlist(
            playlist_id=playlist_id,
            name=name if "name" in params else None,
            song_ids_to_add=song_ids,
            owner=owner,
            replace_tracks=True,
        )
        if not ok:
            return subsonic_error(70, "Playlist not found")
        pl_id = playlist_id
    else:
        if not name:
            return subsonic_error(10, "Required parameter is missing: name")
        pl_id = await MusicDB.create_playlist(name=name, song_ids=song_ids, owner=u)

    pl = await MusicDB.get_playlist(pl_id, owner=owner)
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


@router.api_route("/rest/updatePlaylist", methods=["GET", "POST"])
@router.api_route("/rest/updatePlaylist.view", methods=["GET", "POST"])
@router.api_route("/rest/rest/updatePlaylist", methods=["GET", "POST"])
@router.api_route("/rest/rest/updatePlaylist.view", methods=["GET", "POST"])
async def update_playlist(request: Request):
    if request.method == "HEAD":
        return Response(status_code=405)
    params = await get_params(request)
    if isinstance(params, JSONResponse):
        return params
    identity = await authenticate_subsonic(params)
    if not identity or not identity.get("username"):
        return _auth_failure(params)
    playlist_id = _id_param(params, "playlistId")
    if not playlist_id:
        return subsonic_error(10, "Required parameter is missing: playlistId")
    name = _string_param(params, "name") if "name" in params else None
    comment = _string_param(params, "comment") if "comment" in params else None
    public = (params.get("public") in ("true", "1", True)) if "public" in params else None
    song_ids_to_add = get_param_list(params, request, "songIdToAdd")
    rem_strs = get_param_list(params, request, "songIndexToRemove")
    song_indices_to_remove = [int(x) for x in rem_strs if x.isdigit()]

    error = await _playlist_write_error(playlist_id, identity)
    if error:
        return error
    ok = await MusicDB.update_playlist(
        playlist_id=playlist_id,
        name=name,
        comment=comment,
        public=public,
        song_ids_to_add=song_ids_to_add,
        song_indices_to_remove=song_indices_to_remove,
        owner=_playlist_owner(identity),
    )
    if not ok:
        return subsonic_error(70, "Playlist not found")
    return subsonic_response({})


@router.api_route("/rest/deletePlaylist", methods=["GET", "POST"])
@router.api_route("/rest/deletePlaylist.view", methods=["GET", "POST"])
@router.api_route("/rest/rest/deletePlaylist", methods=["GET", "POST"])
@router.api_route("/rest/rest/deletePlaylist.view", methods=["GET", "POST"])
async def delete_playlist(request: Request):
    if request.method == "HEAD":
        return Response(status_code=405)
    params = await get_params(request)
    if isinstance(params, JSONResponse):
        return params
    identity = await authenticate_subsonic(params)
    if not identity or not identity.get("username"):
        return _auth_failure(params)
    playlist_id = _id_param(params, "id")
    if not playlist_id:
        return subsonic_error(10, "Required parameter is missing: id")
    error = await _playlist_write_error(playlist_id, identity)
    if error:
        return error
    ok = await MusicDB.delete_playlist(playlist_id, owner=_playlist_owner(identity))
    if not ok:
        return subsonic_error(70, "Playlist not found")
    return subsonic_response({})


@router.api_route("/rest/getTranscodeDecision", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getTranscodeDecision.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getTranscodeDecision", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getTranscodeDecision.view", methods=["GET", "POST", "HEAD"])
async def get_transcode_decision(request: Request):
    params = await get_params(request)
    if isinstance(params, JSONResponse):
        return params
    if not await check_auth(params):
        return _auth_failure(params)
    return subsonic_response({
        "transcodeDecision": {
            "transcode": False
        }
    })


@router.api_route("/rest/scrobble", methods=["GET", "POST"])
@router.api_route("/rest/scrobble.view", methods=["GET", "POST"])
@router.api_route("/rest/rest/scrobble", methods=["GET", "POST"])
@router.api_route("/rest/rest/scrobble.view", methods=["GET", "POST"])
async def scrobble(request: Request):
    if request.method == "HEAD":
        return Response(status_code=405)
    params = await get_params(request)
    if isinstance(params, JSONResponse):
        return params
    identity = await authenticate_subsonic(params)
    if not identity or not identity.get("username"):
        return _auth_failure(params)
    track_ids = get_param_list(params, request, "id")
    raw_submission = params.get("submission")
    submission = (
        raw_submission not in ("false", "0", False)
        if raw_submission is not None
        else True
    )
    if track_ids and submission:
        client_ip = extract_client_ip(request)
        user_agent = request.headers.get("User-Agent", "Subsonic")
        for track_id in track_ids:
            track = await MusicDB.get_track(track_id)
            if track:
                session = {
                    "track_id": track_id,
                    "username": identity["username"],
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


async def _reserve_token_quota(token_value: str, reserve_bytes: int) -> float:
    """Reserve bandwidth before any bytes are sent; return the reservation time.

    Token-authenticated streaming endpoints share this mapping so a rejected
    reservation cannot fall through to an unmetered response. The timestamp is
    captured *after* the reserve succeeds: the DB may settle and reset a stale
    window as part of that call, and using a pre-call timestamp would bill the
    reservation to the old window and settle it again in the new one.
    """
    allowed, reason = await MusicDB.check_and_reserve_token_quota(
        token_value, reserve_bytes
    )
    if not allowed:
        if "limit_exceeded" in str(reason):
            raise HTTPException(
                status_code=429, detail="Bandwidth quota exceeded. Please try again later."
            )
        raise HTTPException(status_code=403, detail="Invalid or expired API token. Please sign in again.")
    return time.time()


async def _record_stream_usage(
    token_value: str,
    streamed_bytes: int,
    reserved_bytes: int,
    reserved_at: float = 0.0,
    username: str = "",
    settlement_id: str = "",
) -> bool:
    """Settle a reservation once, retrying a transient failure exactly once.

    A successful settlement is never repeated: the retry only happens after an
    exception, so the actual-byte accounting is applied once per reservation.
    ``settlement_id`` is minted once per reservation and forwarded on both tries
    so a partially applied retry can be deduplicated by the DB layer. Logs carry
    the owner and byte counts only: token values are credentials, so not even a
    prefix belongs in an ERROR log.
    """
    record = getattr(MusicDB, "record_token_usage", None)
    if record is None:
        LOGGER.error(
            f"Quota settlement unavailable for user={username or 'unknown'} "
            f"streamed={streamed_bytes} reserved={reserved_bytes}"
        )
        return False
    for attempt in range(2):
        try:
            await record(
                token_value,
                streamed_bytes,
                reserved_bytes=reserved_bytes,
                reserved_at=reserved_at,
                settlement_id=settlement_id,
            )
            return True
        except Exception as exc:
            if attempt == 0:
                LOGGER.warning(
                    f"Quota settlement failed for user={username or 'unknown'} "
                    f"streamed={streamed_bytes} reserved={reserved_bytes}; retrying: {exc}"
                )
                continue
            LOGGER.error(
                f"Quota settlement failed after retry for user={username or 'unknown'} "
                f"streamed={streamed_bytes} reserved={reserved_bytes}: {exc}"
            )
            return False
    return False


async def _counted_stream(
    source: Any,
    token_value: str,
    reserved_bytes: int,
    reserved_at: float = 0.0,
    username: str = "",
    settlement_id: str = "",
) -> AsyncIterator[bytes]:
    """Wrap a sync/async stream, recording usage when it finishes or closes."""
    streamed = 0
    try:
        if hasattr(source, "__aiter__"):
            async for chunk in source:
                if chunk:
                    streamed += len(chunk)
                yield cast(bytes, chunk)
        else:
            for chunk in source:
                if chunk:
                    streamed += len(chunk)
                yield cast(bytes, chunk)
    finally:
        await _record_stream_usage(
            token_value, streamed, reserved_bytes, reserved_at, username, settlement_id
        )


@router.api_route("/rest/stream", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/stream.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/stream", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/stream.view", methods=["GET", "POST", "HEAD"])
async def stream_song(
    request: Request,
    range_header: Optional[str] = Header(None, alias="Range"),
):
    params = await get_params(request)
    if isinstance(params, JSONResponse):
        return params
    identity = await authenticate_subsonic(params)
    if not identity:
        return _auth_failure(params)

    # Token-authenticated streams reserve quota atomically before any bytes are
    # sent. Password streams have no token to account to.
    token_value: Optional[str] = _plain_string(identity.get("token_value")) or None

    track_id = _id_param(params, "id")
    if not track_id:
        raise HTTPException(status_code=400, detail="Missing track id")

    track = await MusicDB.get_track(track_id)
    if not track:
        raise HTTPException(status_code=404, detail="Track not found")

    if not bot.streamer:
        raise HTTPException(status_code=503, detail="Telegram streaming engine is not initialized")

    file_size = safe_int(track.get("size", 0), 0)
    has_range = bool(range_header and file_size > 0)
    if file_size > 0:
        start, end = parse_range_header(range_header or "", file_size)
        req_len = end - start + 1
    else:
        start, end = 0, 0
        req_len = None

    reserve_bytes = req_len if req_len is not None and req_len > 0 else FALLBACK_RESERVE_BYTES
    reserved_at = 0.0
    settlement_id = ""
    if token_value and request.method != "HEAD":
        settlement_id = uuid.uuid4().hex
        reserved_at = await _reserve_token_quota(token_value, reserve_bytes)

    mime = normalize_audio_mime(track.get("file_name", "audio.mp3"), track.get("mime_type"))
    file_name = _string_param({"file_name": track.get("file_name")}, "file_name", "audio.mp3")

    headers = {
        "Accept-Ranges": "bytes",
        "Content-Type": mime,
        # No wildcard here: the global CORS middleware handles allowed origins.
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
        query_client=_string_param(params, "c"),
    )
    client_device = detect_client_device(request.headers.get("user-agent", ""))

    generator: Any
    try:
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
        raw_generator = bot.streamer.stream_range(
            chat_id=track["channel_id"],
            message_id=track["message_id"],
            start_byte=start,
            end_byte=end,
            stream_id=stream_id,
        )
    except Exception:
        if token_value and reserved_at:
            await _record_stream_usage(
                token_value, 0, reserve_bytes, reserved_at, identity["username"], settlement_id
            )
        raise

    if token_value:
        generator = _counted_stream(
            raw_generator, token_value, reserve_bytes, reserved_at, identity["username"], settlement_id
        )
    else:
        generator = raw_generator

    status_code = 206 if has_range else 200
    return StreamingResponse(generator, status_code=status_code, headers=headers)


_COVER_CACHE: LRUCache[str, bytes] = LRUCache(maxsize=300, ttl=86400.0)


def _detect_image_media_type(content: bytes, fallback: str = "image/jpeg") -> str:
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp"
    if content.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    head = content[:256].lstrip()
    if head.startswith(b"<svg") or (head.startswith(b"<?xml") and b"<svg" in head):
        return "image/svg+xml"
    return fallback


def cover_response(content: bytes, media_type: str = "image/jpeg") -> Response:
    if media_type == "image/jpeg":
        media_type = _detect_image_media_type(content, media_type)
    etag = hashlib.md5(content).hexdigest()
    return Response(
        content=content,
        media_type=media_type,
        headers={
            "Cache-Control": "private, max-age=86400",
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


async def _resolve_cover_art(
    request: Request,
    params: Dict[str, Any],
    respond: Callable[..., Response],
    identity: Optional[Dict[str, Any]] = None,
) -> Response:
    raw_id = _id_param(params, "id")
    if raw_id.startswith("pl-"):
        pl_id = raw_id[3:]
        if pl_id.startswith("smart-"):
            smart_user = (identity or {}).get("username") or "admin"
            pl = await MusicDB.get_smart_playlist(pl_id, username=smart_user)
            pl_tracks = (pl or {}).get("tracks") or []
            target_id = str(pl_tracks[0].get("id") or "") if pl_tracks else ""
        else:
            owner = _playlist_owner(identity) if identity else ""
            pl = await MusicDB.get_playlist(pl_id, owner=owner)
            pl_tracks = (pl or {}).get("tracks") or []
            target_id = str(pl_tracks[0] or "") if pl_tracks else ""
    else:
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
        return respond(default_svg, media_type="image/svg+xml")

    try:
        # 1. Check Track
        track = await MusicDB.get_track(target_id)
        if track:
            cache_k = f"tr_{track['id']}"
            if cache_k in _COVER_CACHE:
                return respond(_COVER_CACHE[cache_k])

            t_bytes = await _download_thumb_from_track(track)
            if t_bytes:
                return respond(t_bytes)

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
                    return respond(_COVER_CACHE[cover_url])
                try:
                    import httpx
                    async with httpx.AsyncClient(timeout=5.0) as client:
                        resp = await client.get(cover_url)
                        if resp.status_code == 200:
                            _COVER_CACHE[cover_url] = resp.content
                            _COVER_CACHE[cache_k] = resp.content
                            return respond(resp.content)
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
                            return respond(alb_tr_bytes)

                large_url = album.get("large_image_url")
                if not large_url and album.get("title") and album.get("artist_name"):
                    details = await MetadataEngine.get_album_details(album["title"], album["artist_name"])
                    large_url = details.get("largeImageUrl")

                if large_url:
                    if large_url in _COVER_CACHE:
                        return respond(_COVER_CACHE[large_url])
                    try:
                        import httpx
                        async with httpx.AsyncClient(timeout=5.0) as client:
                            resp = await client.get(large_url)
                            if resp.status_code == 200:
                                _COVER_CACHE[large_url] = resp.content
                                _COVER_CACHE[cache_k] = resp.content
                                return respond(resp.content)
                    except Exception as e:
                        LOGGER.debug(f"Error fetching remote album art for track: {e}")

            # Check artist for track fallback
            art_name = track.get("artist_name")
            if art_name:
                art_details = await MetadataEngine.get_artist_details(art_name)
                art_img = art_details.get("largeImageUrl")
                if art_img:
                    if art_img in _COVER_CACHE:
                        return respond(_COVER_CACHE[art_img])
                    try:
                        import httpx
                        async with httpx.AsyncClient(timeout=5.0) as client:
                            resp = await client.get(art_img)
                            if resp.status_code == 200:
                                _COVER_CACHE[art_img] = resp.content
                                _COVER_CACHE[cache_k] = resp.content
                                return respond(resp.content)
                    except Exception as e:
                        LOGGER.debug(f"Error fetching remote artist art for track: {e}")

        # 2. Check Album directly
        album = await MusicDB.get_album(target_id)
        if album:
            cache_k = f"al_{album['id']}"
            if cache_k in _COVER_CACHE:
                return respond(_COVER_CACHE[cache_k])

            # Check album tracks for fresh thumbnail
            for tr_id in (album.get("tracks") or [])[:5]:
                tr_doc = await MusicDB.get_track(tr_id)
                if tr_doc:
                    t_bytes = await _download_thumb_from_track(tr_doc)
                    if t_bytes:
                        _COVER_CACHE[cache_k] = t_bytes
                        return respond(t_bytes)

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
                    return respond(_COVER_CACHE[large_url])
                try:
                    import httpx
                    async with httpx.AsyncClient(timeout=5.0) as client:
                        resp = await client.get(large_url)
                        if resp.status_code == 200:
                            _COVER_CACHE[large_url] = resp.content
                            return respond(resp.content)
                except Exception as e:
                    LOGGER.debug(f"Error fetching remote album art: {e}")

        # 3. Check Artist directly
        artist = await MusicDB.get_artist(target_id)
        if artist:
            cache_k = f"art_{artist['id']}"
            if cache_k in _COVER_CACHE:
                return respond(_COVER_CACHE[cache_k])

            for alb_id in (artist.get("albums") or [])[:3]:
                alb_doc = await MusicDB.get_album(alb_id)
                if alb_doc:
                    for tr_id in (alb_doc.get("tracks") or [])[:3]:
                        tr_doc = await MusicDB.get_track(tr_id)
                        if tr_doc:
                            t_bytes = await _download_thumb_from_track(tr_doc)
                            if t_bytes:
                                _COVER_CACHE[cache_k] = t_bytes
                                return respond(t_bytes)

            large_url = artist.get("large_image_url")
            if not large_url and artist.get("name"):
                details = await MetadataEngine.get_artist_details(artist["name"])
                large_url = details.get("largeImageUrl")

            if large_url:
                if large_url in _COVER_CACHE:
                    return respond(_COVER_CACHE[large_url])
                try:
                    import httpx
                    async with httpx.AsyncClient(timeout=5.0) as client:
                        resp = await client.get(large_url)
                        if resp.status_code == 200:
                            _COVER_CACHE[large_url] = resp.content
                            return respond(resp.content)
                except Exception as e:
                    LOGGER.debug(f"Error fetching remote artist photo: {e}")
    except Exception as e:
        LOGGER.warning(f"Unhandled error in get_cover_art: {e}")

    # Fallback default artwork SVG (never return XML/JSON error on image route)
    return respond(default_svg, media_type="image/svg+xml")


async def _web_session_identity(request: Request) -> Optional[Dict[str, Any]]:
    """Authenticate a browser cover-art request using the Web Console session."""
    scope = getattr(request, "scope", None)
    if not isinstance(scope, dict) or "session" not in scope:
        return None
    from Backend.web.router import (
        _session_auth_token,
        is_admin,
        is_authenticated,
        session_is_valid,
        session_username,
    )

    if not (is_authenticated(request) and await session_is_valid(request)):
        return None
    token_value = await _session_auth_token(request)
    return {
        "username": session_username(request),
        "is_admin": is_admin(request),
        "auth_method": "session",
        "token": None,
        "token_value": token_value or None,
    }


@router.api_route("/rest/getCoverArt", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/getCoverArt.view", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getCoverArt", methods=["GET", "POST", "HEAD"])
@router.api_route("/rest/rest/getCoverArt.view", methods=["GET", "POST", "HEAD"])
async def get_cover_art(request: Request):
    params = await get_params(request)
    if isinstance(params, JSONResponse):
        return params
    has_subsonic_creds = any(
        _plain_string(params.get(k)) for k in ("apiKey", "u", "p", "t", "s")
    )
    identity: Optional[Dict[str, Any]] = None
    if not has_subsonic_creds:
        identity = await _web_session_identity(request)
    if identity is None:
        identity = await authenticate_subsonic(params)
    if not identity:
        return _auth_failure(params)

    # Token clients must pay for the image bytes they receive. Cover art has no
    # reliable size in the database, so reserve a bounded fallback up front and
    # settle the difference once the response body is known. Password clients
    # retain their existing unmetered behaviour.
    token_value = _plain_string(identity.get("token_value")) or None
    reserved_bytes = COVER_ART_RESERVE_BYTES if token_value and request.method != "HEAD" else 0
    reserved_at = 0.0
    settlement_id = ""
    if token_value and reserved_bytes:
        settlement_id = uuid.uuid4().hex
        reserved_at = await _reserve_token_quota(token_value, reserved_bytes)
    sent_bytes = 0

    def respond(content: bytes, media_type: str = "image/jpeg") -> Response:
        nonlocal sent_bytes
        response = cover_response(content, media_type)
        sent_bytes = len(response.body)
        return response

    try:
        return await _resolve_cover_art(request, params, respond, identity=identity)
    finally:
        if reserved_bytes and token_value:
            await _record_stream_usage(
                token_value,
                sent_bytes,
                reserved_bytes,
                reserved_at,
                identity["username"],
                settlement_id,
            )

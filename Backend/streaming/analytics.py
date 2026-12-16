import asyncio
import ipaddress
import os
import time
from collections import deque
from typing import Any, Deque, Dict, List, Optional, Set
import uuid

from Backend.config import Config
from Backend.logger import LOGGER

# Active streams mapped by unique stream_id
ACTIVE_STREAMS: Dict[str, Dict[str, Any]] = {}
# Hard bound: abandoned sessions must not grow this map without limit.
MAX_ACTIVE_STREAMS = 1000

# Recent completed or disconnected streams buffer
RECENT_STREAMS: Deque[Dict[str, Any]] = deque(maxlen=50)

# Large or slow streams can legitimately go several minutes without a chunk
# (e.g. a paused player or a slow DC), so 120s finalised healthy streams.
# MAX_ACTIVE_STREAMS bounds how long abandoned sessions can occupy memory.
STALE_THRESHOLD_SECONDS = 600

_CLEANER_TASK: Optional[asyncio.Task] = None
# Strong references to fire-and-forget history writes (the loop alone is not enough).
_HISTORY_TASKS: Set[asyncio.Task] = set()

# Known Subsonic & Music Player signatures
_APP_MAP = [
    ("symfonium", "Symfonium"),
    ("feishin", "Feishin"),
    ("amperfy", "Amperfy"),
    ("dsub", "DSub"),
    ("substreamer", "SubStreamer"),
    ("play:sub", "Play:Sub"),
    ("audinaut", "Audinaut"),
    ("ultrasonic", "Ultrasonic"),
    ("strawberry", "Strawberry"),
    ("clementine", "Clementine"),
    ("sonixd", "Sonixd"),
    ("supersonic", "Supersonic"),
    ("tempo", "Tempo"),
    ("musicbee", "MusicBee"),
    ("foobar", "foobar2000"),
    ("exoplayer", "ExoPlayer / Android"),
    ("media3", "Android Media3"),
    ("applecoremedia", "Apple AVPlayer"),
    ("vlc", "VLC Media Player"),
    ("mpv", "mpv"),
    ("ffmpeg", "FFmpeg"),
    ("lavf", "FFmpeg / Lavf"),
    ("okhttp", "Android Client"),
    ("cfnetwork", "iOS Client"),
    ("chrome", "Chrome Browser"),
    ("firefox", "Firefox Browser"),
    ("safari", "Safari Browser"),
    ("edge", "Edge Browser"),
    ("mozilla", "Web Player"),
]

_DEVICE_MAP = [
    ("android", "Android"),
    ("iphone", "iPhone"),
    ("ipad", "iPad"),
    ("macintosh", "macOS"),
    ("mac os x", "macOS"),
    ("windows nt", "Windows"),
    ("linux", "Linux"),
    ("cros", "ChromeOS"),
]


# Stable, non-exempt identity for requests whose real peer cannot be verified.
# With no TRUSTED_PROXY_IPS configured, every untrusted loopback peer shares
# this one bucket: forwarding headers are ignored, so rotating them cannot
# evade throttling or grow the failure-attempt map without bound. Operators
# must configure TRUSTED_PROXY_IPS to get per-client limiting behind a proxy.
_UNTRUSTED_PROXY_CLIENT = "untrusted-proxy-peer"
_TESTCLIENT_PEER = "testclient"

# Vendor headers such as CF-Connecting-IP / X-Real-IP are only used when an
# operator explicitly opts in via Config.TRUSTED_PROXY_HEADERS. X-Forwarded-For
# is the primary chain: its rightmost untrusted hop is the peer the trusted
# proxy actually saw.
def _trusted_forward_headers() -> Set[str]:
    """Normalize the operator's optional list of trustworthy forwarding headers."""
    configured: Any = getattr(Config, "TRUSTED_PROXY_HEADERS", None)
    if configured is None:
        # config.py is shared code; allow the env opt-in here as a fallback.
        configured = os.getenv("TRUSTED_PROXY_HEADERS", "")
    configured = configured or set()
    if isinstance(configured, str):
        configured = configured.split(",")
    return {str(header).strip().lower() for header in configured if str(header).strip()}


def _valid_client_ip(value: str) -> Optional[str]:
    try:
        return str(ipaddress.ip_address(value.strip()))
    except (ValueError, AttributeError):
        return None


def _is_loopback(value: str) -> bool:
    if not isinstance(value, str):
        return False
    cleaned = value.strip().lower()
    if cleaned in ("localhost", "testclient"):
        return True
    try:
        return ipaddress.ip_address(cleaned).is_loopback
    except ValueError:
        return False


def is_loopback_exempt_ip(ip: str) -> bool:
    """Whether an identity is a verified local caller exempt from throttling.

    A loopback address may be an untrusted local reverse proxy (no forwarding
    headers) or the proxy hop itself (TRUSTED_PROXY_IPS configured). Neither
    proves a local caller, so loopback always fails closed. The explicit
    ``testclient`` sentinel keeps in-process tests exempt.
    """
    return isinstance(ip, str) and ip.strip().lower() == _TESTCLIENT_PEER


def extract_client_ip(request) -> str:
    """Extract the client IP, trusting forwarding headers only from known proxies.

    Operators must configure TRUSTED_PROXY_IPS to get per-client limiting behind
    a proxy. Without it, untrusted loopback peers all use one stable bucket.
    """
    if request is None:
        # No peer to verify: never claim a local (and therefore exempt) address.
        return _UNTRUSTED_PROXY_CLIENT
    client = getattr(request, "client", None)
    peer = getattr(client, "host", "") or _UNTRUSTED_PROXY_CLIENT
    headers = getattr(request, "headers", {}) or {}
    trusted: Set[str] = getattr(Config, "TRUSTED_PROXY_IPS", set()) or set()
    if peer not in trusted:
        if isinstance(peer, str) and peer.strip().lower() == _TESTCLIENT_PEER:
            # In-process ASGI test client: keep its historical exemption.
            return peer
        if _is_loopback(peer):
            # An untrusted local proxy hides every client behind 127.0.0.1.
            # No configured proxy means no forwarding header can be verified,
            # so use one stable, non-exempt bucket and ignore all headers.
            return _UNTRUSTED_PROXY_CLIENT
        return peer

    trusted_headers = _trusted_forward_headers()
    # Vendor headers are attacker-controlled unless the operator explicitly
    # declared them trustworthy. Even then, take their rightmost valid address.
    for header in sorted(trusted_headers):
        if header == "x-forwarded-for":
            continue
        val = headers.get(header)
        if not val:
            continue
        for part in reversed(str(val).split(",")):
            candidate = _valid_client_ip(part)
            if candidate is not None:
                return candidate

    xff = headers.get("x-forwarded-for")
    if xff:
        # X-Forwarded-For is a chain appended right-to-left by successive
        # proxies. Everything left of the rightmost untrusted hop can be
        # forged by the client, so scan from the right and skip trusted
        # proxies in a chain. This also keeps the identity bucket bounded:
        # rotating left-hand entries cannot mint new rate-limit identities.
        for part in reversed(str(xff).split(",")):
            candidate = _valid_client_ip(part)
            if candidate is None:
                continue
            if part.strip() in trusted or candidate in trusted:
                continue
            return candidate
    return peer


def detect_client_app(user_agent: str = "", query_client: str = "") -> str:
    """Detect client application from Subsonic 'c' parameter or User-Agent header."""
    if query_client and query_client.strip():
        # Many Subsonic apps identify via query param `c` (e.g. `c=Symfonium` or `c=Feishin`)
        c_low = query_client.strip().lower()
        for needle, name in _APP_MAP:
            if needle in c_low:
                return name
        return query_client.strip()

    if not user_agent:
        return "Web Player"

    ua_low = user_agent.lower()
    for needle, name in _APP_MAP:
        if needle in ua_low:
            return name

    return "Web Player"


def detect_client_device(user_agent: str = "") -> str:
    """Detect client device OS from User-Agent."""
    if not user_agent:
        return "Unknown"
    ua_low = user_agent.lower()
    for needle, name in _DEVICE_MAP:
        if needle in ua_low:
            return name
    return "Desktop"


class StreamMonitor:
    @staticmethod
    def create_stream_session(
        track: Dict[str, Any],
        client_ip: str = "",
        client_name: str = "Web Player",
        client_device: str = "Desktop",
        range_start: int = 0,
        range_end: int = 0,
        total_size: int = 0,
        username: str = "anonymous",
    ) -> str:
        stream_id = str(uuid.uuid4())[:12]
        now = time.time()

        # Calculate bit-depth and format info
        suffix = (track.get("suffix") or "mp3").upper()
        bitrate = track.get("bitrate") or 320

        session = {
            "stream_id": stream_id,
            "track_id": track.get("id"),
            "username": (username or "anonymous").lower().strip(),
            "title": track.get("title") or "Unknown Title",
            "artist_name": track.get("artist_name") or "Unknown Artist",
            "album_name": track.get("album_name") or "Unknown Album",
            "suffix": suffix,
            "bitrate": bitrate,
            "duration": track.get("duration", 0),
            "client_ip": client_ip,
            "client_name": client_name,
            "client_device": client_device,
            "range_start": range_start,
            "range_end": range_end,
            "total_size": total_size or track.get("size", 0),
            "bytes_streamed": 0,
            "dc_id": None,
            "bot_index": 0,
            "start_time": now,
            "last_active": now,
            "speed_mbps": 0.0,
            "status": "active",
            "_recent_chunks": deque(maxlen=4),  # (bytes, timestamp)
        }

        while ACTIVE_STREAMS and len(ACTIVE_STREAMS) >= MAX_ACTIVE_STREAMS:
            # Finalise the oldest session (by start time) before inserting a
            # new one. It may still be active: finish_stream() is idempotent
            # and records it in history instead of silently losing its monitor.
            oldest_id = min(
                ACTIVE_STREAMS,
                key=lambda sid: ACTIVE_STREAMS[sid].get("start_time", 0),
            )
            StreamMonitor.finish_stream(oldest_id, reason="evicted")
            ACTIVE_STREAMS.pop(oldest_id, None)  # defensive: guarantees progress
        ACTIVE_STREAMS[stream_id] = session
        StreamMonitor.ensure_cleaner_started()
        LOGGER.info(
            f"[STREAM-START] {stream_id} | {session['client_name']} ({client_ip}) | "
            f"Playing '{session['title']}' by {session['artist_name']} [{suffix}]"
        )
        return stream_id

    @staticmethod
    def update_stream_progress(
        stream_id: str,
        chunk_len: int,
        dc_id: Optional[int] = None,
        bot_index: Optional[int] = None,
    ) -> None:
        session = ACTIVE_STREAMS.get(stream_id)
        if not session:
            return

        now = time.time()
        session["bytes_streamed"] += chunk_len
        session["last_active"] = now
        if dc_id is not None:
            session["dc_id"] = dc_id
        if bot_index is not None:
            session["bot_index"] = bot_index

        session["_recent_chunks"].append((chunk_len, now))

        # Calculate instantaneous speed over recent chunks
        chunks = session["_recent_chunks"]
        if len(chunks) >= 2:
            dt = chunks[-1][1] - chunks[0][1]
            if dt > 0.05:
                total_b = sum(c[0] for c in list(chunks)[1:])
                session["speed_mbps"] = round((total_b * 8) / (dt * 1024 * 1024), 2)

    @staticmethod
    def finish_stream(stream_id: str, reason: str = "completed") -> None:
        session = ACTIVE_STREAMS.pop(stream_id, None)
        if not session:
            return

        now = time.time()
        session["status"] = reason
        session["end_time"] = now
        duration_streamed = max(1.0, now - session["start_time"])
        total_mb = round(session["bytes_streamed"] / (1024 * 1024), 2)
        avg_mbps = round((session["bytes_streamed"] * 8) / (duration_streamed * 1024 * 1024), 2)
        session["avg_mbps"] = avg_mbps

        clean_entry = {k: v for k, v in session.items() if not k.startswith("_")}
        RECENT_STREAMS.appendleft(clean_entry)

        LOGGER.info(
            f"[STREAM-END] {stream_id} ({reason}) | {session['client_name']} | "
            f"Streamed {total_mb} MB in {round(duration_streamed, 1)}s (avg {avg_mbps} Mbps)"
        )

        # Only persist to playback history if significant audio was streamed (>256KB and >=5s, or >512KB)
        # to filter out browser metadata probes and aborted range requests
        has_listened = (session["bytes_streamed"] >= 256 * 1024 and duration_streamed >= 5) or (session["bytes_streamed"] >= 512 * 1024)
        if has_listened and session.get("track_id"):
            try:
                loop = asyncio.get_running_loop()
                task = loop.create_task(StreamMonitor._persist_history(clean_entry))
                _HISTORY_TASKS.add(task)
                task.add_done_callback(_HISTORY_TASKS.discard)
            except Exception as e:
                LOGGER.debug(f"Could not dispatch history persistence: {e}")

    @staticmethod
    async def _persist_history(entry: Dict[str, Any]) -> None:
        try:
            from Backend.database.db import MusicDB
            await MusicDB.record_playback(entry)
        except Exception as e:
            LOGGER.warning(f"Failed to record playback history: {e}")

    @staticmethod
    def get_active_streams() -> List[Dict[str, Any]]:
        now = time.time()
        results = []
        for s in list(ACTIVE_STREAMS.values()):
            total = s.get("total_size") or 1
            streamed = s.get("bytes_streamed", 0)
            pct = min(100.0, round((streamed / total) * 100, 1)) if total > 0 else 0
            idle_sec = round(now - s.get("last_active", now), 1)

            results.append({
                "stream_id": s["stream_id"],
                "track_id": s["track_id"],
                "title": s["title"],
                "artist_name": s["artist_name"],
                "album_name": s["album_name"],
                "suffix": s["suffix"],
                "bitrate": s["bitrate"],
                "duration": s["duration"],
                "client_ip": s["client_ip"],
                "client_name": s["client_name"],
                "client_device": s["client_device"],
                "dc_id": s.get("dc_id") or 2,
                "bot_index": s.get("bot_index", 0),
                "bytes_streamed": streamed,
                "total_size": total,
                "progress_pct": pct,
                "speed_mbps": s.get("speed_mbps", 0.0),
                "elapsed_seconds": round(now - s["start_time"], 1),
                "idle_seconds": idle_sec,
                "status": "active" if idle_sec < 15 else "buffering",
            })
        return results

    @staticmethod
    def get_recent_streams(limit: int = 15) -> List[Dict[str, Any]]:
        return list(RECENT_STREAMS)[:limit]

    @staticmethod
    def ensure_cleaner_started():
        global _CLEANER_TASK
        if _CLEANER_TASK is None or _CLEANER_TASK.done():
            try:
                loop = asyncio.get_running_loop()
                _CLEANER_TASK = loop.create_task(StreamMonitor._stale_cleaner_loop())
            except RuntimeError:
                pass

    @staticmethod
    async def _stale_cleaner_loop():
        while True:
            try:
                await asyncio.sleep(20)
                now = time.time()
                stale_ids = []
                for sid, s in list(ACTIVE_STREAMS.items()):
                    idle = now - s.get("last_active", now)
                    if idle > STALE_THRESHOLD_SECONDS:
                        stale_ids.append(sid)

                for sid in stale_ids:
                    StreamMonitor.finish_stream(sid, reason="stale_timeout")
            except asyncio.CancelledError:
                break
            except Exception as e:
                LOGGER.warning(f"Error in stream cleaner loop: {e}")

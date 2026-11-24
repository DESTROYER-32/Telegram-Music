import asyncio
import ipaddress
import time
from collections import deque
from typing import Any, Deque, Dict, List, Optional, Set
import uuid

from Backend.config import Config
from Backend.logger import LOGGER

# Active streams mapped by unique stream_id
ACTIVE_STREAMS: Dict[str, Dict[str, Any]] = {}

# Recent completed or disconnected streams buffer
RECENT_STREAMS: Deque[Dict[str, Any]] = deque(maxlen=50)

# Stale stream threshold in seconds. Large/slow streams can legitimately go
# without a chunk for several minutes; 90s used to finalise active streams.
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


def extract_client_ip(request) -> str:
    """Extract the client IP, trusting forwarding headers only from known proxies."""
    if request is None:
        return "127.0.0.1"
    peer = request.client.host if request.client else "127.0.0.1"
    headers = getattr(request, "headers", {}) or {}
    if peer not in Config.TRUSTED_PROXY_IPS:
        return peer

    candidates: List[str] = []
    for header in ("cf-connecting-ip", "x-real-ip"):
        val = headers.get(header)
        if val:
            candidates.extend(part.strip() for part in str(val).split(","))
    xff = headers.get("x-forwarded-for")
    if xff:
        candidates.extend(part.strip() for part in str(xff).split(","))
    for candidate in candidates:
        # X-Forwarded-For is a chain: the first valid address is the client.
        try:
            return str(ipaddress.ip_address(candidate))
        except ValueError:
            continue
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

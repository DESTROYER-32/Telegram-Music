from collections import OrderedDict, deque
import mimetypes
import re
import time
from typing import Any, Deque, Dict, Generic, List, Optional, Tuple, TypeVar
import urllib.parse
from fastapi import HTTPException

# Ensure common audio types are registered
mimetypes.add_type("audio/flac", ".flac")
mimetypes.add_type("audio/mpeg", ".mp3")
mimetypes.add_type("audio/mp4", ".m4a")
mimetypes.add_type("audio/ogg", ".ogg")
mimetypes.add_type("audio/ogg", ".opus")
mimetypes.add_type("audio/wav", ".wav")

K = TypeVar("K")
V = TypeVar("V")

_MISSING = object()


class LRUCache(Generic[K, V]):
    """Bounded in-memory LRU cache with optional TTL."""
    def __init__(self, maxsize: int = 1000, max_size: Optional[int] = None, ttl: Optional[float] = None):
        self.maxsize = max_size if max_size is not None else maxsize
        self.ttl = ttl
        self._data: OrderedDict = OrderedDict()
        self._timestamps: Dict[Any, float] = {}

    def _purge_expired(self, key: Any = _MISSING) -> None:
        """Drop expired entries (one key or all of them)."""
        if not self.ttl:
            return
        now = time.time()
        if key is _MISSING:
            expired = [k for k, ts in self._timestamps.items() if now - ts > self.ttl]
        else:
            ts = self._timestamps.get(key)
            expired = [key] if ts is not None and now - ts > self.ttl else []
        for k in expired:
            self._data.pop(k, None)
            self._timestamps.pop(k, None)

    def _lookup(self, key: Any, default: Any, touch: bool) -> Any:
        self._purge_expired(key)
        if key not in self._data:
            return default
        if touch:
            self._data.move_to_end(key)
        return self._data[key]

    def get(self, key: Any, default: Any = None) -> Any:
        val = self._lookup(key, _MISSING, touch=True)
        return default if val is _MISSING else val

    def __contains__(self, key: Any) -> bool:
        # Membership must be non-mutating: it only validates TTL, never recency.
        return self._lookup(key, _MISSING, touch=False) is not _MISSING

    def __getitem__(self, key: Any) -> Any:
        val = self._lookup(key, _MISSING, touch=True)
        if val is _MISSING:
            raise KeyError(key)
        return val

    def __setitem__(self, key: Any, value: Any):
        if key in self._data:
            self._data.move_to_end(key)
        self._data[key] = value
        self._timestamps[key] = time.time()
        while len(self._data) > self.maxsize:
            oldest_key, _ = self._data.popitem(last=False)
            self._timestamps.pop(oldest_key, None)

    def set(self, key: Any, value: Any):
        self[key] = value

    def pop(self, key: Any, default: Any = None) -> Any:
        self._timestamps.pop(key, None)
        return self._data.pop(key, default)

    def clear(self):
        self._data.clear()
        self._timestamps.clear()

    def keys(self) -> List[K]:
        """Return the live keys, dropping expired entries first."""
        self._purge_expired()
        return list(self._data.keys())

    def __len__(self) -> int:
        self._purge_expired()
        return len(self._data)


def parse_range_header(range_header: str, file_size: int) -> Tuple[int, int]:
    """Parse HTTP Range: bytes=start-end header into inclusive (start, end) offsets."""
    if file_size <= 0:
        return 0, 0
    if not range_header:
        return 0, max(0, file_size - 1)

    try:
        val = re.sub(r"^bytes\s*=\s*", "", range_header.strip(), flags=re.IGNORECASE).strip()
        # If multi-range, handle first range per RFC 7233
        if "," in val:
            val = val.split(",")[0].strip()
        # Exactly one hyphen is required: bytes=start-end, bytes=start- or bytes=-length.
        # "bytes=0-100-200" and similar malformed values must be rejected with 416.
        parts = val.split("-")
        if len(parts) != 2:
            raise ValueError("Malformed byte range")
        p0 = parts[0].strip()
        p1 = parts[1].strip()
        if p0 == "":
            # e.g. bytes=-500 (last 500 bytes)
            length = int(p1)
            start = max(0, file_size - length)
            end = file_size - 1
        elif p1 == "":
            # e.g. bytes=500- (from 500 to end)
            start = int(p0)
            end = file_size - 1
        else:
            start = int(p0)
            end = int(p1)
    except Exception:
        raise HTTPException(
            status_code=416,
            detail="Invalid Range header",
            headers={"Content-Range": f"bytes */{file_size}"},
        )

    if start < 0:
        start = 0
    if end >= file_size:
        end = file_size - 1
    if end < start or start >= file_size:
        raise HTTPException(
            status_code=416,
            detail="Requested Range Not Satisfiable",
            headers={"Content-Range": f"bytes */{file_size}"},
        )

    return start, end


def guess_audio_mime(filename: str) -> str:
    mime, _ = mimetypes.guess_type(filename)
    if mime and mime.startswith("audio/"):
        return mime
    fn = (filename or "").lower()
    if fn.endswith(".flac"):
        return "audio/flac"
    if fn.endswith(".mp3"):
        return "audio/mpeg"
    if fn.endswith(".m4a") or fn.endswith(".aac"):
        return "audio/mp4"
    if fn.endswith(".ogg") or fn.endswith(".opus"):
        return "audio/ogg"
    if fn.endswith(".wav"):
        return "audio/wav"
    if fn.endswith(".webm"):
        return "audio/webm"
    return "application/octet-stream"


def normalize_audio_mime(filename: str, raw_mime: Optional[str] = None) -> str:
    """
    Ensure browser HTML5 <audio> tag compatibility.
    Normalizes generic or vendor-specific Telegram MIME types (such as
    application/octet-stream, audio/x-flac, audio/x-m4a, audio/x-wav)
    into standard RFC-compliant audio MIME types that all web browsers can decode.
    """
    fn = (filename or "").lower()
    ext = fn.rsplit(".", 1)[-1] if "." in fn else ""

    # Known extension-first mapping for guaranteed browser decoding
    ext_map = {
        "flac": "audio/flac",
        "mp3": "audio/mpeg",
        "m4a": "audio/mp4",
        "aac": "audio/mp4",
        "ogg": "audio/ogg",
        "opus": "audio/ogg",
        "wav": "audio/wav",
        "webm": "audio/webm",
    }
    if ext in ext_map:
        return ext_map[ext]

    if raw_mime:
        rm = raw_mime.lower().strip()
        if rm in ("audio/flac", "audio/x-flac") or "flac" in rm:
            return "audio/flac"
        if rm in ("audio/mpeg", "audio/mp3") or "mpeg" in rm or "mp3" in rm:
            return "audio/mpeg"
        if rm in ("audio/mp4", "audio/m4a", "audio/x-m4a", "audio/aac") or "mp4" in rm or "m4a" in rm:
            return "audio/mp4"
        if rm in ("audio/ogg", "audio/opus") or "ogg" in rm or "opus" in rm:
            return "audio/ogg"
        if rm in ("audio/wav", "audio/x-wav") or "wav" in rm:
            return "audio/wav"
        if rm.startswith("audio/"):
            return rm

    return guess_audio_mime(filename)


# A PICTURE header needs 12 + mime_len + desc_len + 20 bytes before its data.
# 1 KB covers typical real-world MIME types and descriptions while keeping the
# streaming buffer bounded; longer headers cannot be validated and are left
# untouched rather than guessing on a valid file.
_PICTURE_PREFIX_BYTES = 1024


def _picture_block_invalid(body: bytes, declared_length: Optional[int] = None) -> bool:
    # PICTURE layout: type(4) mime_len(4) mime desc_len(4) desc width(4)
    # height(4) depth(4) colors(4) data_len(4) data
    total = len(body) if declared_length is None else declared_length
    if total < 8:
        return True
    if len(body) < 8:
        return False  # prefix too short to decide; never guess on valid files
    mime_len = int.from_bytes(body[4:8], "big")
    if mime_len == 0 or 8 + mime_len + 4 > total:
        return True
    if len(body) < 8 + mime_len + 4:
        return False
    p = 8 + mime_len
    desc_len = int.from_bytes(body[p:p + 4], "big")
    p += 4 + desc_len
    if p + 20 > total:
        return True
    if len(body) < p + 20:
        return False
    data_len = int.from_bytes(body[p + 16:p + 20], "big")
    return p + 20 + data_len != total


def _flac_marker_offset(chunk: bytes) -> Optional[int]:
    """Return the offset of 'fLaC', allowing one valid leading ID3v2 tag."""
    if chunk.startswith(b"fLaC"):
        return 0
    if len(chunk) < 10 or chunk[:3] != b"ID3" or chunk[3] not in (2, 3, 4):
        return None
    # ID3v2 sizes are synchsafe: the high bit of each byte must be clear.
    size_bytes = chunk[6:10]
    if any(b & 0x80 for b in size_bytes):
        return None
    tag_size = (
        (size_bytes[0] << 21)
        | (size_bytes[1] << 14)
        | (size_bytes[2] << 7)
        | size_bytes[3]
    )
    # ID3v2.4 may append a 10-byte footer (flag 0x10).
    start = 10 + tag_size + (10 if chunk[5] & 0x10 else 0)
    return start if chunk[start:start + 4] == b"fLaC" else None


def _flac_marker_decision(buffer: bytes, max_offset: int) -> Tuple[bool, Optional[int]]:
    """Return (decided, marker offset) for a file prefix still being streamed."""
    if len(buffer) < 4:
        return False, None
    if buffer.startswith(b"fLaC"):
        return True, 0
    if buffer[:3] != b"ID3":
        return True, None
    if len(buffer) < 10:
        return False, None
    if buffer[3] not in (2, 3, 4):
        return True, None
    size_bytes = buffer[6:10]
    if any(b & 0x80 for b in size_bytes):
        return True, None
    tag_size = (
        (size_bytes[0] << 21) | (size_bytes[1] << 14) | (size_bytes[2] << 7) | size_bytes[3]
    )
    start = 10 + tag_size + (10 if buffer[5] & 0x10 else 0)
    if start > max_offset:
        # Absurd or very large ID3 tag: do not buffer unbounded data for it.
        return True, None
    if start + 4 > len(buffer):
        return False, None
    return (True, start) if buffer[start:start + 4] == b"fLaC" else (True, None)


class FlacMetadataRepairer:
    """Repair malformed FLAC PICTURE blocks in a stream starting at offset 0.

    ``feed()`` accepts consecutive chunks and returns at most one same-length
    chunk per call (``b""`` while it needs lookahead); ``flush()`` drains the
    tail when the producer finishes. Only metadata block *type* bytes change,
    so byte counts, HTTP ranges and quota accounting stay exact. A PICTURE
    block larger than one chunk is validated from its declared length and a
    small prefix, then patched in whichever chunk holds its header.
    """

    LOOKAHEAD_BYTES = 4 + _PICTURE_PREFIX_BYTES
    # 24-bit block length plus header and prefix: covers any single block.
    MAX_SCAN_BYTES = 16 * 1024 * 1024 + 4 + _PICTURE_PREFIX_BYTES

    def __init__(self) -> None:
        self._buf = bytearray()
        self._base = 0  # absolute file offset of _buf[0]
        self._marker: Optional[int] = None  # absolute offset of 'fLaC'
        self._next_block = 0  # absolute offset of the next metadata header
        self._scan_pos = 0
        self._finished = False
        self._chunk_sizes: Deque[int] = deque()

    def feed(self, chunk: bytes) -> bytes:
        if not chunk:
            return b""
        self._buf.extend(chunk)
        self._chunk_sizes.append(len(chunk))
        emit_at = self._base + self._chunk_sizes[0] + self.LOOKAHEAD_BYTES
        if not self._finished:
            self._scan(emit_at)
        if self._finished or self._scan_pos >= emit_at:
            return self._emit()
        return b""

    def flush(self) -> List[bytes]:
        if not self._finished:
            self._scan(self._base + len(self._buf))
        drained = [self._emit() for _ in range(len(self._chunk_sizes))]
        self._finished = True
        return drained

    def _emit(self) -> bytes:
        size = self._chunk_sizes.popleft()
        out = bytes(self._buf[:size])
        del self._buf[:size]
        self._base += size
        return out

    def _scan(self, limit: int) -> None:
        while not self._finished and self._scan_pos < limit:
            if self._marker is None:
                decided, marker = _flac_marker_decision(bytes(self._buf), self.MAX_SCAN_BYTES)
                if not decided:
                    return
                if marker is None or self._base + marker > self.MAX_SCAN_BYTES:
                    self._finished = True
                    return
                self._marker = self._base + marker
                self._next_block = self._marker + 4
                self._scan_pos = self._next_block
                continue

            pos = self._next_block - self._base
            if pos < 0 or pos + 4 > len(self._buf):
                return
            hdr = self._buf[pos]
            btype = hdr & 0x7F
            length = int.from_bytes(self._buf[pos + 1:pos + 4], "big")
            if btype == 6:
                prefix_len = min(length, _PICTURE_PREFIX_BYTES)
                body_pos = pos + 4
                if body_pos + prefix_len > len(self._buf):
                    return  # need more bytes before deciding; keep the chunk held
                if _picture_block_invalid(
                    bytes(self._buf[body_pos:body_pos + prefix_len]), declared_length=length
                ):
                    self._buf[pos] = (hdr & 0x80) | 1  # PADDING, same length
            self._next_block += 4 + length
            self._scan_pos = self._next_block
            if (hdr & 0x80) or self._next_block - self._base > self.MAX_SCAN_BYTES:
                self._finished = True


def repair_flac_metadata(chunk: bytes) -> bytes:
    """
    Convert malformed FLAC PICTURE blocks (e.g. zero-length MIME, as written
    by some taggers) into PADDING in-place. Chromium rejects the whole file
    on an invalid PICTURE block while ffmpeg/GStreamer tolerate it. Block
    lengths are preserved so file size and HTTP range offsets stay valid.
    Must be called on a chunk starting at file offset 0 (ID3v2-prefixed FLAC
    is supported); blocks extending past the chunk are left untouched.
    """
    marker = _flac_marker_offset(chunk)
    if marker is None:
        return chunk
    buf = bytearray(chunk)
    pos = marker + 4
    n = len(buf)
    changed = False
    while pos + 4 <= n:
        hdr = buf[pos]
        btype = hdr & 0x7F
        length = int.from_bytes(buf[pos + 1:pos + 4], "big")
        body_end = pos + 4 + length
        if body_end > n:
            break
        if btype == 6 and _picture_block_invalid(bytes(buf[pos + 4:body_end])):
            buf[pos] = (hdr & 0x80) | 1
            changed = True
        pos = body_end
        if hdr & 0x80:
            break
    return bytes(buf) if changed else chunk


def safe_content_disposition(filename: str, disposition_type: str = "inline") -> str:
    """
    Format a safe Content-Disposition header conforming to RFC 6266 and RFC 5987.
    Ensures the ascii fallback contains only latin-1 printable characters without quotes,
    and provides a UTF-8 percent-encoded filename* for non-ASCII Unicode characters.
    """
    # Strip quotes, backslashes and every C0/DEL control character (including NUL).
    clean_name = re.sub(r'[\x00-\x1f\x7f"\\]', "", filename or "audio.mp3")
    # Strip any non-ASCII characters for the legacy filename parameter
    ascii_fallback = clean_name.encode("ascii", "ignore").decode("ascii").strip()
    if not ascii_fallback:
        ascii_fallback = "audio.mp3"

    quoted_utf8 = urllib.parse.quote(clean_name, safe=".-_")
    return f"{disposition_type}; filename=\"{ascii_fallback}\"; filename*=UTF-8''{quoted_utf8}"

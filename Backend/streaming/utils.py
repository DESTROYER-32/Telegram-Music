import mimetypes
import re
from typing import Tuple
import urllib.parse
from fastapi import HTTPException

# Ensure common audio types are registered
mimetypes.add_type("audio/flac", ".flac")
mimetypes.add_type("audio/mpeg", ".mp3")
mimetypes.add_type("audio/mp4", ".m4a")
mimetypes.add_type("audio/ogg", ".ogg")
mimetypes.add_type("audio/ogg", ".opus")
mimetypes.add_type("audio/wav", ".wav")


def parse_range_header(range_header: str, file_size: int) -> Tuple[int, int]:
    """Parse HTTP Range: bytes=start-end header into inclusive (start, end) offsets."""
    if not range_header:
        return 0, file_size - 1

    try:
        val = range_header.replace("bytes=", "").strip()
        parts = val.split("-")
        if parts[0] == "":
            # e.g. bytes=-500 (last 500 bytes)
            length = int(parts[1])
            start = file_size - length
            end = file_size - 1
        elif parts[1] == "":
            # e.g. bytes=500- (from 500 to end)
            start = int(parts[0])
            end = file_size - 1
        else:
            start = int(parts[0])
            end = int(parts[1])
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
    if end < start:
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
    fn = filename.lower()
    if fn.endswith(".flac"):
        return "audio/flac"
    if fn.endswith(".mp3"):
        return "audio/mpeg"
    if fn.endswith(".m4a"):
        return "audio/mp4"
    if fn.endswith(".ogg") or fn.endswith(".opus"):
        return "audio/ogg"
    if fn.endswith(".wav"):
        return "audio/wav"
    return "application/octet-stream"


def safe_content_disposition(filename: str, disposition_type: str = "inline") -> str:
    """
    Format a safe Content-Disposition header conforming to RFC 6266 and RFC 5987.
    Ensures the ascii fallback contains only latin-1 printable characters without quotes,
    and provides a UTF-8 percent-encoded filename* for non-ASCII Unicode characters.
    """
    clean_name = filename or "audio.mp3"
    # Remove problematic characters like quotes, backslashes, control characters
    ascii_clean = re.sub(r'[\r\n"\\]', '', clean_name)
    # Strip any non-ASCII characters for the legacy filename parameter
    ascii_fallback = ascii_clean.encode("ascii", "ignore").decode("ascii").strip()
    if not ascii_fallback:
        ascii_fallback = "audio.mp3"

    quoted_utf8 = urllib.parse.quote(clean_name, safe=".-_")
    return f"{disposition_type}; filename=\"{ascii_fallback}\"; filename*=UTF-8''{quoted_utf8}"

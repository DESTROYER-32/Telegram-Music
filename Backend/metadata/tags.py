import os
import re
from typing import Any, Dict, Optional
from pyrogram.types import Message


def clean_str(s: Optional[str]) -> str:
    if not s:
        return ""
    # Strip typical promo tags, channel usernames (@channel), brackets
    s = re.sub(r"@[a-zA-Z0-9_]+", "", s)
    s = re.sub(r"\[(?:FLAC|MP3|320kbps|24bit|Hi-Res|Lossless)\]", "", s, flags=re.I)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def parse_filename_fallback(filename: str) -> Dict[str, Any]:
    base, ext = os.path.splitext(filename)
    clean_base = clean_str(base)

    track_number = 1
    # Check for leading track number (e.g. "01 - Song" or "1. Song")
    m_num = re.match(r"^(\d{1,3})[\.\s\-_]+(.*)$", clean_base)
    if m_num:
        try:
            track_number = int(m_num.group(1))
            clean_base = m_num.group(2).strip()
        except ValueError:
            pass

    # Split by common separators: "Artist - Title"
    if " - " in clean_base:
        parts = clean_base.split(" - ", 1)
        artist = clean_str(parts[0])
        title = clean_str(parts[1])
    else:
        artist = "Unknown Artist"
        title = clean_base

    return {
        "title": title or "Unknown Title",
        "artist_name": artist or "Unknown Artist",
        "album_name": "Singles",
        "track_number": track_number,
    }


def extract_metadata_from_message(message: Message) -> Optional[Dict[str, Any]]:
    media = getattr(message, "audio", None) or getattr(message, "document", None)
    if not media:
        return None

    filename = getattr(media, "file_name", "audio.mp3")
    ext = os.path.splitext(filename)[1].lstrip(".").lower()
    if ext not in ["flac", "mp3", "m4a", "ogg", "opus", "wav", "alac"]:
        # Check mime_type if available
        mime = getattr(media, "mime_type", "")
        if not (mime and mime.startswith("audio/")):
            return None

    file_size = getattr(media, "file_size", 0)
    duration = getattr(media, "duration", 0)

    # Check for audio attributes
    title = clean_str(getattr(media, "title", None))
    performer = clean_str(getattr(media, "performer", None))
    album_name = "Singles"

    if not title or not performer:
        inferred = parse_filename_fallback(filename)
        title = title or inferred["title"]
        performer = performer or inferred["artist_name"]
        track_number = inferred["track_number"]
    else:
        track_number = 1

    # Thumbnail file id if present
    thumb_id = None
    thumbs = getattr(media, "thumbs", None)
    if thumbs and len(thumbs) > 0:
        thumb_id = thumbs[0].file_id

    return {
        "channel_id": message.chat.id,
        "message_id": message.id,
        "title": title,
        "artist_name": performer,
        "album_name": album_name,
        "track_number": track_number,
        "disc_number": 1,
        "duration": duration,
        "size": file_size,
        "file_name": filename,
        "suffix": ext,
        "mime_type": getattr(media, "mime_type", f"audio/{ext}"),
        "cover_file_id": thumb_id,
    }

import io
import logging
import os
import re
from typing import Any, Dict, Optional
import mutagen
from mutagen.flac import FLAC
from mutagen.id3 import ID3
from mutagen.mp4 import MP4
from mutagen.oggopus import OggOpus
from mutagen.oggvorbis import OggVorbis
from pyrogram.types import Message

LOGGER = logging.getLogger("Telegram-Music.Tags")


def clean_str(s: Optional[str]) -> str:
    if not s:
        return ""
    # Strip typical promo tags, channel usernames (@channel), brackets
    s = re.sub(r"@[a-zA-Z0-9_]+", "", str(s))
    s = re.sub(r"\[(?:FLAC|MP3|320kbps|24bit|Hi-Res|Lossless)\]", "", s, flags=re.I)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _looks_like_track_number(value: str) -> bool:
    return bool(re.fullmatch(r"\d{1,3}(?:\s*/\s*\d{1,3})?", (value or "").strip()))


def parse_filename_fallback(filename: str) -> Dict[str, Any]:
    """Best-effort parse from common music filename patterns."""
    base, _ = os.path.splitext(filename)
    clean_base = clean_str(base)

    track_number = 1
    m_num = re.match(r"^(\d{1,3})[\.\s\-_]+(.*)$", clean_base)
    if m_num:
        try:
            track_number = int(m_num.group(1))
            clean_base = m_num.group(2).strip()
        except ValueError:
            pass

    artist = "Unknown Artist"
    title = clean_base or "Unknown Title"
    album_name = "Singles"

    if " - " in clean_base:
        parts = [clean_str(p) for p in clean_base.split(" - ")]
        parts = [p for p in parts if p]
        if len(parts) == 2:
            artist, title = parts[0], parts[1]
        elif len(parts) == 3:
            p1, p2, p3 = parts
            if _looks_like_track_number(p2):
                artist, title = p1, p3
                m2 = re.match(r"^(\d{1,3})", p2)
                if m2:
                    track_number = int(m2.group(1))
            elif _looks_like_track_number(p3) or re.match(r"^(\d{1,3})(?:\s*/\s*\d{1,3})?[\.\s\-_]+", p3):
                artist, album_name = p1, p2
                m3 = re.match(r"^(\d{1,3})(?:\s*/\s*\d{1,3})?(?:[\.\s\-_]+(.*))?$", p3.strip())
                if m3:
                    track_number = int(m3.group(1))
                    rest = (m3.group(2) or "").strip()
                    title = rest or p2
                else:
                    title = p3
            else:
                artist, album_name, title = p1, p2, p3
        elif len(parts) >= 4:
            p1, p2 = parts[0], parts[1]
            rest = parts[2:]
            if _looks_like_track_number(rest[0]) or re.match(r"^(\d{1,3})(?:\s*/\s*\d{1,3})?[\.\s\-_]+", rest[0]):
                m2 = re.match(r"^(\d{1,3})(?:\s*/\s*\d{1,3})?(?:[\.\s\-_]+(.*))?$", rest[0].strip())
                if m2:
                    track_number = int(m2.group(1))
                    inline = (m2.group(2) or "").strip()
                    rest = ([inline] if inline else []) + rest[1:]
                else:
                    rest = rest[1:]
            artist = p1
            album_name = p2
            title = " - ".join([r for r in rest if r]).strip() or title
    else:
        title = clean_base or "Unknown Title"

    m_title_num = re.match(r"^(\d{1,3})[\.\s\-_]+(.*)$", title)
    if m_title_num:
        try:
            if track_number == 1:
                track_number = int(m_title_num.group(1))
            title = m_title_num.group(2).strip() or title
        except ValueError:
            pass

    return {
        "title": title or "Unknown Title",
        "artist_name": artist or "Unknown Artist",
        "album_name": album_name or "Singles",
        "track_number": track_number,
    }


def _tag_as_text(val: Any) -> str:
    """Normalise mutagen values (including MP4Freeform/NUL-terminated bytes) to text."""
    if isinstance(val, (list, tuple)):
        val = val[0] if val else None
    if val is None:
        return ""
    raw = getattr(val, "data", val)  # mutagen.mp4.MP4Freeform
    if isinstance(raw, (bytes, bytearray, memoryview)):
        return bytes(raw).decode("utf-8", "replace").strip("\x00 ").strip()
    return str(raw).strip()


def parse_gain_db(val: Any) -> Optional[float]:
    s = _tag_as_text(val)
    if not s:
        return None
    m = re.search(r"([+-]?\d+(?:\.\d+)?)", s)
    if m:
        try:
            return float(m.group(1))
        except ValueError:
            pass
    return None


def parse_peak(val: Any) -> Optional[float]:
    s = _tag_as_text(val)
    if not s:
        return None
    # Accept plain floats and the optional " dB" suffix used by some taggers.
    m = re.search(r"([+-]?\d+(?:\.\d+)?)\s*(?:dB)?", s, re.IGNORECASE)
    if m:
        try:
            return float(m.group(1))
        except ValueError:
            pass
    return None


def parse_tags_from_buffer(data: bytes, filename: str = "") -> Dict[str, Any]:
    """
    Parse audio metadata (ID3, Vorbis, FLAC, MP4) from an initial raw byte chunk.
    """
    if not data or len(data) < 32:
        return {}

    bio = io.BytesIO(data)
    # Mutagen returns several incompatible tag types (ID3/FLAC/Ogg*/MP4/FileType).
    audio: Any = None
    flac_after_id3 = None

    try:
        if data.startswith(b"ID3"):
            try:
                audio = ID3(bio)
            except Exception:
                pass
            # Some taggers prepend ID3v2 to a FLAC file. Parse both tag sets:
            # ID3 wins on conflicts, FLAC Vorbis comments fill the gaps.
            if len(data) >= 10:
                tag_size = ((data[6] & 0x7F) << 21) | ((data[7] & 0x7F) << 14) | ((data[8] & 0x7F) << 7) | (data[9] & 0x7F)
                flac_start = 10 + tag_size + (10 if data[5] & 0x10 else 0)
                if data[flac_start:flac_start + 4] == b"fLaC":
                    try:
                        flac_after_id3 = FLAC(io.BytesIO(data[flac_start:]))
                    except Exception:
                        pass
        elif data.startswith(b"fLaC"):
            try:
                audio = FLAC(bio)
            except Exception:
                pass
        elif data.startswith(b"OggS"):
            for cls in (OggVorbis, OggOpus):
                try:
                    bio.seek(0)
                    audio = cls(bio)
                    if audio:
                        break
                except Exception:
                    pass
        elif b"ftyp" in data[:32] or filename.lower().endswith((".m4a", ".mp4", ".alac")):
            try:
                audio = MP4(bio)
            except Exception:
                pass

        if audio is None:
            if flac_after_id3 is not None:
                # ID3 header was malformed but the FLAC payload is still usable.
                audio, flac_after_id3 = flac_after_id3, None
            else:
                try:
                    bio.seek(0)
                    audio = mutagen.File(bio, filename=filename)
                except Exception:
                    pass
    except Exception as e:
        LOGGER.debug(f"Mutagen failed to parse buffer for {filename}: {e}")
        return {}

    if audio is None:
        return {}

    title = None
    artist = None
    album = None
    year = None
    genre = None
    track_number = None
    disc_number = None
    rg_gain = None
    rg_peak = None

    def _apply_vorbis(source: Any) -> None:
        """Fill missing fields from Vorbis comments (FLAC/Ogg/generic)."""
        nonlocal title, artist, album, year, genre, track_number, disc_number, rg_gain, rg_peak
        tags = getattr(source, "tags", source)
        if not hasattr(tags, "get"):
            return

        def _first(key: str) -> Optional[str]:
            val = tags.get(key)
            if val:
                return str(val[0] if isinstance(val, (list, tuple)) else val)
            return None

        title = title or _first("title")
        artist = artist or _first("artist") or _first("albumartist") or _first("performer")
        album = album or _first("album")
        date_str = _first("date") or _first("year")
        if date_str and year is None:
            m = re.search(r"\b(19\d{2}|20\d{2})\b", date_str)
            if m:
                year = int(m.group(1))
        genre = genre or _first("genre")
        trck_str = _first("tracknumber")
        if trck_str and track_number is None:
            m_t = re.match(r"^(\d+)(?:/\d+)?$", trck_str)
            if m_t:
                try:
                    track_number = int(m_t.group(1))
                except ValueError:
                    pass
        disc_str = _first("discnumber")
        if disc_str and disc_number is None:
            m_d = re.match(r"^(\d+)(?:/\d+)?$", disc_str)
            if m_d:
                try:
                    disc_number = int(m_d.group(1))
                except ValueError:
                    pass
        vorbis_gain = _first("replaygain_track_gain") or _first("REPLAYGAIN_TRACK_GAIN")
        if vorbis_gain and rg_gain is None:
            rg_gain = parse_gain_db(vorbis_gain)
        vorbis_peak = _first("replaygain_track_peak") or _first("REPLAYGAIN_TRACK_PEAK")
        if vorbis_peak and rg_peak is None:
            rg_peak = parse_peak(vorbis_peak)

    try:
        # 1. ID3 Tags
        if isinstance(audio, ID3) or (hasattr(audio, "tags") and isinstance(audio.tags, ID3)):
            id3 = audio if isinstance(audio, ID3) else audio.tags
            if "TIT2" in id3:
                title = str(id3["TIT2"])
            if "TPE1" in id3:
                artist = str(id3["TPE1"])
            elif "TPE2" in id3:
                artist = str(id3["TPE2"])
            if "TALB" in id3:
                album = str(id3["TALB"])
            for ykey in ("TDRC", "TYER", "TDRL", "TDAT"):
                if ykey in id3:
                    m = re.search(r"\b(19\d{2}|20\d{2})\b", str(id3[ykey]))
                    if m:
                        year = int(m.group(1))
                        break
            if "TCON" in id3:
                genre = str(id3["TCON"])
            if "TRCK" in id3:
                m_t = re.match(r"^(\d+)(?:/\d+)?$", str(id3["TRCK"]))
                if m_t:
                    try:
                        track_number = int(m_t.group(1))
                    except ValueError:
                        pass
            if "TPOS" in id3:
                m_d = re.match(r"^(\d+)(?:/\d+)?$", str(id3["TPOS"]))
                if m_d:
                    try:
                        disc_number = int(m_d.group(1))
                    except ValueError:
                        pass
            txxx_gain = id3.get("TXXX:replaygain_track_gain") or id3.get("TXXX:REPLAYGAIN_TRACK_GAIN")
            if txxx_gain:
                rg_gain = parse_gain_db(txxx_gain)
            txxx_peak = id3.get("TXXX:replaygain_track_peak") or id3.get("TXXX:REPLAYGAIN_TRACK_PEAK")
            if txxx_peak:
                rg_peak = parse_peak(txxx_peak)

        # 2. MP4 Tags
        elif isinstance(audio, MP4) or (hasattr(audio, "tags") and isinstance(audio.tags, MP4)):
            tags = getattr(audio, "tags", None)
            if tags is None:
                tags = audio
            if "\xa9nam" in tags:
                v = tags["\xa9nam"]
                title = _tag_as_text(v) or None
            if "\xa9ART" in tags:
                v = tags["\xa9ART"]
                artist = _tag_as_text(v) or None
            elif "aART" in tags:
                v = tags["aART"]
                artist = _tag_as_text(v) or None
            if "\xa9alb" in tags:
                v = tags["\xa9alb"]
                album = _tag_as_text(v) or None
            if "\xa9day" in tags:
                v = tags["\xa9day"]
                m = re.search(r"\b(19\d{2}|20\d{2})\b", _tag_as_text(v))
                if m:
                    year = int(m.group(1))
            if "\xa9gen" in tags:
                v = tags["\xa9gen"]
                genre = _tag_as_text(v) or None
            if "trkn" in tags:
                trkn = tags["trkn"]
                if isinstance(trkn, list) and trkn and isinstance(trkn[0], tuple) and len(trkn[0]) > 0:
                    track_number = trkn[0][0]
            if "disk" in tags:
                disk = tags["disk"]
                if isinstance(disk, list) and disk and isinstance(disk[0], tuple) and len(disk[0]) > 0:
                    disc_number = disk[0][0]
            mp4_gain = tags.get("----:com.apple.iTunes:replaygain_track_gain")
            if mp4_gain:
                rg_gain = parse_gain_db(mp4_gain)
            mp4_peak = tags.get("----:com.apple.iTunes:replaygain_track_peak")
            if mp4_peak:
                rg_peak = parse_peak(mp4_peak)

        # 3. Vorbis / FLAC / generic mapping
        else:
            _apply_vorbis(audio)

        # FLAC streams with a leading ID3v2 tag: fill only fields ID3 did not set.
        if flac_after_id3 is not None:
            _apply_vorbis(flac_after_id3)
    except Exception as e:
        LOGGER.debug(f"Error parsing mutagen tags: {e}")

    out: Dict[str, Any] = {}
    if title:
        out["title"] = clean_str(str(title))
    if artist:
        out["artist_name"] = clean_str(str(artist))
    if album:
        out["album_name"] = clean_str(str(album))
    if year:
        out["year"] = int(year)
    if genre:
        out["genre"] = clean_str(str(genre))
    if track_number is not None:
        out["track_number"] = int(track_number)
    if disc_number is not None:
        out["disc_number"] = int(disc_number)
    if rg_gain is not None:
        out["replaygain_track_gain"] = rg_gain
    if rg_peak is not None:
        out["replaygain_track_peak"] = rg_peak
    return out


def extract_metadata_from_message(
    message: Message,
    raw_chunk: Optional[bytes] = None,
) -> Optional[Dict[str, Any]]:
    media = getattr(message, "audio", None) or getattr(message, "document", None)
    if not media:
        return None
    chat = message.chat
    if chat is None:
        return None

    filename = getattr(media, "file_name", None) or "audio.mp3"
    ext = os.path.splitext(filename)[1].lstrip(".").lower()
    if ext not in ["flac", "mp3", "m4a", "ogg", "opus", "wav", "alac"]:
        # Check mime_type if available
        mime = getattr(media, "mime_type", None) or ""
        if not (mime and mime.startswith("audio/")):
            return None

    file_size = getattr(media, "file_size", None) or 0
    duration = getattr(media, "duration", None) or 0

    # Base attributes from Telegram message
    title = clean_str(getattr(media, "title", None))
    performer = clean_str(getattr(media, "performer", None))
    album_name = "Singles"
    track_number = 1
    disc_number = 1
    year = 0
    genre = ""
    rg_gain = None
    rg_peak = None

    # Parse raw bytes via Mutagen if initial chunk provided
    if raw_chunk:
        tag_data = parse_tags_from_buffer(raw_chunk, filename=filename)
        if tag_data.get("title"):
            title = tag_data["title"]
        if tag_data.get("artist_name"):
            performer = tag_data["artist_name"]
        if tag_data.get("album_name"):
            album_name = tag_data["album_name"]
        if tag_data.get("year"):
            year = tag_data["year"]
        if tag_data.get("genre"):
            genre = tag_data["genre"]
        if tag_data.get("track_number"):
            track_number = tag_data["track_number"]
        if tag_data.get("disc_number"):
            disc_number = tag_data["disc_number"]
        if "replaygain_track_gain" in tag_data:
            rg_gain = tag_data["replaygain_track_gain"]
        if "replaygain_track_peak" in tag_data:
            rg_peak = tag_data["replaygain_track_peak"]

    # Fallback to filename parser if still missing title or performer/album
    inferred = None
    needs_infer = (not title) or (not performer) or (not album_name) or (str(album_name).strip().lower() in {"singles", "unknown album", "unknown"})
    if needs_infer:
        inferred = parse_filename_fallback(filename)
        title = title or inferred["title"]
        performer = performer or inferred["artist_name"]
        if (not album_name) or (str(album_name).strip().lower() in {"singles", "unknown album", "unknown"}):
            album_name = inferred.get("album_name") or album_name
        if track_number == 1 and inferred.get("track_number"):
            track_number = inferred["track_number"]

    # Thumbnail file id if present
    thumb_id = None
    thumbs = getattr(media, "thumbs", None)
    if thumbs and len(thumbs) > 0:
        thumb_id = thumbs[0].file_id

    out_meta = {
        "channel_id": chat.id,
        "message_id": message.id,
        "title": title,
        "artist_name": performer,
        "album_name": album_name,
        "year": year,
        "genre": genre,
        "track_number": track_number,
        "disc_number": disc_number,
        "duration": duration,
        "size": file_size,
        "file_name": filename,
        "suffix": ext,
        "mime_type": getattr(media, "mime_type", None) or f"audio/{ext}",
        "cover_file_id": thumb_id,
    }
    if rg_gain is not None:
        out_meta["replaygain_track_gain"] = rg_gain
    if rg_peak is not None:
        out_meta["replaygain_track_peak"] = rg_peak
    return out_meta

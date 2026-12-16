"""Canonical song identity and quality ranking helpers.

The library keeps every Telegram source document because stream IDs, playlists,
history and stars reference those IDs.  These helpers let the API expose one
canonical entry per song while transparently choosing the best uploaded
quality.
"""

from __future__ import annotations

import hashlib
import math
import re
import unicodedata
from typing import Any, Dict, Optional

_LOSSLESS = {"flac", "wav", "alac", "ape", "aiff", "aif"}
_SUFFIX_RANK = {
    "flac": 10000,
    "wav": 9800,
    "alac": 9700,
    "ape": 9600,
    "aiff": 9500,
    "aif": 9500,
    "ogg": 7000,
    "opus": 6900,
    "m4a": 6000,
    "aac": 5900,
    "mp3": 5000,
}

_QUALITY_WORDS = (
    r"flac|mp3|m4a|aac|ogg|opus|wav|alac|ape|aiff|"
    r"\d{2,4}\s*kbps|\d+\s*kb|24\s*bit|16\s*bit|"
    r"hi[\s-]?res|lossless|remaster(?:ed)?|320kbps|topic"
)

_BRACKET_QUALITY_RE = re.compile(
    r"[\[\(（][^\]\)）]*(?:" + _QUALITY_WORDS + r")[^\]\)）]*[\]\)）]",
    re.IGNORECASE,
)
# Bare quality words are only safe at the very end of a name, after a separator.
# Stripping them anywhere would merge distinct songs (e.g. the artist "Topic").
_TRAILING_QUALITY_RE = re.compile(r"[\s._-]+(?:" + _QUALITY_WORDS + r")\s*$", re.IGNORECASE)
_FEATURE_RE = re.compile(r"\s+(?:feat\.?|ft\.?|featuring)\s+.*$", re.IGNORECASE)
_LEADING_NUMBER_RE = re.compile(r"^\d{1,3}[\s.\-_]+")


def _short_hash(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()[:16]


def normalize_song_text(value: Any) -> str:
    """Normalize title/artist text for stable cross-quality matching."""
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.replace("&", " and ")
    text = re.sub(r"@[a-zA-Z0-9_]+", " ", text)
    text = _BRACKET_QUALITY_RE.sub(" ", text)
    text = _TRAILING_QUALITY_RE.sub(" ", text)
    text = _FEATURE_RE.sub(" ", text)
    text = _LEADING_NUMBER_RE.sub(" ", text)
    text = re.sub(r"[^\w\s]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip().lower()
    return text


def duration_bucket(duration: Any) -> int:
    """Group encodings whose durations differ by a second or two."""
    try:
        seconds = float(duration or 0)
    except (TypeError, ValueError, OverflowError):
        return 0
    if not math.isfinite(seconds) or seconds <= 0:
        return 0
    return int(round(seconds / 10.0))


def canonical_song_id(
    title: Any,
    artist: Any,
    duration: Any,
    file_name: Any = None,
) -> str:
    """Stable identity for the same recording uploaded in multiple qualities."""
    norm_title = normalize_song_text(title)
    norm_artist = normalize_song_text(artist)
    if not norm_title and file_name:
        norm_title = normalize_song_text(file_name)
    if not norm_title:
        norm_title = "unknown title"
    if not norm_artist:
        norm_artist = "unknown artist"
    return _short_hash(f"{norm_artist}|{norm_title}|{duration_bucket(duration)}")


def estimated_bitrate_kbps(doc: Dict[str, Any]) -> int:
    """Estimate bitrate from Telegram's stored size/duration fields."""
    try:
        size = float(doc.get("size") or 0)
        duration = float(doc.get("duration") or 0)
    except (TypeError, ValueError, OverflowError):
        return 0
    if not math.isfinite(size) or not math.isfinite(duration):
        return 0
    if size <= 0 or duration <= 0:
        return 0
    return int(round((size * 8) / duration / 1000))


def quality_score(doc: Dict[str, Any]) -> int:
    """Lossless formats always outrank lossy ones; bitrate breaks ties.

    Tier bases dominate the bitrate bonus (max 50,000) so a high-bitrate lossy
    or unknown file can never outrank a lossless source.
    """
    suffix = str(doc.get("suffix") or "").strip().lower().lstrip(".")
    tier_base = 1_000_000 if suffix in _LOSSLESS else (500_000 if suffix in _SUFFIX_RANK else 0)
    return tier_base + int(_SUFFIX_RANK.get(suffix, 1000)) + min(estimated_bitrate_kbps(doc), 5000) * 10


def quality_tier(doc: Dict[str, Any]) -> str:
    suffix = str(doc.get("suffix") or "").strip().lower().lstrip(".")
    return "lossless" if suffix in _LOSSLESS else "lossy"


def quality_label(doc: Dict[str, Any]) -> str:
    suffix = str(doc.get("suffix") or "").strip().lower().lstrip(".") or "audio"
    kbps = estimated_bitrate_kbps(doc)
    if kbps >= 1000:
        return f"{suffix.upper()} · {kbps / 1000:.1f} Mbps"
    if kbps > 0:
        return f"{suffix.upper()} · {kbps} kbps"
    return suffix.upper()


def quality_info(doc: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "canonical_id": str(doc.get("canonical_id") or canonical_song_id(
            doc.get("title"),
            doc.get("artist_name"),
            doc.get("duration"),
            doc.get("file_name"),
        )),
        "quality_score": quality_score(doc),
        "quality_tier": quality_tier(doc),
        "quality_label": quality_label(doc),
        "estimated_bitrate": estimated_bitrate_kbps(doc),
    }


_VARIANT_FIELDS = (
    "id",
    "suffix",
    "size",
    "duration",
    "estimated_bitrate",
    "quality_score",
    "quality_tier",
    "quality_label",
)


def variant_summary(doc: Dict[str, Any]) -> Dict[str, Any]:
    """Compact stream-switching metadata for one source variant."""
    summary = {field: doc.get(field) for field in _VARIANT_FIELDS}
    if summary.get("estimated_bitrate") is None:
        summary["estimated_bitrate"] = estimated_bitrate_kbps(doc)
    if summary.get("quality_score") is None:
        summary["quality_score"] = quality_score(doc)
    if summary.get("quality_tier") is None:
        summary["quality_tier"] = quality_tier(doc)
    if summary.get("quality_label") is None:
        summary["quality_label"] = quality_label(doc)
    return summary


def _safe_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def _safe_float(value: Any) -> float:
    try:
        num = float(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return num if math.isfinite(num) else 0.0


def is_better_candidate(candidate: Dict[str, Any], current: Optional[Dict[str, Any]]) -> bool:
    """Prefer higher quality, then newer source when qualities are equal."""
    if not current:
        return True

    def rank(doc: Dict[str, Any]):
        timestamp = doc.get("updated_at") or doc.get("created_at") or 0
        return (
            _safe_int(doc.get("quality_score")),
            _safe_float(timestamp),
            str(doc.get("id") or ""),
        )

    return rank(candidate) > rank(current)


def dedupe_key(doc: Dict[str, Any]) -> str:
    return str(doc.get("canonical_id") or doc.get("id") or "")

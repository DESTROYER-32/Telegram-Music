import asyncio
import functools
import hashlib
import re
import time
from typing import Any, Callable, Dict, List, Optional
import urllib.parse
import httpx
from Backend.logger import LOGGER
from Backend.streaming.utils import LRUCache

USER_AGENT = "TelegramMusicServer/1.0 (+https://github.com/Telegram-Music)"
# Bounds the number of concurrent upstream HTTP requests (not whole fan-outs).
_API_SEMAPHORE = asyncio.Semaphore(3)
# Hard bound for all flights (idle and in-flight). A burst of unique slow
# lookups cannot grow this map past the cap; excess keys run uncoalesced.
_MAX_SINGLE_FLIGHT_KEYS = 1000


class _Flight:
    """One shared lock plus the number of callers still waiting on it."""
    __slots__ = ("lock", "users")

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.users = 0


# Per-key single-flight: identical in-flight lookups share one upstream request.
# User-controlled keys cannot grow this map without bound.
_API_LOCKS: LRUCache[str, _Flight] = LRUCache(maxsize=_MAX_SINGLE_FLIGHT_KEYS)


def _flight_limit() -> int:
    """Current idle-entry bound; tests can replace the cache with a smaller one."""
    try:
        return int(getattr(_API_LOCKS, "maxsize", _MAX_SINGLE_FLIGHT_KEYS))
    except (TypeError, ValueError):
        return _MAX_SINGLE_FLIGHT_KEYS


def _prune_idle_flights(limit: Optional[int] = None) -> None:
    """Evict the oldest flights with no callers until at most ``limit`` remain."""
    if limit is None:
        limit = _flight_limit()
    for key in list(_API_LOCKS.keys()):
        if len(_API_LOCKS) <= limit:
            break
        flight = _API_LOCKS.get(key)
        if flight is not None and flight.users == 0:
            _API_LOCKS.pop(key)


def _insert_flight(key: str, flight: _Flight) -> bool:
    """Register a flight under a hard cap, never evicting one with callers.

    Returns False when every slot is busy; the caller then degrades to an
    uncoalesced lookup instead of growing the map past its bound.
    """
    limit = _flight_limit()
    if limit <= 0:
        return False
    cache = _API_LOCKS
    _prune_idle_flights(limit)
    if key in cache:
        cache[key] = flight
        return True
    while len(cache) >= limit:
        victim = None
        for candidate in cache.keys():
            existing = cache.get(candidate)
            if existing is not None and existing.users == 0:
                victim = candidate
                break
        if victim is None:
            return False
        cache.pop(victim)
    cache[key] = flight
    return True


def _arg(args: tuple, kwargs: dict, name: str, index: int) -> Any:
    return kwargs.get(name, args[index] if len(args) > index else "")


def _single_flight(key_func: Callable[..., str]):
    """Coalesce concurrent calls with the same key, cleaning up idle locks."""
    def decorator(func):
        @functools.wraps(func)
        async def wrapper(*args, **kwargs):
            key = key_func(*args, **kwargs)
            flight = _API_LOCKS.get(key)
            if flight is None:
                new_flight = _Flight()
                if not _insert_flight(key, new_flight):
                    # Hard cap reached with every slot busy: serve this caller
                    # directly rather than exceeding the bound or evicting a
                    # flight that other callers still hold.
                    return await func(*args, **kwargs)
                flight = new_flight
            flight.users += 1
            try:
                async with flight.lock:
                    return await func(*args, **kwargs)
            finally:
                flight.users -= 1
                # An older caller may have been evicted while a new flight for
                # the same key exists: only remove the entry we still own.
                if flight.users <= 0 and _API_LOCKS.get(key) is flight:
                    _API_LOCKS.pop(key)
                # A flight may have overflowed while every slot was busy.
                _prune_idle_flights()
        return wrapper
    return decorator


async def _limited_get(client: Any, url: str, **kwargs: Any) -> Any:
    """Acquire the shared permit for one HTTP request, then release it."""
    async with _API_SEMAPHORE:
        response = await client.get(url, **kwargs)
    # Let queued callers use the permit before this fan-out asks for another.
    await asyncio.sleep(0)
    return response


def _json_object(response: Any) -> Dict[str, Any]:
    try:
        data = response.json()
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _json_list(response: Any) -> List[Any]:
    try:
        data = response.json()
    except Exception:
        return []
    return data if isinstance(data, list) else []


def _hashed_key(prefix: str, *parts: Any) -> str:
    """Length-prefix every component before hashing so user text cannot forge delimiters."""
    digest = hashlib.sha256()
    for part in parts:
        encoded = str(part or "").strip().lower().encode("utf-8")
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
    return prefix + digest.hexdigest()[:24]


def _lyrics_cache_key(artist: str, title: str) -> str:
    return _hashed_key("lrclib:", artist, title)


def _head_era_lyrics_key(artist: str, title: str) -> str:
    """Key written before length-prefixed hashing: sha256 of artist \\x1f title."""
    payload = f"{(artist or '').strip().lower()}\x1f{(title or '').strip().lower()}"
    return "lrclib:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def _legacy_lyrics_key(artist: str, title: str) -> str:
    return f"{(artist or '').strip().lower()}_{(title or '').strip().lower()}"


def _lyrics_key(*args, **kwargs) -> str:
    return "lyrics:" + _lyrics_cache_key(_arg(args, kwargs, "artist", 0), _arg(args, kwargs, "title", 1))


def _artist_key(*args, **kwargs) -> str:
    return _hashed_key("artist:", _arg(args, kwargs, "artist_name", 0))


def _album_key(*args, **kwargs) -> str:
    return _hashed_key(
        "album:",
        _arg(args, kwargs, "album_title", 0),
        _arg(args, kwargs, "artist_name", 1),
    )


def _artwork_key(*args, **kwargs) -> str:
    return _hashed_key(
        "artwork:",
        _arg(args, kwargs, "title", 0),
        _arg(args, kwargs, "artist", 1),
        _arg(args, kwargs, "album", 2),
    )


def parse_lrc_to_structured(synced_lrc: str) -> List[Dict[str, Any]]:
    """
    Parses raw LRC format lines into OpenSubsonic structured lyrics:
    [{"start": milliseconds, "value": "Lyric text"}]
    """
    if not synced_lrc:
        return []

    lines: List[Dict[str, Any]] = []
    # Match [mm:ss.xx] or [mm:ss.xxx]
    tag_regex = re.compile(r"\[(\d{1,2}):(\d{1,2}(?:\.\d{1,3})?)\]")

    for raw_line in synced_lrc.splitlines():
        raw_line = raw_line.strip()
        if not raw_line:
            continue

        tags = tag_regex.findall(raw_line)
        if not tags:
            continue

        text = tag_regex.sub("", raw_line).strip()
        for m_str, s_str in tags:
            try:
                minutes = int(m_str)
                seconds = float(s_str)
                total_ms = int((minutes * 60 + seconds) * 1000)
                lines.append({"start": total_ms, "value": text})
            except (ValueError, TypeError):
                continue

    # Sort lines by ascending start time
    lines.sort(key=lambda x: x["start"])
    return lines


class LyricsEngine:
    @staticmethod
    @_single_flight(_lyrics_key)
    async def get_lyrics(
        artist: str,
        title: str,
        album: Optional[str] = None,
        duration: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Fetch synchronized or plain lyrics from local cache or LRCLIB.
        """
        from Backend.database.db import _db

        artist_clean = (artist or "").strip()
        title_clean = (title or "").strip()
        if not artist_clean or not title_clean or artist_clean.lower() == "unknown artist":
            return {"synced": False, "plain_lyrics": "", "synced_lyrics": "", "structured": []}

        cache_key = _lyrics_cache_key(artist_clean, title_clean)
        cached = None
        if _db is not None:
            cached = await _db.lyrics.find_one({"_id": cache_key})
            if not cached:
                # Old cache documents still live under both earlier key shapes.
                # Read and migrate them so an existing entry stays reachable.
                for legacy_key in (
                    _head_era_lyrics_key(artist_clean, title_clean),
                    _legacy_lyrics_key(artist_clean, title_clean),
                ):
                    if legacy_key == cache_key:
                        continue
                    legacy = await _db.lyrics.find_one({"_id": legacy_key})
                    if legacy:
                        migrated = {k: v for k, v in legacy.items() if k != "_id"}
                        await _db.lyrics.update_one({"_id": cache_key}, {"$set": migrated}, upsert=True)
                        cached = migrated
                        break
        if cached:
            has_lyrics = bool(cached.get("plain_lyrics") or cached.get("synced_lyrics"))
            if has_lyrics or (time.time() - cached.get("created_at", 0) < 86400):
                return {
                    "synced": cached.get("is_synced", False),
                    "plain_lyrics": cached.get("plain_lyrics", ""),
                    "synced_lyrics": cached.get("synced_lyrics", ""),
                    "structured": cached.get("structured_lines", []),
                }

        # Only a definitive "not found" answer from the provider is cached as
        # empty. Timeouts, transport errors and malformed payloads stay retryable.
        data: Optional[Dict[str, Any]] = None
        definitive_miss = False
        try:
            async with httpx.AsyncClient(timeout=6.0, headers={"User-Agent": USER_AGENT}) as client:
                params = {"artist_name": artist_clean, "track_name": title_clean}
                if album:
                    params["album_name"] = album
                if duration and duration > 0:
                    params["duration"] = str(duration)

                resp: Any = None
                try:
                    resp = await _limited_get(client, "https://lrclib.net/api/get", params=params)
                except Exception as e:
                    LOGGER.debug(f"Lyrics lookup error for '{title_clean} - {artist_clean}': {e}")

                if resp is not None and resp.status_code == 200:
                    payload: Any = None
                    try:
                        payload = resp.json()
                    except Exception as e:
                        LOGGER.debug(f"Malformed lyrics response for '{title_clean}': {e}")
                    if isinstance(payload, dict) and payload:
                        data = payload
                elif resp is not None and resp.status_code == 404:
                    # Fallback to search endpoint with proximity check.
                    try:
                        search_resp = await _limited_get(
                            client,
                            "https://lrclib.net/api/search",
                            params={"q": f"{title_clean} {artist_clean}"},
                        )
                        if search_resp.status_code == 200:
                            candidates: Any = None
                            try:
                                candidates = search_resp.json()
                            except Exception as e:
                                LOGGER.debug(f"Malformed lyrics search for '{title_clean}': {e}")
                            if isinstance(candidates, list):
                                for candidate in candidates[:5]:
                                    if not isinstance(candidate, dict):
                                        continue
                                    cand_title = str(
                                        candidate.get("trackName") or candidate.get("name") or ""
                                    ).lower()
                                    if title_clean.lower() in cand_title or cand_title in title_clean.lower():
                                        data = candidate
                                        break
                                if data is None:
                                    definitive_miss = True
                        else:
                            LOGGER.debug(f"Lyrics search returned {search_resp.status_code} for '{title_clean}'")
                    except Exception as e:
                        LOGGER.debug(f"Lyrics search error for '{title_clean} - {artist_clean}': {e}")
                elif resp is not None:
                    LOGGER.debug(f"Lyrics lookup returned {resp.status_code} for '{title_clean}'")
        except Exception as e:
            LOGGER.debug(f"Lyrics lookup error for '{title_clean} - {artist_clean}': {e}")

        plain_text = ""
        synced_lrc = ""
        structured: List[Dict[str, Any]] = []
        is_synced = False

        if data:
            synced_lrc = str(data.get("syncedLyrics") or "")
            plain_text = str(data.get("plainLyrics") or "")

            if synced_lrc:
                structured = parse_lrc_to_structured(synced_lrc)
                is_synced = len(structured) > 0
            if not plain_text and synced_lrc:
                plain_text = re.sub(r"\[\d{1,2}:\d{1,2}(?:\.\d{1,3})?\]", "", synced_lrc).strip()

        # A confirmed miss is cached so it is not retried for 24h; transient
        # failures are returned empty without poisoning the cache.
        if (data is not None or definitive_miss) and _db is not None:
            doc = {
                "_id": cache_key,
                "artist": artist_clean,
                "title": title_clean,
                "is_synced": is_synced,
                "plain_lyrics": plain_text,
                "synced_lyrics": synced_lrc,
                "structured_lines": structured,
                "created_at": time.time(),
            }
            await _db.lyrics.update_one({"_id": cache_key}, {"$set": doc}, upsert=True)

        return {
            "synced": is_synced,
            "plain_lyrics": plain_text,
            "synced_lyrics": synced_lrc,
            "structured": structured,
        }


class MetadataEngine:
    @staticmethod
    @_single_flight(_artist_key)
    async def get_artist_details(artist_name: str) -> Dict[str, Any]:
        """
        Enrich artist with biography, MusicBrainz ID, and high-res imagery.
        """
        from Backend.database.db import _db

        name = (artist_name or "").strip()
        if not name or name.lower() in ("unknown artist", "unknown"):
            return {
                "biography": "",
                "musicBrainzId": "",
                "lastFmUrl": "",
                "smallImageUrl": "",
                "mediumImageUrl": "",
                "largeImageUrl": "",
                "similarArtist": [],
            }

        artist_doc = None
        if _db is not None:
            artist_doc = await _db.artists.find_one({"name": name})
            if artist_doc is None:
                artist_doc = await _db.artists.find_one(
                    {"name": {"$regex": f"^{re.escape(name)}$", "$options": "i"}}
                )
        now = time.time()
        if artist_doc:
            if artist_doc.get("enriched"):
                return {
                    "biography": artist_doc.get("biography", ""),
                    "musicBrainzId": artist_doc.get("musicbrainz_id", ""),
                    "lastFmUrl": artist_doc.get("lastfm_url", ""),
                    "smallImageUrl": artist_doc.get("small_image_url", ""),
                    "mediumImageUrl": artist_doc.get("medium_image_url", ""),
                    "largeImageUrl": artist_doc.get("large_image_url", ""),
                    "similarArtist": artist_doc.get("similar_artists", []),
                }
            if now - artist_doc.get("enriched_failed_at", 0) < 86400:
                return {
                    "biography": artist_doc.get("biography", ""),
                    "musicBrainzId": artist_doc.get("musicbrainz_id", ""),
                    "lastFmUrl": artist_doc.get("lastfm_url", ""),
                    "smallImageUrl": artist_doc.get("small_image_url", ""),
                    "mediumImageUrl": artist_doc.get("medium_image_url", ""),
                    "largeImageUrl": artist_doc.get("large_image_url", ""),
                    "similarArtist": artist_doc.get("similar_artists", []),
                }

        bio = ""
        image_small = ""
        image_med = ""
        image_large = ""
        mbid = ""
        lastfm_url = f"https://www.last.fm/music/{urllib.parse.quote_plus(name)}"

        try:
            async with httpx.AsyncClient(timeout=6.0, headers={"User-Agent": USER_AGENT}) as client:
                # 1. Deezer for high-res imagery
                try:
                    dz_res = await _limited_get(
                        client,
                        "https://api.deezer.com/search/artist",
                        params={"q": name, "limit": 1},
                    )
                    if dz_res.status_code == 200:
                        dz_data = _json_object(dz_res).get("data", [])
                        if isinstance(dz_data, list) and dz_data and isinstance(dz_data[0], dict):
                            first_art = dz_data[0]
                            image_small = first_art.get("picture_small") or ""
                            image_med = first_art.get("picture_medium") or ""
                            image_large = first_art.get("picture_xl") or first_art.get("picture_big") or ""
                except Exception as e:
                    LOGGER.debug(f"Deezer artist lookup failed for {name}: {e}")

                # 1b. iTunes Podcast / Artist fallback if Deezer had no picture
                if not image_large:
                    try:
                        it_res = await _limited_get(
                            client,
                            "https://itunes.apple.com/search",
                            params={"term": name, "limit": 1},
                        )
                        if it_res.status_code == 200:
                            it_results = _json_object(it_res).get("results", [])
                            if isinstance(it_results, list) and it_results and isinstance(it_results[0], dict):
                                first_res = it_results[0]
                                art100 = first_res.get("artworkUrl100") or ""
                                pic = first_res.get("artworkUrl600") or (
                                    art100.replace("100x100bb.jpg", "600x600bb.jpg") if art100 else ""
                                )
                                if pic:
                                    image_large = pic
                                    image_med = pic
                                    image_small = pic
                    except Exception as e:
                        LOGGER.debug(f"iTunes fallback failed for {name}: {e}")

                # 2. Wikipedia for biography
                try:
                    wiki_title = urllib.parse.quote(name.replace(" ", "_"), safe="")
                    wiki_res = await _limited_get(client, f"https://en.wikipedia.org/api/rest_v1/page/summary/{wiki_title}")
                    if wiki_res.status_code == 200:
                        bio = _json_object(wiki_res).get("extract") or ""
                    elif wiki_res.status_code == 404:
                        # Try with (band) or (musician)
                        for suffix in ["_(band)", "_(musician)", "_(singer)"]:
                            alt_title = urllib.parse.quote(f"{name.replace(' ', '_')}{suffix}", safe="")
                            alt_res = await _limited_get(client, f"https://en.wikipedia.org/api/rest_v1/page/summary/{alt_title}")
                            if alt_res.status_code == 200:
                                bio = _json_object(alt_res).get("extract") or ""
                                break
                except Exception as e:
                    LOGGER.debug(f"Wikipedia summary lookup failed for {name}: {e}")

                # 3. MusicBrainz for MBID
                try:
                    mb_res = await _limited_get(
                        client,
                        "https://musicbrainz.org/ws/2/artist/",
                        params={"query": f'artist:"{name}"', "fmt": "json", "limit": 1},
                    )
                    if mb_res.status_code == 200:
                        mb_artists = _json_object(mb_res).get("artists", [])
                        if isinstance(mb_artists, list) and mb_artists and isinstance(mb_artists[0], dict):
                            mbid = mb_artists[0].get("id") or ""
                except Exception as e:
                    LOGGER.debug(f"MusicBrainz lookup failed for {name}: {e}")
        except Exception as e:
            LOGGER.warning(f"Error enriching artist {name}: {e}")

        # Only mark fully enriched when biography, identity and artwork arrived;
        # partial results are cached but remain eligible for a later retry.
        is_complete = bool(bio and mbid and (image_large or image_med or image_small))
        update_data = {
            "biography": bio,
            "musicbrainz_id": mbid,
            "lastfm_url": lastfm_url,
            "small_image_url": image_small,
            "medium_image_url": image_med,
            "large_image_url": image_large,
            "similar_artists": [],
            "enriched": is_complete,
            "enriched_at": now if is_complete else 0,
            "enriched_failed_at": 0 if is_complete else now,
        }
        if _db is not None:
            target_name = artist_doc["name"] if isinstance(artist_doc, dict) and artist_doc.get("name") else name
            await _db.artists.update_one({"name": target_name}, {"$set": update_data})

        return {
            "biography": bio,
            "musicBrainzId": mbid,
            "lastFmUrl": lastfm_url,
            "smallImageUrl": image_small,
            "mediumImageUrl": image_med,
            "largeImageUrl": image_large,
            "similarArtist": [],
        }

    @staticmethod
    @_single_flight(_album_key)
    async def get_album_details(album_title: str, artist_name: str) -> Dict[str, Any]:
        """
        Enrich album with notes, release year, genre, and high-res cover art.
        """
        from Backend.database.db import _db

        title = (album_title or "").strip()
        artist = (artist_name or "").strip()
        if not title:
            return {
                "notes": "",
                "musicBrainzId": "",
                "lastFmUrl": "",
                "smallImageUrl": "",
                "mediumImageUrl": "",
                "largeImageUrl": "",
            }

        # If generic Singles or compilation, inherit high-res artwork from artist directly
        if title.lower() in ("singles", "unknown album", "single") and artist:
            art_info = await MetadataEngine.get_artist_details(artist)
            if art_info.get("largeImageUrl"):
                return {
                    "notes": f"Singles collection by {artist}",
                    "musicBrainzId": art_info.get("musicBrainzId", ""),
                    "lastFmUrl": art_info.get("lastFmUrl", ""),
                    "smallImageUrl": art_info.get("smallImageUrl", ""),
                    "mediumImageUrl": art_info.get("mediumImageUrl", ""),
                    "largeImageUrl": art_info.get("largeImageUrl", ""),
                }

        album_doc = None
        if _db is not None:
            album_doc = await _db.albums.find_one({"title": title, "artist_name": artist})
            if album_doc is None:
                album_doc = await _db.albums.find_one({
                    "title": {"$regex": f"^{re.escape(title)}$", "$options": "i"},
                    "artist_name": {"$regex": f"^{re.escape(artist)}$", "$options": "i"},
                })
        now = time.time()
        if album_doc:
            if album_doc.get("enriched") and (album_doc.get("large_image_url") or album_doc.get("notes")):
                return {
                    "notes": album_doc.get("notes", ""),
                    "musicBrainzId": album_doc.get("musicbrainz_id", ""),
                    "lastFmUrl": album_doc.get("lastfm_url", ""),
                    "smallImageUrl": album_doc.get("small_image_url", ""),
                    "mediumImageUrl": album_doc.get("medium_image_url", ""),
                    "largeImageUrl": album_doc.get("large_image_url", ""),
                }
            if now - album_doc.get("enriched_failed_at", 0) < 3600:
                return {
                    "notes": album_doc.get("notes", ""),
                    "musicBrainzId": album_doc.get("musicbrainz_id", ""),
                    "lastFmUrl": album_doc.get("lastfm_url", ""),
                    "smallImageUrl": album_doc.get("small_image_url", ""),
                    "mediumImageUrl": album_doc.get("medium_image_url", ""),
                    "largeImageUrl": album_doc.get("large_image_url", ""),
                }

        notes = ""
        mbid = ""
        image_small = ""
        image_med = ""
        image_large = ""
        lastfm_url = f"https://www.last.fm/music/{urllib.parse.quote_plus(artist)}/{urllib.parse.quote_plus(title)}"

        try:
            async with httpx.AsyncClient(timeout=6.0, headers={"User-Agent": USER_AGENT}) as client:
                # 1. Deezer album search for cover art & release info
                try:
                    dz_query = f'artist:"{artist}" album:"{title}"' if title.lower() not in ("singles", "unknown album") else artist
                    dz_res = await _limited_get(
                        client,
                        "https://api.deezer.com/search/album" if title.lower() not in ("singles", "unknown album") else "https://api.deezer.com/search",
                        params={"q": dz_query, "limit": 1},
                    )
                    if dz_res.status_code == 200:
                        dz_data = _json_object(dz_res).get("data", [])
                        if isinstance(dz_data, list) and dz_data and isinstance(dz_data[0], dict):
                            first_alb = dz_data[0].get("album", dz_data[0]) if isinstance(dz_data[0].get("album"), dict) else dz_data[0]
                            image_small = first_alb.get("cover_small") or ""
                            image_med = first_alb.get("cover_medium") or ""
                            image_large = first_alb.get("cover_xl") or first_alb.get("cover_big") or ""
                            notes = f"Release by {artist}."
                except Exception as e:
                    LOGGER.debug(f"Deezer album lookup failed for {title}: {e}")

                # 2. iTunes Search API fallback if Deezer didn't find artwork
                if not image_large:
                    try:
                        it_term = f"{artist} {title}".strip()
                        it_res = await _limited_get(
                            client,
                            "https://itunes.apple.com/search",
                            params={"term": it_term, "entity": "album", "limit": 1},
                        )
                        if it_res.status_code == 200:
                            results = _json_object(it_res).get("results", [])
                            if isinstance(results, list) and results and isinstance(results[0], dict):
                                art100 = results[0].get("artworkUrl100", "")
                                if art100:
                                    image_large = art100.replace("100x100bb.jpg", "600x600bb.jpg")
                                    image_med = art100
                    except Exception as e:
                        LOGGER.debug(f"iTunes album lookup failed for {title}: {e}")

                # 3. MusicBrainz for album MBID
                try:
                    mb_res = await _limited_get(
                        client,
                        "https://musicbrainz.org/ws/2/release/",
                        params={"query": f'release:"{title}" AND artist:"{artist}"', "fmt": "json", "limit": 1},
                    )
                    if mb_res.status_code == 200:
                        releases = _json_object(mb_res).get("releases", [])
                        if isinstance(releases, list) and releases and isinstance(releases[0], dict):
                            mbid = releases[0].get("id") or ""
                except Exception as e:
                    LOGGER.debug(f"MusicBrainz release lookup failed for {title}: {e}")
        except Exception as e:
            LOGGER.warning(f"Error enriching album {title}: {e}")

        # Partial results stay cacheable but are not marked permanently complete.
        is_complete = bool(notes and mbid and (image_large or image_med or image_small))
        update_data = {
            "notes": notes,
            "musicbrainz_id": mbid,
            "lastfm_url": lastfm_url,
            "small_image_url": image_small,
            "medium_image_url": image_med,
            "large_image_url": image_large,
            "enriched": is_complete,
            "enriched_at": now if is_complete else 0,
            "enriched_failed_at": 0 if is_complete else now,
        }
        if _db is not None:
            target_title = album_doc["title"] if isinstance(album_doc, dict) and album_doc.get("title") else title
            target_artist = album_doc["artist_name"] if isinstance(album_doc, dict) and album_doc.get("artist_name") else artist
            await _db.albums.update_one(
                {"title": target_title, "artist_name": target_artist},
                {"$set": update_data},
            )

        return {
            "notes": notes,
            "musicBrainzId": mbid,
            "lastFmUrl": lastfm_url,
            "smallImageUrl": image_small,
            "mediumImageUrl": image_med,
            "largeImageUrl": image_large,
        }

    @staticmethod
    @_single_flight(_artwork_key)
    async def get_track_artwork(title: str, artist: str, album: str = "") -> Optional[str]:
        """
        Search high-resolution artwork for a track using Deezer and iTunes.
        Returns a high-res cover image URL, or None if not found.
        """
        clean_title = re.sub(r"[\(\[\{].*?[\)\]\}]", "", title or "").strip()
        clean_artist = re.sub(r"[\(\[\{].*?[\)\]\}]", "", artist or "").strip()
        query = f"{clean_artist} {clean_title}".strip()
        if not query:
            return None

        try:
            async with httpx.AsyncClient(timeout=5.0, headers={"User-Agent": USER_AGENT}) as client:
                # 1. Deezer Track Search
                try:
                    dz_res = await _limited_get(
                        client,
                        "https://api.deezer.com/search",
                        params={"q": query, "limit": 1},
                    )
                    if dz_res.status_code == 200:
                        data = _json_object(dz_res).get("data", [])
                        if isinstance(data, list) and data and isinstance(data[0], dict):
                            alb = data[0].get("album") or {}
                            url = alb.get("cover_xl") or alb.get("cover_big") or alb.get("cover_medium")
                            if url:
                                return url
                except Exception as e:
                    LOGGER.debug(f"Deezer track search failed for {query}: {e}")

                # 2. iTunes Search API fallback (offers 600x600 artwork)
                try:
                    it_res = await _limited_get(
                        client,
                        "https://itunes.apple.com/search",
                        params={"term": query, "entity": "song", "limit": 1},
                    )
                    if it_res.status_code == 200:
                        results = _json_object(it_res).get("results", [])
                        if isinstance(results, list) and results and isinstance(results[0], dict):
                            art100 = results[0].get("artworkUrl100", "")
                            if art100:
                                return art100.replace("100x100bb.jpg", "600x600bb.jpg").replace("100x100bb.png", "600x600bb.png")
                except Exception as e:
                    LOGGER.debug(f"iTunes track search failed for {query}: {e}")

                # 3. If album is specified and not Singles, try Deezer album
                if album and album.lower() not in ("singles", "unknown album", ""):
                    try:
                        dz_alb = await _limited_get(
                            client,
                            "https://api.deezer.com/search/album",
                            params={"q": f'artist:"{clean_artist}" album:"{album}"', "limit": 1},
                        )
                        if dz_alb.status_code == 200:
                            a_data = _json_object(dz_alb).get("data", [])
                            if isinstance(a_data, list) and a_data and isinstance(a_data[0], dict):
                                url = a_data[0].get("cover_xl") or a_data[0].get("cover_big")
                                if url:
                                    return url
                    except Exception:
                        pass

                # 4. Fallback to artist portrait
                if clean_artist:
                    try:
                        dz_art = await _limited_get(
                            client,
                            "https://api.deezer.com/search/artist",
                            params={"q": clean_artist, "limit": 1},
                        )
                        if dz_art.status_code == 200:
                            art_data = _json_object(dz_art).get("data", [])
                            if isinstance(art_data, list) and art_data and isinstance(art_data[0], dict):
                                url = art_data[0].get("picture_xl") or art_data[0].get("picture_big")
                                if url:
                                    return url
                    except Exception:
                        pass
        except Exception as e:
            LOGGER.debug(f"Error fetching track artwork for {query}: {e}")

        return None

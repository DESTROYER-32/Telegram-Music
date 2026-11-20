import asyncio
import re
import time
from typing import Any, Dict, List, Optional
import urllib.parse
import httpx
from Backend.logger import LOGGER

USER_AGENT = "TelegramMusicServer/1.0 (+https://github.com/Telegram-Music)"
_API_SEMAPHORE = asyncio.Semaphore(3)


def parse_lrc_to_structured(synced_lrc: str) -> List[Dict[str, Any]]:
    """
    Parses raw LRC format lines into OpenSubsonic structured lyrics:
    [{"start": milliseconds, "value": "Lyric text"}]
    """
    if not synced_lrc:
        return []

    lines = []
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

        cache_key = f"{artist_clean.lower()}_{title_clean.lower()}"
        cached = await _db.lyrics.find_one({"_id": cache_key})
        if cached:
            has_lyrics = bool(cached.get("plain_lyrics") or cached.get("synced_lyrics"))
            if has_lyrics or (time.time() - cached.get("created_at", 0) < 86400):
                return {
                    "synced": cached.get("is_synced", False),
                    "plain_lyrics": cached.get("plain_lyrics", ""),
                    "synced_lyrics": cached.get("synced_lyrics", ""),
                    "structured": cached.get("structured_lines", []),
                }

        # Query LRCLIB API
        data = None
        try:
            async with _API_SEMAPHORE:
                async with httpx.AsyncClient(timeout=6.0, headers={"User-Agent": USER_AGENT}) as client:
                    params = {"artist_name": artist_clean, "track_name": title_clean}
                    if album:
                        params["album_name"] = album
                    if duration and duration > 0:
                        params["duration"] = str(duration)

                    resp = await client.get("https://lrclib.net/api/get", params=params)
                    if resp.status_code == 200:
                        data = resp.json()
                    elif resp.status_code == 404:
                        # Fallback to search endpoint with proximity check
                        search_resp = await client.get(
                            "https://lrclib.net/api/search",
                            params={"q": f"{title_clean} {artist_clean}"},
                        )
                        if search_resp.status_code == 200:
                            results = search_resp.json()
                            if results and isinstance(results, list):
                                for candidate in results[:5]:
                                    cand_title = (candidate.get("trackName") or candidate.get("name") or "").lower()
                                    if title_clean.lower() in cand_title or cand_title in title_clean.lower():
                                        data = candidate
                                        break
        except Exception as e:
            LOGGER.debug(f"Lyrics lookup error for '{title_clean} - {artist_clean}': {e}")

        plain_text = ""
        synced_lrc = ""
        structured = []
        is_synced = False

        if data:
            synced_lrc = data.get("syncedLyrics") or ""
            plain_text = data.get("plainLyrics") or ""

            if synced_lrc:
                structured = parse_lrc_to_structured(synced_lrc)
                is_synced = len(structured) > 0
            if not plain_text and synced_lrc:
                plain_text = re.sub(r"\[\d{1,2}:\d{1,2}(?:\.\d{1,3})?\]", "", synced_lrc).strip()

        # Cache in MongoDB (even empty results cached to prevent repeated failed lookups)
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

        artist_doc = await _db.artists.find_one({"name": name})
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
                    "biography": "",
                    "musicBrainzId": "",
                    "lastFmUrl": "",
                    "smallImageUrl": "",
                    "mediumImageUrl": "",
                    "largeImageUrl": "",
                    "similarArtist": [],
                }

        bio = ""
        image_small = ""
        image_med = ""
        image_large = ""
        mbid = ""
        lastfm_url = f"https://www.last.fm/music/{urllib.parse.quote_plus(name)}"

        try:
            async with _API_SEMAPHORE:
                async with httpx.AsyncClient(timeout=6.0, headers={"User-Agent": USER_AGENT}) as client:
                    # 1. Deezer for high-res imagery
                    try:
                        dz_res = await client.get(
                            "https://api.deezer.com/search/artist",
                            params={"q": name, "limit": 1},
                        )
                        if dz_res.status_code == 200:
                            dz_data = dz_res.json().get("data", [])
                            if dz_data:
                                first_art = dz_data[0]
                                image_small = first_art.get("picture_small") or ""
                                image_med = first_art.get("picture_medium") or ""
                                image_large = first_art.get("picture_xl") or first_art.get("picture_big") or ""
                    except Exception as e:
                        LOGGER.debug(f"Deezer artist lookup failed for {name}: {e}")

                    # 1b. iTunes Podcast / Artist fallback if Deezer had no picture
                    if not image_large:
                        try:
                            it_res = await client.get(
                                "https://itunes.apple.com/search",
                                params={"term": name, "limit": 1},
                            )
                            if it_res.status_code == 200:
                                it_results = it_res.json().get("results", [])
                                if it_results:
                                    first_res = it_results[0]
                                    pic = first_res.get("artworkUrl600") or first_res.get("artworkUrl100", "").replace("100x100bb.jpg", "600x600bb.jpg")
                                    if pic:
                                        image_large = pic
                                        image_med = pic
                                        image_small = pic
                        except Exception as e:
                            LOGGER.debug(f"iTunes fallback failed for {name}: {e}")

                    # 2. Wikipedia for biography
                    try:
                        wiki_title = urllib.parse.quote(name.replace(" ", "_"), safe="")
                        wiki_res = await client.get(f"https://en.wikipedia.org/api/rest_v1/page/summary/{wiki_title}")
                        if wiki_res.status_code == 200:
                            wiki_data = wiki_res.json()
                            bio = wiki_data.get("extract") or ""
                        elif wiki_res.status_code == 404:
                            # Try with (band) or (musician)
                            for suffix in ["_(band)", "_(musician)", "_(singer)"]:
                                alt_title = urllib.parse.quote(f"{name.replace(' ', '_')}{suffix}", safe="")
                                alt_res = await client.get(f"https://en.wikipedia.org/api/rest_v1/page/summary/{alt_title}")
                                if alt_res.status_code == 200:
                                    bio = alt_res.json().get("extract") or ""
                                    break
                    except Exception as e:
                        LOGGER.debug(f"Wikipedia summary lookup failed for {name}: {e}")

                    # 3. MusicBrainz for MBID
                    try:
                        mb_res = await client.get(
                            "https://musicbrainz.org/ws/2/artist/",
                            params={"query": f'artist:"{name}"', "fmt": "json", "limit": 1},
                        )
                        if mb_res.status_code == 200:
                            mb_artists = mb_res.json().get("artists", [])
                            if mb_artists:
                                mbid = mb_artists[0].get("id") or ""
                    except Exception as e:
                        LOGGER.debug(f"MusicBrainz lookup failed for {name}: {e}")
        except Exception as e:
            LOGGER.warning(f"Error enriching artist {name}: {e}")

        # Update cache in MongoDB
        has_data = bool(bio or mbid or image_large or image_med or image_small)
        update_data = {
            "biography": bio,
            "musicbrainz_id": mbid,
            "lastfm_url": lastfm_url,
            "small_image_url": image_small,
            "medium_image_url": image_med,
            "large_image_url": image_large,
            "similar_artists": [],
            "enriched": has_data,
            "enriched_at": now if has_data else 0,
            "enriched_failed_at": 0 if has_data else now,
        }
        await _db.artists.update_one({"name": name}, {"$set": update_data})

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

        album_doc = await _db.albums.find_one({"title": title, "artist_name": artist})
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
                    "notes": "",
                    "musicBrainzId": "",
                    "lastFmUrl": "",
                    "smallImageUrl": "",
                    "mediumImageUrl": "",
                    "largeImageUrl": "",
                }

        notes = ""
        mbid = ""
        image_small = ""
        image_med = ""
        image_large = ""
        lastfm_url = f"https://www.last.fm/music/{urllib.parse.quote_plus(artist)}/{urllib.parse.quote_plus(title)}"

        try:
            async with _API_SEMAPHORE:
                async with httpx.AsyncClient(timeout=6.0, headers={"User-Agent": USER_AGENT}) as client:
                    # 1. Deezer album search for cover art & release info
                    try:
                        dz_query = f'artist:"{artist}" album:"{title}"' if title.lower() not in ("singles", "unknown album") else artist
                        dz_res = await client.get(
                            "https://api.deezer.com/search/album" if title.lower() not in ("singles", "unknown album") else "https://api.deezer.com/search",
                            params={"q": dz_query, "limit": 1},
                        )
                        if dz_res.status_code == 200:
                            dz_data = dz_res.json().get("data", [])
                            if dz_data:
                                first_alb = dz_data[0].get("album", dz_data[0]) if "album" in dz_data[0] else dz_data[0]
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
                            it_res = await client.get(
                                "https://itunes.apple.com/search",
                                params={"term": it_term, "entity": "album", "limit": 1},
                            )
                            if it_res.status_code == 200:
                                results = it_res.json().get("results", [])
                                if results:
                                    art100 = results[0].get("artworkUrl100", "")
                                    if art100:
                                        image_large = art100.replace("100x100bb.jpg", "600x600bb.jpg")
                                        image_med = art100
                        except Exception as e:
                            LOGGER.debug(f"iTunes album lookup failed for {title}: {e}")

                    # 3. MusicBrainz for album MBID
                    try:
                        mb_res = await client.get(
                            "https://musicbrainz.org/ws/2/release/",
                            params={"query": f'release:"{title}" AND artist:"{artist}"', "fmt": "json", "limit": 1},
                        )
                        if mb_res.status_code == 200:
                            releases = mb_res.json().get("releases", [])
                            if releases:
                                mbid = releases[0].get("id") or ""
                    except Exception as e:
                        LOGGER.debug(f"MusicBrainz release lookup failed for {title}: {e}")
        except Exception as e:
            LOGGER.warning(f"Error enriching album {title}: {e}")

        # Update cache in MongoDB
        has_data = bool(notes or mbid or image_large or image_med or image_small)
        update_data = {
            "notes": notes,
            "musicbrainz_id": mbid,
            "lastfm_url": lastfm_url,
            "small_image_url": image_small,
            "medium_image_url": image_med,
            "large_image_url": image_large,
            "enriched": has_data,
            "enriched_at": now if has_data else 0,
            "enriched_failed_at": 0 if has_data else now,
        }
        await _db.albums.update_one({"title": title, "artist_name": artist}, {"$set": update_data})

        return {
            "notes": notes,
            "musicBrainzId": mbid,
            "lastFmUrl": lastfm_url,
            "smallImageUrl": image_small,
            "mediumImageUrl": image_med,
            "largeImageUrl": image_large,
        }

    @staticmethod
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
            async with _API_SEMAPHORE:
                async with httpx.AsyncClient(timeout=5.0, headers={"User-Agent": USER_AGENT}) as client:
                    # 1. Deezer Track Search
                    try:
                        dz_res = await client.get(
                            "https://api.deezer.com/search",
                            params={"q": query, "limit": 1},
                        )
                        if dz_res.status_code == 200:
                            data = dz_res.json().get("data", [])
                            if data:
                                alb = data[0].get("album", {})
                                url = alb.get("cover_xl") or alb.get("cover_big") or alb.get("cover_medium")
                                if url:
                                    return url
                    except Exception as e:
                        LOGGER.debug(f"Deezer track search failed for {query}: {e}")

                    # 2. iTunes Search API fallback (offers 600x600 artwork)
                    try:
                        it_res = await client.get(
                            "https://itunes.apple.com/search",
                            params={"term": query, "entity": "song", "limit": 1},
                        )
                        if it_res.status_code == 200:
                            results = it_res.json().get("results", [])
                            if results:
                                art100 = results[0].get("artworkUrl100", "")
                                if art100:
                                    return art100.replace("100x100bb.jpg", "600x600bb.jpg").replace("100x100bb.png", "600x600bb.png")
                    except Exception as e:
                        LOGGER.debug(f"iTunes track search failed for {query}: {e}")

                    # 3. If album is specified and not Singles, try Deezer album
                    if album and album.lower() not in ("singles", "unknown album", ""):
                        try:
                            dz_alb = await client.get(
                                "https://api.deezer.com/search/album",
                                params={"q": f'artist:"{clean_artist}" album:"{album}"', "limit": 1},
                            )
                            if dz_alb.status_code == 200:
                                a_data = dz_alb.json().get("data", [])
                                if a_data:
                                    url = a_data[0].get("cover_xl") or a_data[0].get("cover_big")
                                    if url:
                                        return url
                        except Exception:
                            pass

                    # 4. Fallback to artist portrait
                    if clean_artist:
                        try:
                            dz_art = await client.get(
                                "https://api.deezer.com/search/artist",
                                params={"q": clean_artist, "limit": 1},
                            )
                            if dz_art.status_code == 200:
                                art_data = dz_art.json().get("data", [])
                                if art_data:
                                    url = art_data[0].get("picture_xl") or art_data[0].get("picture_big")
                                    if url:
                                        return url
                        except Exception:
                            pass
        except Exception as e:
            LOGGER.debug(f"Error fetching track artwork for {query}: {e}")

        return None

import asyncio
import hashlib
import re
import time
from typing import Any, Dict, List, Optional
from motor.motor_asyncio import AsyncIOMotorClient
from Backend.config import Config
from Backend.logger import LOGGER

_client: Optional[AsyncIOMotorClient] = None
_db = None


async def init_db():
    global _client, _db
    if _client is None:
        LOGGER.info(f"Connecting to MongoDB at {Config.DATABASE_URL.split('@')[-1]}...")
        _client = AsyncIOMotorClient(Config.DATABASE_URL, serverSelectionTimeoutMS=5000)
        # Default database name if not specified in URI
        _db = _client.get_default_database("telegram_music")

        # Create indexes
        await _db.tracks.create_index([("channel_id", 1), ("message_id", 1)], unique=True)
        await _db.tracks.create_index([("artist_id", 1)])
        await _db.tracks.create_index([("album_id", 1)])
        await _db.tracks.create_index([("title", "text"), ("artist_name", "text"), ("album_name", "text")])
        await _db.artists.create_index([("name", 1)], unique=True)
        await _db.albums.create_index([("title", 1), ("artist_id", 1)], unique=True)
        await _db.channels.create_index([("channel_id", 1)], unique=True)
        await _db.playback_history.create_index([("timestamp", -1)])
        await _db.playback_history.create_index([("track_id", 1)])
        await _db.tracks.create_index([("play_count", -1)])
        await _db.playlists.create_index([("id", 1)], unique=True)
        await _db.stars.create_index([("username", 1), ("item_id", 1), ("type", 1)], unique=True)
        await _db.tracks.create_index([("genre", 1)])
        await _db.users.create_index([("username", 1)], unique=True)
        await _db.api_tokens.create_index([("token", 1)], unique=True)
        await _db.scan_state.create_index([("channel_id", 1)], unique=True)

        # Seed initial channels from Config if collection is empty
        channel_count = await _db.channels.count_documents({})
        if channel_count == 0 and Config.MUSIC_CHANNELS:
            for ch in Config.MUSIC_CHANNELS:
                await _db.channels.update_one(
                    {"channel_id": int(ch)},
                    {"$setOnInsert": {
                        "channel_id": int(ch),
                        "title": f"Channel {ch}",
                        "username": "",
                        "is_active": True,
                        "scan_status": "idle",
                        "last_scanned_id": 0,
                        "total_tracks": 0,
                        "created_at": time.time(),
                        "updated_at": time.time(),
                    }},
                    upsert=True,
                )

        await MusicDB.get_settings()
        LOGGER.info("Database initialized successfully.")


def make_id(text: str) -> str:
    """Generate a clean deterministic hash ID from a string."""
    return hashlib.md5(text.lower().strip().encode("utf-8")).hexdigest()[:16]


class MusicDB:
    _settings_cache: Optional[Dict[str, Any]] = None

    @classmethod
    def get_cached_setting(cls, key: str, default: Any = None) -> Any:
        if cls._settings_cache and key in cls._settings_cache:
            val = cls._settings_cache[key]
            if val is not None and val != "":
                return val
        return default
    async def upsert_track(data: Dict[str, Any]) -> str:
        """
        Upsert a track, and automatically maintain Artist and Album records.
        """
        title = data.get("title", "Unknown Title").strip() or "Unknown Title"
        artist_name = data.get("artist_name", "Unknown Artist").strip() or "Unknown Artist"
        album_name = data.get("album_name", "Unknown Album").strip() or "Unknown Album"

        artist_id = make_id(artist_name)
        album_id = make_id(f"{artist_name} - {album_name}")
        track_id = make_id(f"{data['channel_id']}_{data['message_id']}")

        data["id"] = track_id
        data["title"] = title
        data["artist_id"] = artist_id
        data["artist_name"] = artist_name
        data["album_id"] = album_id
        data["album_name"] = album_name
        data["updated_at"] = time.time()

        # 1. Upsert Track
        await _db.tracks.update_one(
            {"channel_id": data["channel_id"], "message_id": data["message_id"]},
            {"$set": data},
            upsert=True,
        )

        # 2. Upsert Artist
        await _db.artists.update_one(
            {"id": artist_id},
            {
                "$setOnInsert": {
                    "id": artist_id,
                    "name": artist_name,
                    "created_at": time.time(),
                },
                "$addToSet": {"albums": album_id},
            },
            upsert=True,
        )

        # 3. Upsert Album
        album_set = {}
        if data.get("year"):
            album_set["year"] = data["year"]
        if data.get("genre"):
            album_set["genre"] = data["genre"]
        if data.get("cover_file_id"):
            album_set["cover_file_id"] = data["cover_file_id"]

        album_update_op: Dict[str, Any] = {
            "$setOnInsert": {
                "id": album_id,
                "title": album_name,
                "artist_id": artist_id,
                "artist_name": artist_name,
                "created_at": time.time(),
            },
            "$addToSet": {"tracks": track_id},
        }
        if album_set:
            album_update_op["$set"] = album_set

        await _db.albums.update_one(
            {"id": album_id},
            album_update_op,
            upsert=True,
        )

        return track_id

    @staticmethod
    async def get_track(track_id: str) -> Optional[Dict[str, Any]]:
        return await _db.tracks.find_one({"id": track_id}, {"_id": 0})

    @staticmethod
    async def get_tracks(limit: int = 500, offset: int = 0) -> List[Dict[str, Any]]:
        cursor = _db.tracks.find({}, {"_id": 0}).sort("updated_at", -1).skip(offset).limit(limit)
        return await cursor.to_list(length=limit)

    @staticmethod
    async def get_last_modified() -> int:
        doc = await _db.tracks.find_one({}, {"updated_at": 1, "_id": 0}, sort=[("updated_at", -1)])
        if doc and "updated_at" in doc:
            return int(doc["updated_at"] * 1000)
        return int(time.time() * 1000)

    @staticmethod
    async def get_tracks_by_album(album_id: str) -> List[Dict[str, Any]]:
        cursor = _db.tracks.find({"album_id": album_id}, {"_id": 0}).sort("track_number", 1)
        return await cursor.to_list(length=500)

    @staticmethod
    async def get_artists() -> List[Dict[str, Any]]:
        cursor = _db.artists.find({}, {"_id": 0}).sort("name", 1)
        artists = await cursor.to_list(length=2000)
        # enrich with counts
        for art in artists:
            art["album_count"] = len(art.get("albums", []))
        return artists

    @staticmethod
    async def get_artist(artist_id: str) -> Optional[Dict[str, Any]]:
        return await _db.artists.find_one({"id": artist_id}, {"_id": 0})

    @staticmethod
    async def get_albums(artist_id: Optional[str] = None) -> List[Dict[str, Any]]:
        query = {"artist_id": artist_id} if artist_id else {}
        cursor = _db.albums.find(query, {"_id": 0}).sort("title", 1)
        albums = await cursor.to_list(length=2000)
        for alb in albums:
            alb["song_count"] = len(alb.get("tracks", []))
        return albums

    @staticmethod
    async def get_album(album_id: str) -> Optional[Dict[str, Any]]:
        album = await _db.albums.find_one({"id": album_id}, {"_id": 0})
        if album:
            album["song_count"] = len(album.get("tracks", []))
        return album

    @staticmethod
    async def search(
        query: str,
        artist_offset: int = 0,
        artist_limit: int = 500,
        album_offset: int = 0,
        album_limit: int = 500,
        song_offset: int = 0,
        song_limit: int = 500,
        limit: Optional[int] = None,
    ) -> Dict[str, List[Dict[str, Any]]]:
        if limit is not None:
            artist_limit = limit
            album_limit = limit
            song_limit = limit

        # Clean query: strip quotes if present e.g. '""'
        q = (query or "").strip().strip('"').strip("'")
        if q:
            escaped_q = re.escape(q)
            rgx = {"$regex": escaped_q, "$options": "i"}
            art_q = {"name": rgx}
            alb_q = {"$or": [{"title": rgx}, {"artist_name": rgx}]}
            trk_q = {"$or": [{"title": rgx}, {"artist_name": rgx}, {"album_name": rgx}]}
        else:
            art_q = {}
            alb_q = {}
            trk_q = {}

        artists_cursor = _db.artists.find(art_q, {"_id": 0}).skip(artist_offset).limit(artist_limit)
        albums_cursor = _db.albums.find(alb_q, {"_id": 0}).skip(album_offset).limit(album_limit)
        tracks_cursor = _db.tracks.find(trk_q, {"_id": 0}).sort("updated_at", -1).skip(song_offset).limit(song_limit)

        artists, albums, tracks = await asyncio.gather(
            artists_cursor.to_list(length=artist_limit),
            albums_cursor.to_list(length=album_limit),
            tracks_cursor.to_list(length=song_limit),
        )

        return {
            "artists": artists,
            "albums": albums,
            "tracks": tracks,
        }

    @staticmethod
    async def get_stats() -> Dict[str, int]:
        tracks_count, artists_count, albums_count, channels_count = await asyncio.gather(
            _db.tracks.count_documents({}),
            _db.artists.count_documents({}),
            _db.albums.count_documents({}),
            _db.channels.count_documents({}),
        )
        return {
            "tracks": tracks_count,
            "artists": artists_count,
            "albums": albums_count,
            "channels": channels_count,
        }

    # --- Channels Management ---

    @staticmethod
    async def get_channels() -> List[Dict[str, Any]]:
        cursor = _db.channels.find({}, {"_id": 0}).sort("created_at", -1)
        channels = await cursor.to_list(length=100)
        if not channels:
            return []

        pipeline = [
            {"$group": {"_id": "$channel_id", "total": {"$sum": 1}}}
        ]
        counts = await _db.tracks.aggregate(pipeline).to_list(length=1000)
        counts_map = {item["_id"]: item["total"] for item in counts}

        for ch in channels:
            ch["total_tracks"] = counts_map.get(ch["channel_id"], 0)
        return channels

    @staticmethod
    async def get_channel(channel_id: int) -> Optional[Dict[str, Any]]:
        return await _db.channels.find_one({"channel_id": int(channel_id)}, {"_id": 0})

    @staticmethod
    async def add_channel(channel_id: int, title: str = "", username: str = "") -> Dict[str, Any]:
        cid = int(channel_id)
        doc = {
            "channel_id": cid,
            "title": title or f"Channel {cid}",
            "username": username or "",
            "is_active": True,
            "scan_status": "idle",
            "last_scanned_id": 0,
            "total_tracks": 0,
            "created_at": time.time(),
            "updated_at": time.time(),
        }
        await _db.channels.update_one({"channel_id": cid}, {"$set": doc}, upsert=True)
        return doc

    @staticmethod
    async def update_channel(channel_id: int, update_data: Dict[str, Any]) -> bool:
        update_data["updated_at"] = time.time()
        res = await _db.channels.update_one({"channel_id": int(channel_id)}, {"$set": update_data})
        return res.matched_count > 0

    @staticmethod
    async def remove_channel(channel_id: int) -> bool:
        cid = int(channel_id)
        # Find all tracks belonging to this channel
        tracks = await _db.tracks.find({"channel_id": cid}, {"id": 1, "album_id": 1, "artist_id": 1}).to_list(length=100000)
        track_ids = [t["id"] for t in tracks]
        album_ids = list({t["album_id"] for t in tracks if t.get("album_id")})
        artist_ids = list({t["artist_id"] for t in tracks if t.get("artist_id")})

        if track_ids:
            # Delete tracks
            await _db.tracks.delete_many({"channel_id": cid})
            # Remove tracks from albums
            for alb_id in album_ids:
                await _db.albums.update_one({"id": alb_id}, {"$pull": {"tracks": {"$in": track_ids}}})
                # Check if album is now empty
                alb_doc = await _db.albums.find_one({"id": alb_id}, {"tracks": 1})
                if alb_doc and not alb_doc.get("tracks"):
                    await _db.albums.delete_one({"id": alb_id})
                    for art_id in artist_ids:
                        await _db.artists.update_one({"id": art_id}, {"$pull": {"albums": alb_id}})

            # Prune empty artists
            for art_id in artist_ids:
                art_doc = await _db.artists.find_one({"id": art_id}, {"albums": 1})
                if art_doc and not art_doc.get("albums"):
                    await _db.artists.delete_one({"id": art_id})

        res = await _db.channels.delete_one({"channel_id": cid})
        return res.deleted_count > 0

    @staticmethod
    async def clear_scan_database(channel_id: Optional[int] = None) -> Dict[str, Any]:
        """
        Clear indexed music library data (tracks, albums, artists, scan cursors).
        If channel_id is provided, only tracks belonging to that channel are wiped.
        """
        if channel_id is not None:
            cid = int(channel_id)
            res_tracks = await _db.tracks.delete_many({"channel_id": cid})
            await _db.channels.update_one(
                {"channel_id": cid},
                {"$set": {
                    "last_scanned_id": 0,
                    "scan_status": "idle",
                    "scan_percent": 0.0,
                    "total_tracks": 0,
                    "updated_at": time.time(),
                }}
            )
            await _db.scan_state.delete_many({"channel_id": cid})

            # Check if any tracks remain globally
            remaining = await _db.tracks.count_documents({})
            if remaining == 0:
                res_alb = await _db.albums.delete_many({})
                res_art = await _db.artists.delete_many({})
                await _db.playback_history.delete_many({})
                deleted_albums = res_alb.deleted_count
                deleted_artists = res_art.deleted_count
            else:
                # Remove orphan albums and artists
                active_albums = await _db.tracks.distinct("album_id")
                res_alb = await _db.albums.delete_many({"id": {"$nin": active_albums}})
                active_artists = await _db.tracks.distinct("artist_id")
                res_art = await _db.artists.delete_many({"id": {"$nin": active_artists}})
                deleted_albums = res_alb.deleted_count
                deleted_artists = res_art.deleted_count

            try:
                from Backend.subsonic.router import _COVER_CACHE
                _COVER_CACHE.clear()
            except Exception:
                pass

            LOGGER.info(f"Cleared scan database for channel {cid}: {res_tracks.deleted_count} tracks removed.")
            return {
                "status": "ok",
                "cleared_scope": f"channel_{cid}",
                "deleted_tracks": res_tracks.deleted_count,
                "deleted_albums": deleted_albums,
                "deleted_artists": deleted_artists,
            }

        # Clear entire scan database across all channels
        res_tracks = await _db.tracks.delete_many({})
        res_albums = await _db.albums.delete_many({})
        res_artists = await _db.artists.delete_many({})
        await _db.playback_history.delete_many({})
        await _db.scan_state.delete_many({})
        await _db.channels.update_many(
            {},
            {"$set": {
                "last_scanned_id": 0,
                "scan_status": "idle",
                "scan_percent": 0.0,
                "total_tracks": 0,
                "updated_at": time.time(),
            }}
        )

        try:
            from Backend.subsonic.router import _COVER_CACHE
            _COVER_CACHE.clear()
        except Exception:
            pass

        LOGGER.info(f"Cleared entire scan database: {res_tracks.deleted_count} tracks, {res_albums.deleted_count} albums, {res_artists.deleted_count} artists removed.")
        return {
            "status": "ok",
            "cleared_scope": "all",
            "deleted_tracks": res_tracks.deleted_count,
            "deleted_albums": res_albums.deleted_count,
            "deleted_artists": res_artists.deleted_count,
        }

    # --- Settings Management ---

    @classmethod
    async def get_settings(cls) -> Dict[str, Any]:
        if cls._settings_cache is not None:
            return cls._settings_cache
        doc = await _db.settings.find_one({"_id": "app_settings"}, {"_id": 0})
        if not doc:
            doc = {
                "multi_tokens": [],
                "subsonic_user": Config.SUBSONIC_USER,
                "subsonic_pass": Config.SUBSONIC_PASS,
                "base_url": Config.BASE_URL,
                "streaming_chunk_size_kb": 512,
                "prefetch_chunks": 4,
            }
            await _db.settings.update_one({"_id": "app_settings"}, {"$set": doc}, upsert=True)
        cls._settings_cache = doc
        return doc

    @classmethod
    async def update_settings(cls, new_settings: Dict[str, Any]) -> Dict[str, Any]:
        clean = {k: v for k, v in new_settings.items() if k != "_id"}
        clean["updated_at"] = time.time()
        await _db.settings.update_one({"_id": "app_settings"}, {"$set": clean}, upsert=True)
        doc = await _db.settings.find_one({"_id": "app_settings"}, {"_id": 0})
        cls._settings_cache = doc
        return doc

    # --- Playback Telemetry & History ---

    @staticmethod
    async def record_playback(session: Dict[str, Any]) -> None:
        """Record completed stream session into history and increment play counts."""
        now = time.time()
        track_id = session.get("track_id")
        username = (session.get("username") or "anonymous").lower().strip()
        history_doc = {
            "stream_id": session.get("stream_id"),
            "track_id": track_id,
            "username": username,
            "title": session.get("title"),
            "artist_name": session.get("artist_name"),
            "album_name": session.get("album_name"),
            "suffix": session.get("suffix"),
            "bitrate": session.get("bitrate"),
            "client_name": session.get("client_name"),
            "client_device": session.get("client_device"),
            "client_ip": session.get("client_ip"),
            "bytes_streamed": session.get("bytes_streamed", 0),
            "duration": session.get("duration", 0),
            "dc_id": session.get("dc_id"),
            "bot_index": session.get("bot_index", 0),
            "avg_mbps": session.get("avg_mbps", 0.0),
            "status": session.get("status", "completed"),
            "timestamp": now,
        }
        await _db.playback_history.insert_one(history_doc)

        if track_id:
            await _db.tracks.update_one(
                {"id": track_id},
                {
                    "$inc": {"play_count": 1, "bytes_served": session.get("bytes_streamed", 0)},
                    "$set": {"last_played_at": now},
                },
            )

        # Maintain isolated per-user playback profile
        if track_id and username:
            await _db.user_playback.update_one(
                {"username": username},
                {"$set": {
                    "username": username,
                    "last_track_id": track_id,
                    "last_track": {
                        "id": track_id,
                        "title": session.get("title"),
                        "artist_name": session.get("artist_name"),
                        "album_name": session.get("album_name"),
                        "suffix": session.get("suffix"),
                        "bitrate": session.get("bitrate"),
                        "duration": session.get("duration"),
                    },
                    "updated_at": now,
                }},
                upsert=True,
            )

    @staticmethod
    async def get_user_playback_state(username: str) -> Optional[Dict[str, Any]]:
        """Retrieve the isolated last-played track and state for a specific user profile."""
        u = (username or "anonymous").lower().strip()
        doc = await _db.user_playback.find_one({"username": u}, {"_id": 0})
        return doc

    @staticmethod
    async def get_analytics_summary() -> Dict[str, Any]:
        """Aggregate telemetry stats: today's streams, total bandwidth, top tracks/artists."""
        from datetime import datetime, timezone

        now = datetime.now(timezone.utc)
        midnight_today = datetime(now.year, now.month, now.day, tzinfo=timezone.utc).timestamp()

        # Count today's streams
        today_streams = await _db.playback_history.count_documents({"timestamp": {"$gte": midnight_today}})
        total_history = await _db.playback_history.count_documents({})

        # Aggregate bandwidth
        bandwidth_pipeline = [
            {"$group": {
                "_id": None,
                "total_bytes": {"$sum": "$bytes_streamed"},
                "today_bytes": {
                    "$sum": {
                        "$cond": [{"$gte": ["$timestamp", midnight_today]}, "$bytes_streamed", 0]
                    }
                }
            }}
        ]
        bw_res = await _db.playback_history.aggregate(bandwidth_pipeline).to_list(1)
        total_bytes = bw_res[0]["total_bytes"] if bw_res else 0
        today_bytes = bw_res[0]["today_bytes"] if bw_res else 0

        # Top 5 tracks by play_count
        top_tracks_cursor = _db.tracks.find(
            {"play_count": {"$gt": 0}},
            {"_id": 0, "id": 1, "title": 1, "artist_name": 1, "album_name": 1, "suffix": 1, "play_count": 1}
        ).sort("play_count", -1).limit(5)
        top_tracks = await top_tracks_cursor.to_list(5)

        # Top 5 artists by aggregated play_count
        top_artists_pipeline = [
            {"$match": {"play_count": {"$gt": 0}}},
            {"$group": {
                "_id": "$artist_name",
                "total_plays": {"$sum": "$play_count"},
                "track_count": {"$sum": 1}
            }},
            {"$sort": {"total_plays": -1}},
            {"$limit": 5}
        ]
        top_artists_res = await _db.tracks.aggregate(top_artists_pipeline).to_list(5)
        top_artists = [
            {"name": item["_id"], "plays": item["total_plays"], "tracks": item["track_count"]}
            for item in top_artists_res
        ]

        # Client breakdown
        client_pipeline = [
            {"$group": {"_id": "$client_name", "count": {"$sum": 1}}},
            {"$sort": {"count": -1}},
            {"$limit": 5}
        ]
        client_res = await _db.playback_history.aggregate(client_pipeline).to_list(5)
        clients = [{"client": item["_id"] or "Unknown", "count": item["count"]} for item in client_res]

        return {
            "today_streams": today_streams,
            "total_streams": total_history,
            "today_bytes": today_bytes,
            "today_mb": round(today_bytes / (1024 * 1024), 2),
            "total_bytes": total_bytes,
            "total_gb": round(total_bytes / (1024 * 1024 * 1024), 3),
            "top_tracks": top_tracks,
            "top_artists": top_artists,
            "clients": clients,
        }

    # --- Playlists ---

    @staticmethod
    async def create_playlist(
        name: str,
        song_ids: Optional[List[str]] = None,
        comment: str = "",
        owner: str = "admin",
        public: bool = True,
    ) -> str:
        song_ids = song_ids or []
        playlist_id = make_id(f"{owner}_{name}_{time.time()}")
        now = time.time()

        duration = 0
        if song_ids:
            tracks = await _db.tracks.find({"id": {"$in": song_ids}}).to_list(len(song_ids))
            duration = sum(t.get("duration", 0) for t in tracks)

        doc = {
            "id": playlist_id,
            "name": name,
            "comment": comment,
            "owner": owner,
            "public": public,
            "song_count": len(song_ids),
            "duration": duration,
            "tracks": song_ids,
            "cover_art": f"pl-{playlist_id}",
            "created_at": now,
            "updated_at": now,
        }
        await _db.playlists.insert_one(doc)
        return playlist_id

    @staticmethod
    async def get_playlists(owner: Optional[str] = None) -> List[Dict[str, Any]]:
        query = {}
        if owner:
            query = {"$or": [{"owner": owner}, {"public": True}]}
        cursor = _db.playlists.find(query, {"_id": 0}).sort("updated_at", -1)
        return await cursor.to_list(500)

    @staticmethod
    async def get_playlist(playlist_id: str) -> Optional[Dict[str, Any]]:
        return await _db.playlists.find_one({"id": playlist_id}, {"_id": 0})

    @staticmethod
    async def update_playlist(
        playlist_id: str,
        name: Optional[str] = None,
        comment: Optional[str] = None,
        public: Optional[bool] = None,
        song_ids_to_add: Optional[List[str]] = None,
        song_indices_to_remove: Optional[List[int]] = None,
    ) -> bool:
        pl = await _db.playlists.find_one({"id": playlist_id})
        if not pl:
            return False

        tracks = list(pl.get("tracks", []))
        if song_ids_to_add:
            tracks.extend(song_ids_to_add)

        if song_indices_to_remove:
            for idx in sorted(song_indices_to_remove, reverse=True):
                if 0 <= idx < len(tracks):
                    tracks.pop(idx)

        duration = 0
        if tracks:
            track_docs = await _db.tracks.find({"id": {"$in": tracks}}).to_list(len(tracks))
            dur_map = {t["id"]: t.get("duration", 0) for t in track_docs}
            duration = sum(dur_map.get(tid, 0) for tid in tracks)

        updates: Dict[str, Any] = {
            "tracks": tracks,
            "song_count": len(tracks),
            "duration": duration,
            "updated_at": time.time(),
        }
        if name is not None:
            updates["name"] = name
        if comment is not None:
            updates["comment"] = comment
        if public is not None:
            updates["public"] = public

        await _db.playlists.update_one({"id": playlist_id}, {"$set": updates})
        return True

    @staticmethod
    async def delete_playlist(playlist_id: str) -> bool:
        res = await _db.playlists.delete_one({"id": playlist_id})
        return res.deleted_count > 0

    @staticmethod
    async def get_tracks_by_ids(track_ids: List[str]) -> List[Dict[str, Any]]:
        if not track_ids:
            return []
        cursor = _db.tracks.find({"id": {"$in": track_ids}}, {"_id": 0})
        docs = await cursor.to_list(len(track_ids))
        doc_map = {d["id"]: d for d in docs}
        return [doc_map[tid] for tid in track_ids if tid in doc_map]

    # --- Stars ---

    @staticmethod
    async def star_items(
        username: str,
        song_ids: Optional[List[str]] = None,
        album_ids: Optional[List[str]] = None,
        artist_ids: Optional[List[str]] = None,
    ) -> None:
        now = time.time()
        ops = []
        for sid in (song_ids or []):
            if sid:
                ops.append(_db.stars.update_one(
                    {"username": username, "item_id": sid, "type": "song"},
                    {"$set": {"starred_at": now}},
                    upsert=True,
                ))
        for aid in (album_ids or []):
            if aid:
                ops.append(_db.stars.update_one(
                    {"username": username, "item_id": aid, "type": "album"},
                    {"$set": {"starred_at": now}},
                    upsert=True,
                ))
        for arid in (artist_ids or []):
            if arid:
                ops.append(_db.stars.update_one(
                    {"username": username, "item_id": arid, "type": "artist"},
                    {"$set": {"starred_at": now}},
                    upsert=True,
                ))
        if ops:
            await asyncio.gather(*ops)

    @staticmethod
    async def unstar_items(
        username: str,
        song_ids: Optional[List[str]] = None,
        album_ids: Optional[List[str]] = None,
        artist_ids: Optional[List[str]] = None,
    ) -> None:
        ops = []
        for sid in (song_ids or []):
            if sid:
                ops.append(_db.stars.delete_one({"username": username, "item_id": sid, "type": "song"}))
        for aid in (album_ids or []):
            if aid:
                ops.append(_db.stars.delete_one({"username": username, "item_id": aid, "type": "album"}))
        for arid in (artist_ids or []):
            if arid:
                ops.append(_db.stars.delete_one({"username": username, "item_id": arid, "type": "artist"}))
        if ops:
            await asyncio.gather(*ops)

    @staticmethod
    async def get_starred(username: str) -> Dict[str, List[Dict[str, Any]]]:
        stars = await _db.stars.find({"username": username}, {"_id": 0}).to_list(1000)
        song_ids = [s["item_id"] for s in stars if s["type"] == "song"]
        album_ids = [s["item_id"] for s in stars if s["type"] == "album"]
        artist_ids = [s["item_id"] for s in stars if s["type"] == "artist"]
        star_map = {s["item_id"]: s.get("starred_at", 0) for s in stars}

        songs = []
        if song_ids:
            s_docs = await _db.tracks.find({"id": {"$in": song_ids}}, {"_id": 0}).to_list(len(song_ids))
            for s in s_docs:
                s["starred"] = star_map.get(s["id"], 0)
                songs.append(s)

        albums = []
        if album_ids:
            a_docs = await _db.albums.find({"id": {"$in": album_ids}}, {"_id": 0}).to_list(len(album_ids))
            for a in a_docs:
                a["starred"] = star_map.get(a["id"], 0)
                albums.append(a)

        artists = []
        if artist_ids:
            ar_docs = await _db.artists.find({"id": {"$in": artist_ids}}, {"_id": 0}).to_list(len(artist_ids))
            for ar in ar_docs:
                ar["starred"] = star_map.get(ar["id"], 0)
                artists.append(ar)

        return {"songs": songs, "albums": albums, "artists": artists}

    # --- Browsing & Filtering ---

    @staticmethod
    async def get_random_songs(
        size: int = 10,
        genre: Optional[str] = None,
        from_year: Optional[int] = None,
        to_year: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        size = min(max(1, size), 500)
        match: Dict[str, Any] = {}
        if genre:
            match["genre"] = {"$regex": f"^{re.escape(genre)}$", "$options": "i"}
        if from_year or to_year:
            year_query: Dict[str, Any] = {}
            if from_year:
                year_query["$gte"] = from_year
            if to_year:
                year_query["$lte"] = to_year
            match["year"] = year_query

        pipeline = []
        if match:
            pipeline.append({"$match": match})
        pipeline.append({"$sample": {"size": size}})
        pipeline.append({"$project": {"_id": 0}})

        return await _db.tracks.aggregate(pipeline).to_list(size)

    @staticmethod
    async def get_songs_by_genre(genre: str, count: int = 10, offset: int = 0) -> List[Dict[str, Any]]:
        count = min(max(1, count), 500)
        query = {"genre": {"$regex": f"^{re.escape(genre)}$", "$options": "i"}}
        cursor = _db.tracks.find(query, {"_id": 0}).skip(offset).limit(count)
        return await cursor.to_list(count)

    @staticmethod
    async def get_top_songs(artist_name: str, count: int = 50) -> List[Dict[str, Any]]:
        count = min(max(1, count), 500)
        query = {"artist_name": {"$regex": f"^{re.escape(artist_name)}$", "$options": "i"}}
        cursor = _db.tracks.find(query, {"_id": 0}).sort("play_count", -1).limit(count)
        return await cursor.to_list(count)

    @staticmethod
    async def get_genres() -> List[Dict[str, Any]]:
        pipeline = [
            {"$match": {"genre": {"$exists": True, "$ne": "", "$nin": [None, "Unknown"]}}},
            {"$group": {
                "_id": "$genre",
                "songCount": {"$sum": 1},
                "albums": {"$addToSet": "$album_id"},
            }},
            {"$project": {
                "name": "$_id",
                "songCount": 1,
                "albumCount": {"$size": "$albums"},
                "_id": 0,
            }},
            {"$sort": {"songCount": -1}},
        ]
        return await _db.tracks.aggregate(pipeline).to_list(500)

    @staticmethod
    async def get_album_list_by_type(
        list_type: str,
        size: int = 500,
        offset: int = 0,
        from_year: Optional[int] = None,
        to_year: Optional[int] = None,
        genre: Optional[str] = None,
        username: str = "admin",
    ) -> List[Dict[str, Any]]:
        size = min(max(1, size), 500)
        list_type = list_type.lower() if list_type else "newest"

        if list_type == "starred":
            stars = await _db.stars.find({"username": username, "type": "album"}, {"_id": 0}).to_list(1000)
            album_ids = [s["item_id"] for s in stars]
            if not album_ids:
                return []
            cursor = _db.albums.find({"id": {"$in": album_ids}}, {"_id": 0}).skip(offset).limit(size)
            return await cursor.to_list(size)

        if list_type == "random":
            pipeline = [
                {"$sample": {"size": size}},
                {"$project": {"_id": 0}},
            ]
            return await _db.albums.aggregate(pipeline).to_list(size)

        query: Dict[str, Any] = {}
        if genre:
            query["genre"] = {"$regex": re.escape(genre), "$options": "i"}
        if from_year or to_year:
            y_filter = {}
            if from_year:
                y_filter["$gte"] = from_year
            if to_year:
                y_filter["$lte"] = to_year
            query["year"] = y_filter

        sort_field = "title"
        sort_dir = 1

        if list_type in ("newest", "byyear"):
            sort_field = "created_at"
            sort_dir = -1
        elif list_type in ("frequent", "recent"):
            sort_field = "updated_at"
            sort_dir = -1
        elif list_type == "alphabeticalbyartist":
            sort_field = "artist_name"
            sort_dir = 1
        elif list_type == "alphabeticalbyname":
            sort_field = "title"
            sort_dir = 1

        cursor = _db.albums.find(query, {"_id": 0}).sort(sort_field, sort_dir).skip(offset).limit(size)
        return await cursor.to_list(size)

    # --- User Management (Subsonic Multi-User / RBAC) ---

    @staticmethod
    async def get_user(username: str) -> Optional[Dict[str, Any]]:
        if not username:
            return None
        return await _db.users.find_one({"username": username.lower().strip()}, {"_id": 0})

    @staticmethod
    async def get_users() -> List[Dict[str, Any]]:
        cursor = _db.users.find({}, {"_id": 0}).sort("username", 1)
        return await cursor.to_list(100)

    @staticmethod
    async def create_user(user_data: Dict[str, Any]) -> str:
        username = user_data["username"].lower().strip()
        now = time.time()
        doc = {
            "username": username,
            "password": user_data.get("password", ""),
            "email": user_data.get("email", f"{username}@local"),
            "scrobblingEnabled": bool(user_data.get("scrobblingEnabled", True)),
            "adminRole": bool(user_data.get("adminRole", False)),
            "settingsRole": bool(user_data.get("settingsRole", False)),
            "downloadRole": bool(user_data.get("downloadRole", True)),
            "uploadRole": bool(user_data.get("uploadRole", False)),
            "playlistRole": bool(user_data.get("playlistRole", True)),
            "coverArtRole": bool(user_data.get("coverArtRole", True)),
            "commentRole": bool(user_data.get("commentRole", True)),
            "podcastRole": bool(user_data.get("podcastRole", False)),
            "streamRole": bool(user_data.get("streamRole", True)),
            "jukeboxRole": bool(user_data.get("jukeboxRole", False)),
            "shareRole": bool(user_data.get("shareRole", False)),
            "created_at": now,
            "updated_at": now,
        }
        await _db.users.update_one({"username": username}, {"$set": doc}, upsert=True)
        return username

    @staticmethod
    async def update_user(username: str, updates: Dict[str, Any]) -> bool:
        clean = {k: v for k, v in updates.items() if k not in ("_id", "username")}
        clean["updated_at"] = time.time()
        res = await _db.users.update_one({"username": username.lower().strip()}, {"$set": clean})
        return res.matched_count > 0

    @staticmethod
    async def delete_user(username: str) -> bool:
        res = await _db.users.delete_one({"username": username.lower().strip()})
        return res.deleted_count > 0

    # --- Smart Playlists ---

    @staticmethod
    async def get_smart_playlist(smart_id: str, username: str = "admin") -> Optional[Dict[str, Any]]:
        tracks = []
        name = ""
        comment = ""
        u = (username or "admin").lower().strip()

        if smart_id == "smart-top-played":
            name = "Top 50 Most Played"
            comment = "Most streamed tracks across the library"
            cursor = _db.tracks.find({"play_count": {"$gt": 0}}, {"_id": 0}).sort("play_count", -1).limit(50)
            tracks = await cursor.to_list(50)
        elif smart_id == "smart-recently-added":
            name = "Recently Added"
            comment = "Latest 50 tracks indexed into library"
            cursor = _db.tracks.find({}, {"_id": 0}).sort("created_at", -1).limit(50)
            tracks = await cursor.to_list(50)
        elif smart_id == "smart-recently-played":
            name = "Recently Played"
            comment = f"Recently streamed tracks for {u}"
            pipeline = [
                {"$match": {"username": u}},
                {"$sort": {"timestamp": -1}},
                {"$group": {"_id": "$track_id", "last_ts": {"$first": "$timestamp"}}},
                {"$sort": {"last_ts": -1}},
                {"$limit": 50},
            ]
            recent_ids = [item["_id"] for item in await _db.playback_history.aggregate(pipeline).to_list(50) if item.get("_id")]
            if recent_ids:
                tracks = await MusicDB.get_tracks_by_ids(recent_ids)
            else:
                tracks = []
        elif smart_id == "smart-random-100":
            name = "Random 100"
            comment = "Dynamic randomized 100-track mix"
            pipeline = [{"$sample": {"size": 100}}, {"$project": {"_id": 0}}]
            tracks = await _db.tracks.aggregate(pipeline).to_list(100)
        else:
            return None

        total_duration = sum(t.get("duration", 0) for t in tracks)
        now = time.time()
        return {
            "id": smart_id,
            "name": name,
            "comment": comment,
            "owner": "system",
            "public": True,
            "song_count": len(tracks),
            "duration": total_duration,
            "cover_art": f"pl-{smart_id}",
            "created_at": now,
            "updated_at": now,
            "tracks": tracks,
        }

    # --- API Tokens & Per-User Quotas ---

    @staticmethod
    async def create_api_token(
        name: str,
        username: str = "admin",
        daily_limit_gb: float = 0.0,
        monthly_limit_gb: float = 0.0,
        expires_at: Optional[float] = None,
        is_admin: bool = False,
    ) -> Dict[str, Any]:
        import secrets
        token_str = secrets.token_hex(16)
        now = time.time()
        doc = {
            "token": token_str,
            "name": name.strip() or f"User-{token_str[:6]}",
            "username": username.lower().strip(),
            "daily_limit_gb": float(daily_limit_gb or 0.0),
            "monthly_limit_gb": float(monthly_limit_gb or 0.0),
            "expires_at": float(expires_at) if expires_at else None,
            "is_admin": bool(is_admin),
            "is_active": True,
            "created_at": now,
            "updated_at": now,
            "usage": {
                "daily_bytes": 0,
                "monthly_bytes": 0,
                "total_bytes": 0,
                "last_daily_reset": now,
                "last_monthly_reset": now,
            },
        }
        await _db.api_tokens.insert_one(doc)
        doc.pop("_id", None)
        return doc

    @staticmethod
    async def get_api_tokens() -> List[Dict[str, Any]]:
        cursor = _db.api_tokens.find({}, {"_id": 0}).sort("created_at", -1)
        return await cursor.to_list(200)

    @staticmethod
    async def get_api_token(token_str: str) -> Optional[Dict[str, Any]]:
        if not token_str:
            return None
        return await _db.api_tokens.find_one({"token": token_str.strip()}, {"_id": 0})

    @staticmethod
    async def delete_api_token(token_str: str) -> bool:
        res = await _db.api_tokens.delete_one({"token": token_str.strip()})
        return res.deleted_count > 0

    @staticmethod
    async def update_api_token(token_str: str, updates: Dict[str, Any]) -> bool:
        clean = {k: v for k, v in updates.items() if k not in ("_id", "token")}
        clean["updated_at"] = time.time()
        res = await _db.api_tokens.update_one({"token": token_str.strip()}, {"$set": clean})
        return res.matched_count > 0

    @staticmethod
    async def record_token_usage(token_str: str, bytes_streamed: int) -> None:
        if not token_str or bytes_streamed <= 0:
            return
        now = time.time()
        tok = await _db.api_tokens.find_one({"token": token_str})
        if not tok:
            return

        usage = tok.get("usage", {})
        last_daily = usage.get("last_daily_reset", 0)
        last_monthly = usage.get("last_monthly_reset", 0)

        # Check day reset (86400s)
        if now - last_daily > 86400:
            await _db.api_tokens.update_one(
                {"token": token_str},
                {"$set": {"usage.daily_bytes": 0, "usage.last_daily_reset": now}}
            )

        # Check month reset (30 days ~ 2592000s)
        if now - last_monthly > 2592000:
            await _db.api_tokens.update_one(
                {"token": token_str},
                {"$set": {"usage.monthly_bytes": 0, "usage.last_monthly_reset": now}}
            )

        # Atomic increment across daily, monthly, and total bandwidth counters
        await _db.api_tokens.update_one(
            {"token": token_str},
            {
                "$inc": {
                    "usage.daily_bytes": bytes_streamed,
                    "usage.monthly_bytes": bytes_streamed,
                    "usage.total_bytes": bytes_streamed,
                },
                "$set": {"last_active": now},
            }
        )

    @staticmethod
    async def verify_token_access(token_str: str) -> Dict[str, Any]:
        """Verify token validity, expiration, and daily/monthly quotas."""
        tok = await MusicDB.get_api_token(token_str)
        if not tok or not tok.get("is_active", True):
            return {"valid": False, "reason": "invalid_token"}

        if tok.get("is_admin"):
            return {"valid": True, "token": tok}

        now = time.time()
        if tok.get("expires_at") and now > tok["expires_at"]:
            return {"valid": False, "reason": "expired", "token": tok}

        usage = tok.get("usage", {})
        daily_limit = tok.get("daily_limit_gb", 0.0)
        if daily_limit > 0:
            daily_gb = usage.get("daily_bytes", 0) / (1024 ** 3)
            if daily_gb >= daily_limit:
                return {"valid": False, "reason": "daily_limit_exceeded", "token": tok}

        monthly_limit = tok.get("monthly_limit_gb", 0.0)
        if monthly_limit > 0:
            monthly_gb = usage.get("monthly_bytes", 0) / (1024 ** 3)
            if monthly_gb >= monthly_limit:
                return {"valid": False, "reason": "monthly_limit_exceeded", "token": tok}

        return {"valid": True, "token": tok}

    # --- Home Feed Aggregator ---

    @staticmethod
    async def get_home_feed() -> Dict[str, Any]:
        """Aggregate data for the modern homepage."""
        recently_added = await _db.tracks.find({}, {"_id": 0}).sort("created_at", -1).limit(12).to_list(12)
        top_albums = await _db.albums.find({}, {"_id": 0}).sort("created_at", -1).limit(8).to_list(8)
        for alb in top_albums:
            alb["song_count"] = len(alb.get("tracks", []))

        popular_artists = await _db.artists.find({}, {"_id": 0}).limit(8).to_list(8)
        for art in popular_artists:
            art["album_count"] = len(art.get("albums", []))

        top_tracks = await _db.tracks.find({"play_count": {"$gt": 0}}, {"_id": 0}).sort("play_count", -1).limit(10).to_list(10)
        if not top_tracks:
            top_tracks = await _db.tracks.find({}, {"_id": 0}).limit(10).to_list(10)

        flac_showcase = await _db.tracks.find(
            {"suffix": {"$regex": "^flac$", "$options": "i"}},
            {"_id": 0}
        ).sort("updated_at", -1).limit(10).to_list(10)

        stats = await MusicDB.get_stats()

        return {
            "recently_added": recently_added,
            "top_albums": top_albums,
            "popular_artists": popular_artists,
            "top_tracks": top_tracks,
            "flac_showcase": flac_showcase,
            "stats": stats,
        }

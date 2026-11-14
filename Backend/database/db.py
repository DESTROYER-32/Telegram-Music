import hashlib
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
        _client = AsyncIOMotorClient(Config.DATABASE_URL)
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

        LOGGER.info("Database initialized successfully.")


def make_id(text: str) -> str:
    """Generate a clean deterministic hash ID from a string."""
    return hashlib.md5(text.lower().strip().encode("utf-8")).hexdigest()[:16]


class MusicDB:
    @staticmethod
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
        await _db.albums.update_one(
            {"id": album_id},
            {
                "$setOnInsert": {
                    "id": album_id,
                    "title": album_name,
                    "artist_id": artist_id,
                    "artist_name": artist_name,
                    "year": data.get("year"),
                    "cover_file_id": data.get("cover_file_id"),
                    "created_at": time.time(),
                },
                "$addToSet": {"tracks": track_id},
            },
            upsert=True,
        )

        return track_id

    @staticmethod
    async def get_track(track_id: str) -> Optional[Dict[str, Any]]:
        return await _db.tracks.find_one({"id": track_id}, {"_id": 0})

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
            rgx = {"$regex": q, "$options": "i"}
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

        return {
            "artists": await artists_cursor.to_list(length=artist_limit),
            "albums": await albums_cursor.to_list(length=album_limit),
            "tracks": await tracks_cursor.to_list(length=song_limit),
        }

    @staticmethod
    async def get_stats() -> Dict[str, int]:
        return {
            "tracks": await _db.tracks.count_documents({}),
            "artists": await _db.artists.count_documents({}),
            "albums": await _db.albums.count_documents({}),
            "channels": await _db.channels.count_documents({}),
        }

    # --- Channels Management ---

    @staticmethod
    async def get_channels() -> List[Dict[str, Any]]:
        cursor = _db.channels.find({}, {"_id": 0}).sort("created_at", -1)
        channels = await cursor.to_list(length=100)
        # Compute track counts for each channel
        for ch in channels:
            ch["total_tracks"] = await _db.tracks.count_documents({"channel_id": ch["channel_id"]})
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
        res = await _db.channels.delete_one({"channel_id": cid})
        return res.deleted_count > 0

    # --- Settings Management ---

    @staticmethod
    async def get_settings() -> Dict[str, Any]:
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
        return doc

    @staticmethod
    async def update_settings(new_settings: Dict[str, Any]) -> Dict[str, Any]:
        clean = {k: v for k, v in new_settings.items() if k != "_id"}
        clean["updated_at"] = time.time()
        await _db.settings.update_one({"_id": "app_settings"}, {"$set": clean}, upsert=True)
        return await MusicDB.get_settings()

    # --- Playback Telemetry & History ---

    @staticmethod
    async def record_playback(session: Dict[str, Any]) -> None:
        """Record completed stream session into history and increment play counts."""
        now = time.time()
        track_id = session.get("track_id")
        history_doc = {
            "stream_id": session.get("stream_id"),
            "track_id": track_id,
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

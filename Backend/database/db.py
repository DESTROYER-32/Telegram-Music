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
        }

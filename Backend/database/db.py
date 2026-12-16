import asyncio
import hashlib
import inspect
import re
import secrets
import time
import uuid
import weakref
from typing import Any, Dict, List, Optional, Tuple
from bson.errors import InvalidId
from bson.objectid import ObjectId
from motor.motor_asyncio import AsyncIOMotorClient, AsyncIOMotorGridFSBucket
from pymongo.errors import DuplicateKeyError
from Backend.config import (
    Config,
    is_insecure_subsonic_password,
    normalize_admin_role,
)
from Backend.logger import LOGGER
from Backend.security import (
    decrypt_secret,
    encrypt_secret,
    hash_password,
    hash_token,
    password_needs_upgrade,
    verify_password,
)
from Backend.metadata.tags import clean_str
from Backend.metadata.dedupe import (
    canonical_song_id,
    dedupe_key,
    is_better_candidate,
    quality_info,
    variant_summary,
)

_client: Optional[AsyncIOMotorClient] = None
# Assigned in init_db(); kept as Any because motor collections are dynamically
# accessed (attributes such as .tracks/.settings are not covered by its stubs).
_db: Any = None
# Per-song locks prevent concurrent ingest workers from racing on is_best.
# WeakValueDictionary releases idle locks once no coroutine holds a reference.
_best_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()
_settings_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()


def _get_settings_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _settings_locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _settings_locks[loop] = lock
    return lock

# Set by init_db() so settings seeding can avoid persisting a weak env password
# before startup validation has had a chance to reject it.
_skip_weak_credential_seed = False

# Persisted scanner retry state is kept bounded: one document per
# (channel, message) and a TTL retention window for abandoned failures.
SCAN_FAILURE_RETENTION_SECONDS = 86400 * 7
SCAN_FAILURE_MAX_DUE = 500
# Permanent audit records skip TTL, so cap them explicitly per channel.
SCAN_FAILURE_MAX_PERMANENT = 5000
# Settlement ids are retried after ambiguous commits; keep only a recent tail.
TOKEN_SETTLEMENT_ID_MAX = 200

def _normalize_admin_role(value: Any) -> bool:
    """Coerce a persisted/admin-supplied role to a real bool, fail closed."""
    return normalize_admin_role(value)


def _normalized_admin_username(value: Any) -> str:
    """Normalise an effective/config username for the docless admin fallback."""
    return str(value or "").strip().lower()


async def init_db(*, skip_weak_credential_seed: bool = False):
    """Connect and initialise collections, seeding safe defaults.

    ``skip_weak_credential_seed`` lets startup defer validation of an insecure
    env password until after settings are loaded: the weak env values are not
    written to Mongo, so an operator can still supply strong stored settings.
    """
    global _client, _db, _skip_weak_credential_seed
    _skip_weak_credential_seed = bool(
        skip_weak_credential_seed
        and is_insecure_subsonic_password(Config.SUBSONIC_PASS)
    )
    if _client is not None:
        return
    try:
        LOGGER.info(f"Connecting to MongoDB at {Config.DATABASE_URL.split('@')[-1]}...")
        _client = AsyncIOMotorClient(Config.DATABASE_URL, serverSelectionTimeoutMS=5000)
        # Default database name if not specified in URI
        _db = _client.get_default_database("telegram_music")

        # Create indexes
        await _db.tracks.create_index([("channel_id", 1), ("message_id", 1)], unique=True)
        await _db.tracks.create_index([("canonical_id", 1)])
        await _db.tracks.create_index([("canonical_id", 1), ("quality_score", -1)])
        await _db.tracks.create_index([("is_best", 1)])
        await _db.tracks.create_index([("artist_id", 1)])
        await _db.tracks.create_index([("album_id", 1)])
        await _db.tracks.create_index([("title", "text"), ("artist_name", "text"), ("album_name", "text")])
        await _db.artists.create_index([("name", 1)], unique=True)
        await _db.albums.create_index([("title", 1), ("artist_id", 1)], unique=True)
        await _db.channels.create_index([("channel_id", 1)], unique=True)
        await _db.playback_history.create_index([("timestamp", -1)])
        await _db.playback_history.create_index([("track_id", 1)])
        await _db.playback_history.create_index([("username", 1), ("timestamp", -1)])
        await _db.tracks.create_index([("play_count", -1)])
        await _db.playlists.create_index([("id", 1)], unique=True)
        await _db.stars.create_index([("username", 1), ("item_id", 1), ("type", 1)], unique=True)
        await _db.tracks.create_index([("genre", 1)])
        await _db.users.create_index([("username", 1)], unique=True)
        # Legacy index was non-sparse, which blocked hashed personal tokens that
        # intentionally omit the raw ``token`` field.
        try:
            await _db.api_tokens.drop_index("token_1")
        except Exception:
            pass
        await _db.api_tokens.create_index([("token", 1)], unique=True, sparse=True)
        await _db.api_tokens.create_index([("id", 1)], unique=True, sparse=True)
        await _db.api_tokens.create_index([("token_hash", 1)], unique=True, sparse=True)
        await _db.sessions.create_index([("session_id", 1)], unique=True)
        await _db.sessions.create_index([("username", 1)])
        await _db.sessions.create_index([("expires_at", 1)], expireAfterSeconds=0)
        await _db.playback_history.create_index([("timestamp", 1)], expireAfterSeconds=86400 * 365)
        await _db.scan_state.create_index([("channel_id", 1)], unique=True)
        await _db.scan_failures.create_index(
            [("channel_id", 1), ("message_id", 1)], unique=True
        )
        await _db.scan_failures.create_index(
            [("expires_at", 1)], expireAfterSeconds=0
        )
        await _db.scan_failures.create_index(
            [("channel_id", 1), ("permanent_failure", 1), ("created_at", 1)]
        )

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
        await MusicDB.migrate_canonical_tracks()
        await MusicDB.migrate_auth_records()
        LOGGER.info("Database initialized successfully.")
    except Exception:
        # Do not leave a half-initialised client behind: a retry must rebuild
        # indexes and run migrations rather than skipping them.
        if _client is not None:
            _client.close()
        _client = None
        _db = None
        _skip_weak_credential_seed = False
        MusicDB._settings_cache = None
        raise


def make_id(text: str) -> str:
    """Generate a clean deterministic hash ID from a string."""
    return hashlib.md5(text.lower().strip().encode("utf-8")).hexdigest()[:16]


PROFILE_STREAM_QUALITY_MODES = ("auto", "balanced", "data-saver", "lossless")
PROFILE_PREFERENCE_DEFAULTS: Dict[str, Any] = {
    "streaming_quality": "auto",
    "replay_gain": True,
    "autoplay": True,
    "lyrics_default": "artwork",
    "volume": 1.0,
}
PROFILE_FORBIDDEN_FIELDS = frozenset({
    "_id", "user_id", "username", "password", "password_hash", "password_source",
    "password_changed_at", "subsonic_secret_enc", "email", "sessions", "tokens",
    "adminRole", "settingsRole", "downloadRole", "uploadRole", "playlistRole",
    "coverArtRole", "commentRole", "podcastRole", "streamRole", "jukeboxRole",
    "shareRole", "scrobblingEnabled", "created_at", "updated_at", "profile",
})

# Fields an administrator may change through the user-management endpoints.
# Everything else (hashes, encrypted secrets, identifiers, timestamps) is
# derived server-side and must never be accepted from a request body.
USER_MUTABLE_FIELDS = frozenset({
    "email", "display_name", "scrobblingEnabled", "adminRole", "settingsRole",
    "downloadRole", "uploadRole", "playlistRole", "coverArtRole", "commentRole",
    "podcastRole", "streamRole", "jukeboxRole", "shareRole",
})

# Settings that the admin UI is allowed to persist. Values are validated by
# the caller where they have semantic constraints.
SETTINGS_MUTABLE_FIELDS = frozenset({
    "subsonic_user", "subsonic_pass", "multi_tokens", "streaming_chunk_size_kb",
    "prefetch_chunks", "max_bitrate", "auto_scan", "scan_interval",
    "dedupe_enabled", "theme", "language", "public_playlists",
})


class MusicDB:
    _settings_cache: Optional[Dict[str, Any]] = None

    @classmethod
    def get_cached_setting(cls, key: str, default: Any = None) -> Any:
        if cls._settings_cache and key in cls._settings_cache:
            val = cls._settings_cache[key]
            if val is not None and val != "":
                return val
        return default

    @classmethod
    def get_auth_master_secret(cls) -> str:
        """Stable server-side key used to encrypt Subsonic token secrets."""
        return str(
            cls.get_cached_setting("auth_secret", "")
            or Config.SESSION_SECRET
        )

    @classmethod
    def encrypt_subsonic_secret(cls, password: str) -> str:
        return encrypt_secret(password, cls.get_auth_master_secret())
    @staticmethod
    def _quality_rank(doc: Dict[str, Any]) -> Tuple[int, float, str]:
        return (
            int(doc.get("quality_score") or 0),
            float(doc.get("updated_at") or doc.get("created_at") or 0),
            str(doc.get("id") or ""),
        )

    @staticmethod
    def _dedupe_docs(docs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Collapse source variants by canonical song, keeping the best quality."""
        grouped: Dict[str, Dict[str, Any]] = {}
        variants: Dict[str, List[Dict[str, Any]]] = {}
        order: List[str] = []
        for doc in docs:
            key = dedupe_key(doc) or f"_id_{id(doc)}"
            variants.setdefault(key, []).append(variant_summary(doc))
            if key not in grouped:
                order.append(key)
                grouped[key] = doc
            elif MusicDB._quality_rank(doc) > MusicDB._quality_rank(grouped[key]):
                grouped[key] = doc

        result: List[Dict[str, Any]] = []
        for key in order:
            item = dict(grouped[key])
            item["variants"] = sorted(
                variants.get(key, []),
                key=lambda variant: int(variant.get("quality_score") or 0),
                reverse=True,
            )
            result.append(item)
        return result

    @staticmethod
    async def _best_docs_for(docs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Upgrade resolved IDs to the current best variant of each song."""
        deduped = MusicDB._dedupe_docs(docs)
        canonical_ids = list({
            dedupe_key(doc)
            for doc in deduped
            if dedupe_key(doc)
        })
        if not canonical_ids:
            return deduped
        best_cursor = _db.tracks.find(
            {"canonical_id": {"$in": canonical_ids}, "is_best": True},
            {"_id": 0},
        )
        # Do not truncate: duplicate is_best flags (possible during concurrent
        # ingest) must not silently drop an entire canonical id from the map.
        best_docs = await best_cursor.to_list(length=None)
        best_map: Dict[str, Dict[str, Any]] = {}
        for doc in best_docs:
            key = dedupe_key(doc)
            if not key:
                continue
            current = best_map.get(key)
            if current is None or MusicDB._quality_rank(doc) > MusicDB._quality_rank(current):
                best_map[key] = doc
        return [best_map.get(dedupe_key(doc), doc) for doc in deduped]

    @staticmethod
    async def _unique_track_count(match: Optional[Dict[str, Any]] = None) -> int:
        pipeline: List[Dict[str, Any]] = []
        if match:
            pipeline.append({"$match": match})
        pipeline.extend([
            {"$group": {"_id": {"$ifNull": ["$canonical_id", "$id"]}}},
            {"$count": "count"},
        ])
        result = await _db.tracks.aggregate(pipeline).to_list(1)
        return int(result[0]["count"]) if result else 0

    @staticmethod
    async def _unique_album_counts(album_ids: Optional[List[str]] = None) -> Dict[str, int]:
        pipeline: List[Dict[str, Any]] = []
        if album_ids:
            pipeline.append({"$match": {"album_id": {"$in": album_ids}}})
        pipeline.extend([
            {"$group": {"_id": {
                "album_id": "$album_id",
                "song": {"$ifNull": ["$canonical_id", "$id"]},
            }}},
            {"$group": {"_id": "$_id.album_id", "count": {"$sum": 1}}},
        ])
        result = await _db.tracks.aggregate(pipeline).to_list(2000)
        return {item["_id"]: int(item["count"]) for item in result if item.get("_id")}

    @staticmethod
    async def refresh_canonical_best(canonical_id: str) -> Optional[Dict[str, Any]]:
        """Recalculate the best quality source for one canonical song."""
        if not canonical_id:
            return None
        # Serialise refreshes for the same song: concurrent ingest workers must
        # not interleave read-then-write cycles and leave conflicting flags.
        lock = _best_locks.get(canonical_id)
        if lock is None:
            lock = asyncio.Lock()
            _best_locks[canonical_id] = lock
        async with lock:
            cursor = _db.tracks.find(
                {"canonical_id": canonical_id},
                {"_id": 0, "id": 1, "quality_score": 1, "updated_at": 1,
                 "created_at": 1, "is_best": 1, "variant_count": 1},
            )
            docs = await cursor.to_list(length=1000)
            if not docs:
                return None
            best = docs[0]
            for doc in docs[1:]:
                if is_better_candidate(doc, best):
                    best = doc
            variant_count = len(docs)
            changed = [
                doc for doc in docs
                if bool(doc.get("is_best")) != (doc["id"] == best["id"])
                or int(doc.get("variant_count") or 0) != variant_count
            ]
            if changed:
                await asyncio.gather(*[
                    _db.tracks.update_one(
                        {"id": doc["id"]},
                        {"$set": {
                            "is_best": doc["id"] == best["id"],
                            "variant_count": variant_count,
                        }},
                    )
                    for doc in changed
                ])
            return best

    @staticmethod
    async def migrate_canonical_tracks() -> None:
        """Backfill canonical identity/quality fields for existing libraries."""
        settings = await _db.settings.find_one({"_id": "app_settings"}) or {}
        if int(settings.get("dedupe_schema_version") or 0) >= 1:
            return

        now = time.time()
        cursor = _db.tracks.find({}, {"_id": 0})
        docs = await cursor.to_list(length=None)
        for doc in docs:
            info = quality_info(doc)
            update = {"$set": dict(info)}
            if not doc.get("created_at"):
                update["$set"]["created_at"] = doc.get("updated_at") or now
            await _db.tracks.update_one({"id": doc["id"]}, update)

        canonical_ids = await _db.tracks.distinct("canonical_id")
        for canonical_id in [cid for cid in canonical_ids if cid]:
            await MusicDB.refresh_canonical_best(canonical_id)

        await _db.settings.update_one(
            {"_id": "app_settings"},
            {"$set": {"dedupe_schema_version": 1}},
            upsert=True,
        )
        LOGGER.info(f"Canonical dedupe metadata ready for {len(canonical_ids)} songs.")

    @staticmethod
    async def upsert_track(data: Dict[str, Any]) -> str:
        """
        Upsert a track and automatically maintain Artist and Album records.
        Source variants stay in MongoDB; only the best quality is surfaced.
        """
        raw_title = clean_str(data.get("title") or "")
        raw_artist = clean_str(data.get("artist_name") or "")
        title = raw_title or "Unknown Title"
        artist_name = raw_artist or "Unknown Artist"
        album_name = clean_str(data.get("album_name") or "") or "Singles"

        artist_id = make_id(artist_name.lower())
        album_key = album_name.strip().lower()
        if album_key in {"singles", "unknown album", "unknown", ""}:
            album_name = "Singles"
            album_id = make_id(f"{artist_name.lower()}::__singles__")
        else:
            album_id = make_id(f"{artist_name.lower()}::{album_name.lower()}")
        track_id = make_id(f"{data['channel_id']}_{data['message_id']}")

        data["id"] = track_id
        data["title"] = title
        data["artist_id"] = artist_id
        data["artist_name"] = artist_name
        data["album_id"] = album_id
        data["album_name"] = album_name
        data["updated_at"] = time.time()
        data.setdefault(
            "canonical_id",
            canonical_song_id(raw_title, raw_artist, data.get("duration"), data.get("file_name")),
        )
        data.update(quality_info(data))

        # 1. Upsert Track
        track_update: Dict[str, Any] = {"$set": data}
        if "created_at" not in data:
            track_update["$setOnInsert"] = {"created_at": data["updated_at"]}
        await _db.tracks.update_one(
            {"channel_id": data["channel_id"], "message_id": data["message_id"]},
            track_update,
            upsert=True,
        )
        await MusicDB.refresh_canonical_best(data["canonical_id"])

        # 2. Upsert Artist
        try:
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
        except DuplicateKeyError:
            await _db.artists.update_one(
                {"name": artist_name},
                {"$addToSet": {"albums": album_id}},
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

        try:
            await _db.albums.update_one(
                {"id": album_id},
                album_update_op,
                upsert=True,
            )
        except DuplicateKeyError:
            retry_op: Dict[str, Any] = {"$addToSet": {"tracks": track_id}}
            if album_set:
                retry_op["$set"] = album_set
            await _db.albums.update_one(
                {"title": album_name, "artist_id": artist_id},
                retry_op,
            )

        return track_id

    @staticmethod
    async def get_track(track_id: str) -> Optional[Dict[str, Any]]:
        if _db is None:
            return None
        return await _db.tracks.find_one({"id": track_id}, {"_id": 0})

    @staticmethod
    async def get_tracks(limit: int = 500, offset: int = 0) -> List[Dict[str, Any]]:
        offset = max(0, int(offset or 0))
        limit = max(1, int(limit or 500))
        scan_limit = min(max(limit * 5 + offset, 100), 10000)
        cursor = _db.tracks.find({}, {"_id": 0}).sort("updated_at", -1).skip(offset).limit(scan_limit)
        docs = await cursor.to_list(length=scan_limit)
        return MusicDB._dedupe_docs(docs)[:limit]

    @staticmethod
    async def get_last_modified() -> int:
        doc = await _db.tracks.find_one({}, {"updated_at": 1, "_id": 0}, sort=[("updated_at", -1)])
        if doc and doc.get("updated_at") is not None:
            return int(float(doc["updated_at"]) * 1000)
        return int(time.time() * 1000)

    @staticmethod
    async def get_tracks_by_album(album_id: str) -> List[Dict[str, Any]]:
        cursor = _db.tracks.find({"album_id": album_id}, {"_id": 0}).sort("track_number", 1).limit(2000)
        docs = await cursor.to_list(length=2000)
        return MusicDB._dedupe_docs(docs)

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
        if albums:
            counts = await MusicDB._unique_album_counts([alb["id"] for alb in albums])
            for alb in albums:
                alb["song_count"] = counts.get(alb["id"], 0)
        return albums

    @staticmethod
    async def get_album(album_id: str) -> Optional[Dict[str, Any]]:
        album = await _db.albums.find_one({"id": album_id}, {"_id": 0})
        if album:
            counts = await MusicDB._unique_album_counts([album_id])
            album["song_count"] = counts.get(album_id, 0)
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

        artist_offset = max(0, int(artist_offset or 0))
        album_offset = max(0, int(album_offset or 0))
        song_offset = max(0, int(song_offset or 0))
        artist_limit = max(1, int(artist_limit or 500))
        album_limit = max(1, int(album_limit or 500))
        song_limit = max(1, int(song_limit or 500))

        artists_cursor = _db.artists.find(art_q, {"_id": 0}).skip(artist_offset).limit(artist_limit)
        albums_cursor = _db.albums.find(alb_q, {"_id": 0}).skip(album_offset).limit(album_limit)
        song_scan = min(max(song_limit * 5 + song_offset, 100), 10000)
        tracks_cursor = _db.tracks.find(trk_q, {"_id": 0}).sort("updated_at", -1).skip(song_offset).limit(song_scan)

        artists, albums, track_docs = await asyncio.gather(
            artists_cursor.to_list(length=artist_limit),
            albums_cursor.to_list(length=album_limit),
            tracks_cursor.to_list(length=song_scan),
        )
        tracks = MusicDB._dedupe_docs(track_docs)[:song_limit]

        return {
            "artists": artists,
            "albums": albums,
            "tracks": tracks,
        }

    @staticmethod
    async def get_stats() -> Dict[str, int]:
        tracks_count, artists_count, albums_count, channels_count = await asyncio.gather(
            MusicDB._unique_track_count(),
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
            {"$group": {"_id": {
                "channel_id": "$channel_id",
                "song": {"$ifNull": ["$canonical_id", "$id"]},
            }}},
            {"$group": {"_id": "$_id.channel_id", "total": {"$sum": 1}}},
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
        tracks = await _db.tracks.find(
            {"channel_id": cid},
            {"id": 1, "album_id": 1, "artist_id": 1, "canonical_id": 1},
        ).to_list(length=None)
        track_ids = [t["id"] for t in tracks if t.get("id")]
        album_ids = list({t["album_id"] for t in tracks if t.get("album_id")})
        artist_ids = list({t["artist_id"] for t in tracks if t.get("artist_id")})
        canonical_ids = list({t["canonical_id"] for t in tracks if t.get("canonical_id")})

        if track_ids:
            # Delete tracks
            await _db.tracks.delete_many({"channel_id": cid})
            await _db.playback_history.delete_many({"track_id": {"$in": track_ids}})
            await _db.playlists.update_many({}, {"$pull": {"tracks": {"$in": track_ids}}})
            # Remove tracks from albums
            deleted_album_ids = []
            for alb_id in album_ids:
                await _db.albums.update_one({"id": alb_id}, {"$pull": {"tracks": {"$in": track_ids}}})
                # Check if album is now empty
                alb_doc = await _db.albums.find_one({"id": alb_id}, {"tracks": 1})
                if alb_doc and not alb_doc.get("tracks"):
                    await _db.albums.delete_one({"id": alb_id})
                    deleted_album_ids.append(alb_id)
            if deleted_album_ids:
                await _db.artists.update_many(
                    {"id": {"$in": artist_ids}},
                    {"$pull": {"albums": {"$in": deleted_album_ids}}},
                )

            # Prune empty artists
            for art_id in artist_ids:
                art_doc = await _db.artists.find_one({"id": art_id}, {"albums": 1})
                if art_doc and not art_doc.get("albums"):
                    await _db.artists.delete_one({"id": art_id})

            for canon_id in canonical_ids:
                await MusicDB.refresh_canonical_best(canon_id)

        await _db.scan_state.delete_many({"channel_id": cid})
        await MusicDB.clear_scan_failures(cid, include_permanent=True)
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
            removed_ids = await _db.tracks.distinct("id", {"channel_id": cid})
            res_tracks = await _db.tracks.delete_many({"channel_id": cid})
            if removed_ids:
                # Only remove history/playlist entries for tracks that belonged
                # to this channel, not the whole library.
                await _db.playback_history.delete_many({"track_id": {"$in": removed_ids}})
                await _db.playlists.update_many(
                    {}, {"$pull": {"tracks": {"$in": removed_ids}}}
                )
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
            # Permanent audit records are part of a full reindex: leaving them
            # behind would permanently skip messages that are about to be
            # scanned again.
            await MusicDB.clear_scan_failures(cid, include_permanent=True)

            # Check if any tracks remain globally
            remaining = await _db.tracks.count_documents({})
            if remaining == 0:
                res_alb = await _db.albums.delete_many({})
                res_art = await _db.artists.delete_many({})
                deleted_albums = res_alb.deleted_count
                deleted_artists = res_art.deleted_count
            else:
                if removed_ids:
                    await _db.albums.update_many(
                        {"tracks": {"$in": removed_ids}},
                        {"$pull": {"tracks": {"$in": removed_ids}}},
                    )
                # Remove orphan albums and pull them from surviving artists
                active_albums = await _db.tracks.distinct("album_id")
                orphan_album_ids = await _db.albums.distinct("id", {"id": {"$nin": active_albums}})
                res_alb = await _db.albums.delete_many({"id": {"$nin": active_albums}})
                if orphan_album_ids:
                    await _db.artists.update_many(
                        {"albums": {"$in": orphan_album_ids}},
                        {"$pull": {"albums": {"$in": orphan_album_ids}}},
                    )
                active_artists = await _db.tracks.distinct("artist_id")
                res_art = await _db.artists.delete_many({"id": {"$nin": active_artists}})
                deleted_albums = res_alb.deleted_count
                deleted_artists = res_art.deleted_count
                surviving_canonicals = await _db.tracks.distinct("canonical_id")
                for canon_id in surviving_canonicals:
                    if canon_id:
                        await MusicDB.refresh_canonical_best(canon_id)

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
        await MusicDB.clear_scan_failures(include_permanent=True)
        await _db.playlists.update_many({}, {"$set": {"tracks": [], "song_count": 0, "duration": 0}})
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

    # --- Persisted scanner retries ---

    @staticmethod
    async def record_scan_failure(
        channel_id: int, message_id: int, attempts: int, next_retry_at: float
    ) -> None:
        """Persist one retry state per scanned message, replacing older attempts.

        Backoff is chosen by the caller; this layer only stores the next retry
        time. ``expires_at`` gives the collection a TTL so abandoned failures
        cannot accumulate forever. Permanent audit records are the exception:
        a conditional pipeline keeps their TTL unset and their marker intact.
        """
        if _db is None:
            return
        cid = int(channel_id)
        mid = int(message_id)
        try:
            count = max(0, int(attempts))
        except (TypeError, ValueError):
            count = 0
        now = time.time()
        try:
            retry_at = float(next_retry_at)
        except (TypeError, ValueError):
            retry_at = now
        expires_at = max(retry_at, now) + SCAN_FAILURE_RETENTION_SECONDS
        await _db.scan_failures.update_one(
            {"channel_id": cid, "message_id": mid},
            [{
                "$set": {
                    "channel_id": cid,
                    "message_id": mid,
                    "attempts": count,
                    "next_retry_at": retry_at,
                    # $$REMOVE keeps permanent records out of the TTL index;
                    # the marker itself is never touched by a retry.
                    "expires_at": {
                        "$cond": [
                            {"$ifNull": ["$permanent_failure", False]},
                            "$$REMOVE",
                            expires_at,
                        ]
                    },
                    "updated_at": now,
                    "created_at": {"$ifNull": ["$created_at", now]},
                }
            }],
            upsert=True,
        )

    @staticmethod
    async def get_due_scan_failures(
        channel_id: int, now: float, max_attempts: int = 3
    ) -> List[Dict[str, Any]]:
        """Return due failures oldest-first, each with its attempt count.

        Records are only eligible once their backoff has elapsed, before their
        retention expiry, and while they still have retry budget left. Callers
        use ``attempts`` to seed their budget instead of restarting at zero.
        """
        if _db is None:
            return []
        try:
            now_ts = float(now)
        except (TypeError, ValueError):
            now_ts = time.time()
        try:
            attempt_limit = int(max_attempts)
        except (TypeError, ValueError):
            attempt_limit = 3
        cursor = _db.scan_failures.find(
            {
                "channel_id": int(channel_id),
                "next_retry_at": {"$lte": now_ts},
                "expires_at": {"$gt": now_ts},
                "permanent_failure": {"$ne": True},
                # Legacy rows were stored with only id/timestamp fields and
                # therefore have no ``attempts`` to compare against the limit.
                "$or": [
                    {"attempts": {"$lt": attempt_limit}},
                    {"attempts": {"$exists": False}},
                ],
            },
            {
                "_id": 0,
                "message_id": 1,
                "attempts": 1,
                "next_retry_at": 1,
                "expires_at": 1,
                "permanent_failure": 1,
            },
        )
        cursor.sort("next_retry_at", 1)
        cursor.limit(SCAN_FAILURE_MAX_DUE)
        docs = await cursor.to_list(SCAN_FAILURE_MAX_DUE)
        due: List[Dict[str, Any]] = []
        for doc in docs:
            if doc.get("permanent_failure"):
                continue
            message_id = doc.get("message_id")
            if message_id is None:
                continue
            # The query already applies these bounds; re-checking them here
            # keeps callers safe if a stale or hand-built record slips through.
            # Both fields must be projected or these checks silently do nothing.
            retry_at = doc.get("next_retry_at")
            if retry_at is not None:
                try:
                    if float(retry_at) > now_ts:
                        continue
                except (TypeError, ValueError):
                    continue
            expires_at = doc.get("expires_at")
            if expires_at is not None:
                try:
                    if float(expires_at) <= now_ts:
                        continue
                except (TypeError, ValueError):
                    continue
            try:
                attempts = max(0, int(doc.get("attempts") or 0))
            except (TypeError, ValueError):
                attempts = 0
            if attempts >= attempt_limit:
                continue
            try:
                mid = int(message_id)
            except (TypeError, ValueError):
                # One corrupt legacy row must not abort the whole retry batch.
                continue
            due.append({"message_id": mid, "attempts": attempts})
        return due

    @staticmethod
    async def get_permanent_scan_failures(channel_id: int) -> List[int]:
        """Return permanently failed message IDs, oldest-first and bounded.

        Called on every scanner start, so a single corrupt legacy row must not
        abort the whole batch. The collection query stays bounded as well.
        """
        if _db is None:
            return []
        try:
            cid = int(channel_id)
        except (TypeError, ValueError):
            return []
        cursor = _db.scan_failures.find(
            {"channel_id": cid, "permanent_failure": True},
            {"_id": 0, "message_id": 1, "permanent_failure": 1},
        )
        cursor.sort("created_at", 1)
        cursor.limit(SCAN_FAILURE_MAX_PERMANENT)
        docs = await cursor.to_list(SCAN_FAILURE_MAX_PERMANENT)
        ids: List[int] = []
        for doc in docs:
            if not doc.get("permanent_failure"):
                continue
            try:
                ids.append(int(doc["message_id"]))
            except (KeyError, TypeError, ValueError):
                # One malformed legacy row cannot skip the remaining messages.
                continue
        return ids

    @staticmethod
    async def _prune_permanent_scan_failures(channel_id: int) -> None:
        """Keep permanent audit records bounded, deleting the oldest first."""
        if _db is None:
            return
        try:
            cid = int(channel_id)
        except (TypeError, ValueError):
            return
        count = await _db.scan_failures.count_documents(
            {"channel_id": cid, "permanent_failure": True}
        )
        try:
            excess = int(count) - SCAN_FAILURE_MAX_PERMANENT
        except (TypeError, ValueError):
            return
        if excess <= 0:
            return
        cursor = _db.scan_failures.find(
            {"channel_id": cid, "permanent_failure": True}, {"_id": 1}
        )
        cursor.sort("created_at", 1)
        cursor.limit(excess)
        old_docs = await cursor.to_list(excess)
        old_ids = [doc["_id"] for doc in old_docs if doc.get("_id") is not None]
        if old_ids:
            await _db.scan_failures.delete_many({"_id": {"$in": old_ids}})

    @staticmethod
    async def clear_scan_failure(channel_id: int, message_id: int) -> None:
        """Remove retry state after a message was ingested successfully."""
        if _db is None:
            return
        await _db.scan_failures.delete_one(
            {"channel_id": int(channel_id), "message_id": int(message_id)}
        )

    @staticmethod
    async def mark_scan_failure_permanent(channel_id: int, message_id: int) -> None:
        """Retain a failure record permanently instead of letting TTL evict it.

        The TTL field is removed so the audit record survives, and the marker
        keeps it out of ``get_due_scan_failures()`` even though its backoff and
        expiry timestamps may still look due.
        """
        if _db is None:
            return
        now = time.time()
        cid = int(channel_id)
        await _db.scan_failures.update_one(
            {"channel_id": cid, "message_id": int(message_id)},
            {
                "$set": {"permanent_failure": True, "updated_at": now},
                "$unset": {"expires_at": ""},
            },
        )
        await MusicDB._prune_permanent_scan_failures(cid)

    @staticmethod
    async def clear_scan_failures(
        channel_id: Optional[int] = None, include_permanent: bool = True
    ) -> int:
        """Delete persisted scan failures and return the number removed.

        ``include_permanent=True`` is the default and is required by a full
        clear/reindex: permanent audit records must not survive to skip the
        messages that are about to be indexed again. Passing
        ``include_permanent=False`` clears only transient retry state.
        """
        if _db is None:
            return 0
        query: Dict[str, Any] = {}
        if channel_id is not None:
            try:
                query["channel_id"] = int(channel_id)
            except (TypeError, ValueError):
                return 0
        if not include_permanent:
            query["permanent_failure"] = {"$ne": True}
        result = _db.scan_failures.delete_many(query)
        # Motor returns an awaitable; lightweight in-process doubles may return
        # the result directly. Both shapes are handled without losing the count.
        if inspect.isawaitable(result):
            result = await result
        return int(getattr(result, "deleted_count", 0) or 0)

    # --- Settings Management ---

    @classmethod
    async def get_settings(cls) -> Dict[str, Any]:
        if cls._settings_cache is not None:
            return cls._settings_cache
        async with _get_settings_lock():
            if cls._settings_cache is not None:
                return cls._settings_cache
            doc = await _db.settings.find_one({"_id": "app_settings"}, {"_id": 0})
            if not doc:
                # Startup may call init_db(skip_weak_credential_seed=True) before
                # validating env credentials. Never persist those placeholders;
                # all unrelated defaults are still seeded normally.
                credential_defaults: Dict[str, Any] = {}
                if not _skip_weak_credential_seed:
                    credential_defaults = {
                        "subsonic_user": Config.SUBSONIC_USER,
                        "subsonic_pass": Config.SUBSONIC_PASS,
                    }
                doc = {
                    "multi_tokens": [],
                    **credential_defaults,
                    "base_url": Config.BASE_URL,
                    "streaming_chunk_size_kb": 512,
                    "prefetch_chunks": 4,
                }
                try:
                    await _db.settings.update_one({"_id": "app_settings"}, {"$set": doc}, upsert=True)
                except DuplicateKeyError:
                    pass
                stored_seed = await _db.settings.find_one({"_id": "app_settings"}, {"_id": 0})
                if stored_seed:
                    doc = stored_seed
            if not doc.get("auth_secret"):
                candidate = secrets.token_hex(32)
                # Only write when no usable secret exists yet; concurrent callers
                # cannot overwrite each other's key or cache a losing value.
                res = await _db.settings.update_one(
                    {
                        "_id": "app_settings",
                        "$or": [
                            {"auth_secret": {"$exists": False}},
                            {"auth_secret": ""},
                        ],
                    },
                    {"$set": {"auth_secret": candidate}},
                    upsert=False,
                )
                if not getattr(res, "modified_count", 0) and not getattr(res, "matched_count", 0):
                    stored = await _db.settings.find_one({"_id": "app_settings"}, {"_id": 0})
                    doc["auth_secret"] = (stored or {}).get("auth_secret") or candidate
                else:
                    doc["auth_secret"] = candidate
            cls._settings_cache = doc
            return doc

    @classmethod
    async def update_settings(cls, new_settings: Dict[str, Any]) -> Dict[str, Any]:
        # Only known, validated settings may be persisted; otherwise an admin
        # request could overwrite internal fields such as auth_secret.
        clean = {k: v for k, v in new_settings.items() if k in SETTINGS_MUTABLE_FIELDS}
        for key in ("streaming_chunk_size_kb", "prefetch_chunks", "max_bitrate", "scan_interval"):
            if key not in clean:
                continue
            try:
                clean[key] = int(float(clean[key]))
            except (TypeError, ValueError):
                clean.pop(key, None)
        if "multi_tokens" in clean:
            raw = clean["multi_tokens"]
            if isinstance(raw, str):
                raw = [line.strip() for line in raw.splitlines()]
            clean["multi_tokens"] = [str(t).strip() for t in raw if str(t).strip()][:32]
        clean["updated_at"] = time.time()
        async with _get_settings_lock():
            await _db.settings.update_one({"_id": "app_settings"}, {"$set": clean}, upsert=True)
            doc = await _db.settings.find_one({"_id": "app_settings"}, {"_id": 0})
            if doc is not None:
                cls._settings_cache = doc
            return doc

    # --- Playback Telemetry & History ---

    @staticmethod
    async def record_playback(session: Dict[str, Any]) -> None:
        """Record completed stream session into history and increment play counts."""
        now = time.time()
        track_id = session.get("track_id")
        username = (session.get("username") or "anonymous").lower().strip()
        bytes_streamed = int(session.get("bytes_streamed") or 0)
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
            "bytes_streamed": bytes_streamed,
            "duration": int(session.get("duration") or 0),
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
                    "$inc": {"play_count": 1, "bytes_served": bytes_streamed},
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
        """Aggregate telemetry stats: today streams, total bandwidth, top tracks/artists."""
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

        # Top 5 tracks by play_count (one canonical song per entry)
        top_tracks_cursor = _db.tracks.find(
            {"play_count": {"$gt": 0}},
            {"_id": 0, "id": 1, "canonical_id": 1, "title": 1, "artist_name": 1, "album_name": 1, "suffix": 1, "play_count": 1}
        ).sort("play_count", -1).limit(25)
        top_tracks = MusicDB._dedupe_docs(await top_tracks_cursor.to_list(25))[:5]

        # Top 5 artists by deduplicated play_count
        top_artists_pipeline = [
            {"$match": {"play_count": {"$gt": 0}}},
            {"$group": {
                "_id": {
                    "artist": "$artist_name",
                    "song": {"$ifNull": ["$canonical_id", "$id"]},
                },
                "plays": {"$max": "$play_count"},
            }},
            {"$group": {
                "_id": "$_id.artist",
                "total_plays": {"$sum": "$plays"},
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

    @staticmethod
    async def get_user_wrap(username: str, period: str = "30d") -> Dict[str, Any]:
        """Per-user listening recap (Wrap) for a time window."""
        u = (username or "admin").lower().strip() or "admin"
        since = MusicDB._period_since(period)
        match: Dict[str, Any] = {"username": u}
        if since is not None:
            match["timestamp"] = {"$gte": since}

        cursor = _db.playback_history.find(
            match,
            {"_id": 0, "track_id": 1, "title": 1, "artist_name": 1, "album_name": 1, "duration": 1, "timestamp": 1},
        ).sort("timestamp", -1).limit(10000)
        rows = await cursor.to_list(10000)
        total_plays = len(rows)
        total_seconds = sum(int(r.get("duration") or 0) for r in rows)
        unique_tracks = len({r.get("track_id") for r in rows if r.get("track_id")})
        unique_artists = len({(r.get("artist_name") or "").strip().lower() for r in rows if (r.get("artist_name") or "").strip()})

        track_counts: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            tid = r.get("track_id")
            if not tid:
                continue
            e = track_counts.setdefault(
                tid,
                {
                    "track_id": tid,
                    "title": r.get("title") or "Unknown",
                    "artist_name": r.get("artist_name") or "Unknown",
                    "album_name": r.get("album_name") or "",
                    "plays": 0,
                    "seconds": 0,
                },
            )
            e["plays"] += 1
            e["seconds"] += int(r.get("duration") or 0)
        top_tracks = sorted(track_counts.values(), key=lambda x: (x["plays"], x["seconds"]), reverse=True)[:10]

        artist_counts: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            name = (r.get("artist_name") or "Unknown").strip() or "Unknown"
            key = name.lower()
            e = artist_counts.setdefault(key, {"name": name, "plays": 0, "seconds": 0})
            e["plays"] += 1
            e["seconds"] += int(r.get("duration") or 0)
        top_artists = sorted(artist_counts.values(), key=lambda x: (x["plays"], x["seconds"]), reverse=True)[:10]

        album_counts: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            name = (r.get("album_name") or "Singles").strip() or "Singles"
            key = name.lower()
            e = album_counts.setdefault(key, {"name": name, "artist_name": r.get("artist_name") or "", "plays": 0})
            e["plays"] += 1
        top_albums = sorted(album_counts.values(), key=lambda x: x["plays"], reverse=True)[:10]

        by_day: Dict[str, int] = {}
        for r in rows:
            ts = r.get("timestamp")
            if not ts:
                continue
            try:
                from datetime import datetime, timezone
                day = datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%d")
            except Exception:
                continue
            by_day[day] = by_day.get(day, 0) + 1
        daily = [{"day": k, "plays": by_day[k]} for k in sorted(by_day.keys())][-90:]

        first = rows[-1] if rows else None
        last = rows[0] if rows else None
        return {
            "username": u,
            "period": (period or "30d").lower().strip(),
            "period_label": MusicDB._period_label(period),
            "total_plays": total_plays,
            "total_minutes": round(total_seconds / 60, 1),
            "total_hours": round(total_seconds / 3600, 2),
            "unique_tracks": unique_tracks,
            "unique_artists": unique_artists,
            "top_tracks": top_tracks,
            "top_artists": top_artists,
            "top_albums": top_albums,
            "daily": daily,
            "first_play": {"title": first.get("title"), "artist_name": first.get("artist_name"), "timestamp": first.get("timestamp")} if first else None,
            "latest_play": {"title": last.get("title"), "artist_name": last.get("artist_name"), "timestamp": last.get("timestamp")} if last else None,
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
        song_ids = list(song_ids or [])
        owner = (owner or "admin").lower().strip() or "admin"
        playlist_id = make_id(f"{owner}_{name}_{time.time()}")
        now = time.time()

        duration = 0
        if song_ids:
            tracks = await _db.tracks.find({"id": {"$in": song_ids}}).to_list(len(song_ids))
            dur_map = {t["id"]: int(t.get("duration") or 0) for t in tracks if t.get("id")}
            duration = sum(dur_map.get(tid, 0) for tid in song_ids)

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
    def _playlist_query(playlist_id: str, owner: Optional[str] = None) -> Dict[str, Any]:
        """Build the shared query used by web and Subsonic playlist access.

        ``owner=None`` is the admin/unfiltered form. Supplying an owner limits
        the result to that owner's playlists or any public playlist.
        """
        query: Dict[str, Any] = {"id": playlist_id}
        if owner is not None:
            clean_owner = owner.lower().strip()
            query["$or"] = [{"owner": clean_owner}, {"public": True}]
        return query

    @staticmethod
    async def get_playlists(owner: Optional[str] = None) -> List[Dict[str, Any]]:
        query: Dict[str, Any] = {}
        if owner:
            query = {"$or": [{"owner": owner.lower().strip()}, {"public": True}]}
        cursor = _db.playlists.find(query, {"_id": 0}).sort("updated_at", -1)
        return await cursor.to_list(500)

    @staticmethod
    async def get_playlist(
        playlist_id: str, owner: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        return await _db.playlists.find_one(
            MusicDB._playlist_query(playlist_id, owner), {"_id": 0}
        )

    @staticmethod
    async def update_playlist(
        playlist_id: str,
        name: Optional[str] = None,
        comment: Optional[str] = None,
        public: Optional[bool] = None,
        song_ids_to_add: Optional[List[str]] = None,
        song_indices_to_remove: Optional[List[int]] = None,
        *,
        owner: Optional[str] = None,
        replace_tracks: bool = False,
    ) -> bool:
        query = MusicDB._playlist_query(playlist_id, owner)
        pl = await _db.playlists.find_one(query)
        if not pl:
            return False

        tracks = [] if replace_tracks else list(pl.get("tracks", []))

        # Removal indices are relative to the stored list, so apply them before
        # appending new songs (otherwise the indices shift onto added tracks).
        if song_indices_to_remove:
            unique_indices = sorted({int(idx) for idx in song_indices_to_remove}, reverse=True)
            for idx in unique_indices:
                if 0 <= idx < len(tracks):
                    tracks.pop(idx)

        if song_ids_to_add:
            tracks.extend(song_ids_to_add)

        duration = 0
        if tracks:
            track_docs = await _db.tracks.find({"id": {"$in": tracks}}).to_list(len(tracks))
            dur_map = {t["id"]: int(t.get("duration") or 0) for t in track_docs if t.get("id")}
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

        await _db.playlists.update_one(query, {"$set": updates})
        return True

    @staticmethod
    async def delete_playlist(
        playlist_id: str, *, owner: Optional[str] = None
    ) -> bool:
        res = await _db.playlists.delete_one(
            MusicDB._playlist_query(playlist_id, owner)
        )
        return res.deleted_count > 0

    @staticmethod
    async def get_tracks_by_ids(track_ids: List[str]) -> List[Dict[str, Any]]:
        if not track_ids:
            return []
        cursor = _db.tracks.find({"id": {"$in": track_ids}}, {"_id": 0})
        docs = await cursor.to_list(len(track_ids))
        return await MusicDB._best_docs_for(docs)

    @staticmethod
    async def resolve_track_ids(track_ids: List[str]) -> Dict[str, Dict[str, Any]]:
        """Map legacy/source IDs to the best variant of their canonical song."""
        if not track_ids:
            return {}
        cursor = _db.tracks.find(
            {"id": {"$in": track_ids}},
            {"_id": 0, "id": 1, "canonical_id": 1},
        )
        source_docs = await cursor.to_list(len(track_ids))
        canonical_by_id = {doc["id"]: dedupe_key(doc) for doc in source_docs}
        best_docs = await MusicDB._best_docs_for(source_docs)
        best_by_canonical = {dedupe_key(doc): doc for doc in best_docs}
        resolved: Dict[str, Dict[str, Any]] = {}
        for source_id in track_ids:
            if source_id not in canonical_by_id:
                continue
            best = best_by_canonical.get(canonical_by_id[source_id])
            if best is not None:
                resolved[source_id] = best
        return resolved

    # --- Stars ---

    @staticmethod
    async def star_items(
        username: str,
        song_ids: Optional[List[str]] = None,
        album_ids: Optional[List[str]] = None,
        artist_ids: Optional[List[str]] = None,
    ) -> None:
        u = (username or "admin").lower().strip() or "admin"
        now = time.time()
        ops = []
        for sid in (song_ids or []):
            if sid and isinstance(sid, str):
                ops.append(_db.stars.update_one(
                    {"username": u, "item_id": sid, "type": "song"},
                    {"$set": {"starred_at": now}},
                    upsert=True,
                ))
        for aid in (album_ids or []):
            if aid and isinstance(aid, str):
                ops.append(_db.stars.update_one(
                    {"username": u, "item_id": aid, "type": "album"},
                    {"$set": {"starred_at": now}},
                    upsert=True,
                ))
        for arid in (artist_ids or []):
            if arid and isinstance(arid, str):
                ops.append(_db.stars.update_one(
                    {"username": u, "item_id": arid, "type": "artist"},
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
        u = (username or "admin").lower().strip() or "admin"
        ops = []
        for sid in (song_ids or []):
            if sid and isinstance(sid, str):
                ops.append(_db.stars.delete_one({"username": u, "item_id": sid, "type": "song"}))
        for aid in (album_ids or []):
            if aid and isinstance(aid, str):
                ops.append(_db.stars.delete_one({"username": u, "item_id": aid, "type": "album"}))
        for arid in (artist_ids or []):
            if arid and isinstance(arid, str):
                ops.append(_db.stars.delete_one({"username": u, "item_id": arid, "type": "artist"}))
        if ops:
            await asyncio.gather(*ops)

    @staticmethod
    async def get_starred(username: str) -> Dict[str, List[Dict[str, Any]]]:
        u = (username or "admin").lower().strip() or "admin"
        stars = await _db.stars.find({"username": u}, {"_id": 0}).to_list(1000)
        song_ids = [s["item_id"] for s in stars if s["type"] == "song"]
        album_ids = [s["item_id"] for s in stars if s["type"] == "album"]
        artist_ids = [s["item_id"] for s in stars if s["type"] == "artist"]
        star_map = {s["item_id"]: s.get("starred_at", 0) for s in stars}

        songs = []
        if song_ids:
            starred_source_cursor = _db.tracks.find(
                {"id": {"$in": song_ids}},
                {"_id": 0, "id": 1, "canonical_id": 1},
            )
            starred_sources = await starred_source_cursor.to_list(len(song_ids))
            canonical_by_id = {doc["id"]: dedupe_key(doc) for doc in starred_sources}
            canonical_stars: Dict[str, float] = {}
            for song_id in song_ids:
                key = canonical_by_id.get(song_id, song_id)
                canonical_stars[key] = max(canonical_stars.get(key, 0), star_map.get(song_id, 0))
            songs = await MusicDB.get_tracks_by_ids(song_ids)
            for s in songs:
                s["starred"] = canonical_stars.get(dedupe_key(s), 0)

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
        pipeline.append({"$sample": {"size": min(size * 5, 1000)}})
        pipeline.append({"$project": {"_id": 0}})

        docs = await _db.tracks.aggregate(pipeline).to_list(min(size * 5, 1000))
        return MusicDB._dedupe_docs(docs)[:size]

    @staticmethod
    async def get_songs_by_genre(genre: str, count: int = 10, offset: int = 0) -> List[Dict[str, Any]]:
        count = min(max(1, int(count or 10)), 500)
        offset = max(0, int(offset or 0))
        query = {"genre": {"$regex": f"^{re.escape(genre)}$", "$options": "i"}}
        scan = min(count * 5 + offset, 2500)
        cursor = _db.tracks.find(query, {"_id": 0}).skip(offset).limit(scan)
        docs = await cursor.to_list(scan)
        return MusicDB._dedupe_docs(docs)[:count]

    @staticmethod
    async def get_top_songs(artist_name: str, count: int = 50) -> List[Dict[str, Any]]:
        count = min(max(1, count), 500)
        query = {"artist_name": {"$regex": f"^{re.escape(artist_name)}$", "$options": "i"}}
        cursor = _db.tracks.find(query, {"_id": 0}).sort("play_count", -1).limit(count * 5)
        docs = await cursor.to_list(count * 5)
        return MusicDB._dedupe_docs(docs)[:count]

    @staticmethod
    async def get_genres() -> List[Dict[str, Any]]:
        pipeline = [
            {"$match": {"genre": {"$exists": True, "$ne": "", "$nin": [None, "Unknown"]}}},
            {"$group": {
                "_id": "$genre",
                # Count unique songs, not every quality variant of a song.
                "songs": {"$addToSet": {"$ifNull": ["$canonical_id", "$id"]}},
                "albums": {"$addToSet": "$album_id"},
            }},
            {"$project": {
                "name": "$_id",
                "songCount": {"$size": "$songs"},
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
        size = min(max(1, int(size or 500)), 500)
        offset = max(0, int(offset or 0))
        u = (username or "admin").lower().strip() or "admin"
        list_type = list_type.lower() if list_type else "newest"

        if list_type == "starred":
            stars = await _db.stars.find({"username": u, "type": "album"}, {"_id": 0}).to_list(1000)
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
    async def migrate_auth_records() -> None:
        """Backfill stable IDs and recoverable Subsonic token secrets."""
        if _db is None:
            return
        async for doc in _db.users.find({"user_id": {"$exists": False}}, {"username": 1}):
            await _db.users.update_one(
                {"_id": doc["_id"]},
                {"$set": {"user_id": str(uuid.uuid4())}},
            )

        # Accounts hashed before encrypted token secrets were introduced cannot
        # support salted Subsonic auth until their password is known again.
        # The configured server password is the one safe candidate we have.
        known_password = str(
            MusicDB.get_cached_setting("subsonic_pass", Config.SUBSONIC_PASS) or ""
        )
        missing_secret = {
            "password_hash": {"$exists": True, "$ne": ""},
            "$or": [
                {"subsonic_secret_enc": {"$exists": False}},
                {"subsonic_secret_enc": ""},
            ],
        }
        if known_password:
            async for doc in _db.users.find(missing_secret, {"username": 1, "password_hash": 1}):
                if verify_password(known_password, str(doc.get("password_hash") or "")):
                    await _db.users.update_one(
                        {"_id": doc["_id"]},
                        {"$set": {"subsonic_secret_enc": MusicDB.encrypt_subsonic_secret(known_password)}},
                    )

        async for doc in _db.api_tokens.find({"id": {"$exists": False}}, {"_id": 1}):
            await _db.api_tokens.update_one(
                {"_id": doc["_id"]},
                {"$set": {"id": str(uuid.uuid4())}},
            )

    @staticmethod
    async def create_user(user_data: Dict[str, Any]) -> str:
        username = user_data["username"].lower().strip()
        now = time.time()
        password = str(user_data.get("password") or "")
        doc = {
            "user_id": str(uuid.uuid4()),
            "username": username,
            "password_hash": hash_password(password) if password else "",
            "subsonic_secret_enc": MusicDB.encrypt_subsonic_secret(password) if password else "",
            "password_source": "db",
            "password_changed_at": now if password else 0,
            "email": user_data.get("email", f"{username}@local"),
            "scrobblingEnabled": bool(user_data.get("scrobblingEnabled", True)),
            "adminRole": _normalize_admin_role(user_data.get("adminRole", False)),
            "settingsRole": _normalize_admin_role(user_data.get("settingsRole", False)),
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
        # Never overwrite an existing account: re-adding a username must not
        # reset its password, rotate its user_id or change its roles.
        res = await _db.users.update_one(
            {"username": username},
            {"$setOnInsert": doc},
            upsert=True,
        )
        if not getattr(res, "upserted_id", None):
            raise ValueError(f"User '{username}' already exists")
        return username

    @staticmethod
    async def ensure_local_user_document(
        username: str, fields: Dict[str, Any]
    ) -> bool:
        """Ensure a minimal local user document exists for ``username``.

        Used when an environment-only administrator is demoted: creating a
        document with an explicit non-admin role removes the env-admin shortcut
        without inventing a password. Every field is applied with
        ``$setOnInsert``, so an existing password/hash (and any concurrent
        credential update) can never be overwritten. Credential fields supplied
        by the caller are discarded even on insert.
        """
        if _db is None:
            return False
        u = (username or "").lower().strip()
        if not u:
            return False
        now = time.time()
        doc: Dict[str, Any] = {
            "username": u,
            "email": f"{u}@local",
            "adminRole": False,
            "settingsRole": False,
            "streamRole": True,
            "created_at": now,
            "updated_at": now,
        }
        forbidden = {
            "_id", "username", "user_id", "password", "password_hash",
            "password_source", "password_changed_at", "subsonic_secret_enc",
            "created_at",
        }
        for key, value in (fields or {}).items():
            if key in forbidden:
                continue
            if key in ("owner", "username"):
                value = str(value or "").lower().strip()
            elif key in ("adminRole", "settingsRole"):
                value = _normalize_admin_role(value)
            doc[key] = value
        res = await _db.users.update_one(
            {"username": u}, {"$setOnInsert": doc}, upsert=True
        )
        return bool(
            getattr(res, "upserted_id", None) or getattr(res, "matched_count", 0)
        )

    @staticmethod
    async def authenticate_user(username: str, password: str) -> Tuple[Optional[Dict[str, Any]], bool]:
        """Return (user document, needs_password_upgrade) for valid credentials."""
        doc = await MusicDB.get_user(username)
        if not doc or not password:
            return None, False

        stored_hash = str(doc.get("password_hash") or "")
        if stored_hash:
            if verify_password(password, stored_hash):
                # Weak/legacy PBKDF2 parameters are rehashed on successful
                # sign-in, just like plaintext legacy passwords.
                return doc, password_needs_upgrade(stored_hash)
            return None, False

        legacy = str(doc.get("password") or "")
        if legacy and verify_password(password, legacy):
            return doc, True
        return None, False

    @staticmethod
    async def migrate_user_password(username: str, password: str) -> None:
        """Replace a legacy plaintext password with a PBKDF2 hash."""
        if not password:
            return
        await _db.users.update_one(
            {"username": username.lower().strip()},
            {
                "$set": {
                    "password_hash": hash_password(password),
                    "subsonic_secret_enc": MusicDB.encrypt_subsonic_secret(password),
                    "password_source": "db",
                    "password_changed_at": time.time(),
                    "updated_at": time.time(),
                },
                "$unset": {"password": ""},
            },
        )

    @staticmethod
    async def set_user_password(
        username: str,
        password: str,
        *,
        is_admin: bool = False,
        create_if_missing: bool = False,
    ) -> None:
        """Set a local password, creating a minimal user document if needed."""
        u = (username or "").lower().strip()
        if not u or not password:
            raise ValueError("A username and password are required")
        now = time.time()
        await _db.users.update_one(
            {"username": u},
            {
                "$set": {
                    "password_hash": hash_password(password),
                    "subsonic_secret_enc": MusicDB.encrypt_subsonic_secret(password),
                    "password_source": "db",
                    "password_changed_at": now,
                    "updated_at": now,
                },
                "$setOnInsert": {
                    "user_id": str(uuid.uuid4()),
                    "username": u,
                    "display_name": u,
                    "created_at": now,
                    "email": f"{u}@local",
                    "streamRole": True,
                    "adminRole": bool(is_admin),
                    "settingsRole": bool(is_admin),
                },
                "$unset": {"password": ""},
            },
            upsert=True if create_if_missing else False,
        )

    @staticmethod
    async def update_user(username: str, updates: Dict[str, Any]) -> bool:
        if _db is None:
            return False
        clean = {k: v for k, v in updates.items() if k in USER_MUTABLE_FIELDS}
        # Roles supplied by a JSON/form payload may be "false"/"0"/None etc.
        # Normalise them server-side so a truthy string can never grant privilege
        # and the literal string "false" is never persisted as a role.
        for role_field in (
            "adminRole", "settingsRole", "scrobblingEnabled", "downloadRole",
            "uploadRole", "playlistRole", "coverArtRole", "commentRole",
            "podcastRole", "streamRole", "jukeboxRole", "shareRole",
        ):
            if role_field in clean:
                clean[role_field] = _normalize_admin_role(clean[role_field])
        # Password is deliberately not in USER_MUTABLE_FIELDS: the raw value must
        # never be copied verbatim into the user document. Read it from the
        # original payload and derive the stored fields server-side instead.
        password = updates.get("password")
        unset: Dict[str, Any] = {}
        if password is not None and str(password):
            password_text = str(password)
            clean["password_hash"] = hash_password(password_text)
            clean["subsonic_secret_enc"] = MusicDB.encrypt_subsonic_secret(password_text)
            clean["password_source"] = "db"
            clean["password_changed_at"] = time.time()
            unset["password"] = ""
        clean["updated_at"] = time.time()
        res = await _db.users.update_one(
            {"username": username.lower().strip()},
            {"$set": clean, **({"$unset": unset} if unset else {})},
        )
        return res.matched_count > 0

    @staticmethod
    async def delete_user(username: str) -> bool:
        u = username.lower().strip()
        res = await _db.users.delete_one({"username": u})
        if res.deleted_count:
            await _db.sessions.delete_many({"username": u})
            # Legacy token documents can hold mixed-case or padded owners. Use
            # the same anchored, case-insensitive match as token revocation so
            # deleting "bob" also purges a token owned by " Bob ".
            if u:
                await _db.api_tokens.delete_many({
                    "username": {"$regex": rf"^\s*{re.escape(u)}\s*$", "$options": "i"},
                })
            # Remove user-owned data as well; leaving it behind is a privacy
            # issue and can resurface in another account's views.
            await _db.stars.delete_many({"username": u})
            await _db.playlists.delete_many({"owner": u})
            await _db.playback_history.delete_many({"username": u})
            await _db.user_playback.delete_many({"username": u})
            try:
                bucket = MusicDB._avatar_bucket()
                cursor = bucket.find({
                    "$or": [
                        {"metadata.username": u},
                        {"filename": {"$regex": rf"^avatar-{re.escape(u)}-\d+$"}},
                    ]
                })
                async for grid_file in cursor:
                    await bucket.delete(grid_file._id)
            except Exception as exc:
                LOGGER.debug("Could not remove avatars for %s: %s", u, exc)
        return res.deleted_count > 0

    # --- Browser Sessions ---

    @staticmethod
    async def create_session(
        username: str,
        *,
        is_admin: bool = False,
        auth_method: str = "password",
        ip: str = "",
        user_agent: str = "",
        auth_token: str = "",
    ) -> Dict[str, Any]:
        now = time.time()
        doc = {
            "session_id": str(uuid.uuid4()),
            "username": (username or "guest").lower().strip(),
            "is_admin": bool(is_admin),
            "auth_method": auth_method,
            "ip": ip or "",
            "user_agent": (user_agent or "")[:400],
            # Retained server-side so token logins can be revalidated against
            # the token document (expiry, quotas, revocation) on each request.
            "auth_token": auth_token or "",
            "created_at": now,
            "last_seen": now,
            # Mirror SessionMiddleware's max_age so server-side sessions expire too.
            "expires_at": now + 86400 * 30,
        }
        await _db.sessions.insert_one(doc)
        doc.pop("_id", None)
        return doc

    @staticmethod
    async def get_session(session_id: str) -> Optional[Dict[str, Any]]:
        if not session_id:
            return None
        return await _db.sessions.find_one({"session_id": session_id}, {"_id": 0})

    @staticmethod
    async def is_session_valid(
        session_id: str,
        username: str,
        *,
        touch: bool = True,
        expected_admin: Optional[bool] = None,
        admin_username: Optional[str] = None,
    ) -> bool:
        # Fail closed: an uninitialised database must never authorise a session.
        if _db is None or not session_id:
            return False
        doc = await MusicDB.get_session(session_id)
        clean_username = (username or "").lower().strip()
        if not doc or doc.get("username") != clean_username:
            return False
        now = time.time()
        # Legacy sessions predate expires_at; fall back to created_at + 30 days.
        expires_at = float(
            doc.get("expires_at") or (float(doc.get("created_at") or 0) + 86400 * 30)
        )
        if expires_at and now > expires_at:
            return False
        if expected_admin:
            # A signed cookie (and the server-side session) may still claim
            # admin after the account was demoted. Re-check the database so a
            # demotion cannot be bypassed with an old session.
            if not bool(doc.get("is_admin", False)):
                return False
            user = await MusicDB.get_user(clean_username)
            # Callers that resolved the effective (possibly Mongo-backed) admin
            # can pass it explicitly; otherwise the configured env name is used.
            # Both are normalised before comparison.
            admin_name = (
                _normalized_admin_username(admin_username)
                if admin_username is not None
                else _normalized_admin_username(Config.SUBSONIC_USER)
            )
            if user is not None and "adminRole" in user:
                # An explicit local role is authoritative. Legacy string roles
                # are coerced, so a stored "false" cannot grant admin.
                if not _normalize_admin_role(user.get("adminRole")):
                    return False
            elif not admin_name or clean_username != admin_name:
                # No local override (no document, or a profile-only document):
                # only the effective/config admin may keep admin. A docless
                # non-env account must never be granted admin.
                return False
        if touch and now - float(doc.get("last_seen") or 0) > 60:
            await MusicDB.touch_session(session_id, username)
        return True

    @staticmethod
    async def touch_session(session_id: str, username: str) -> None:
        if not session_id or _db is None:
            return
        now = time.time()
        await _db.sessions.update_one(
            {"session_id": session_id, "username": username.lower().strip()},
            {"$set": {"last_seen": now}},
        )

    @staticmethod
    async def delete_session(session_id: str) -> bool:
        if not session_id or _db is None:
            return False
        res = await _db.sessions.delete_one({"session_id": session_id})
        return res.deleted_count > 0

    @staticmethod
    async def delete_user_sessions(username: str, *, except_session_id: str = "") -> int:
        if _db is None:
            return 0
        query: Dict[str, Any] = {"username": (username or "").lower().strip()}
        if except_session_id:
            query["session_id"] = {"$ne": except_session_id}
        res = await _db.sessions.delete_many(query)
        return int(res.deleted_count)

    @staticmethod
    async def list_user_sessions(username: str) -> List[Dict[str, Any]]:
        if _db is None:
            return []
        cursor = _db.sessions.find(
            {"username": (username or "").lower().strip()},
            # Raw token secrets are retained server-side for revalidation but
            # must never be returned by the profile sessions endpoint.
            {"_id": 0, "auth_token": 0},
        )
        cursor.sort("last_seen", -1)
        return await cursor.to_list(100)

    # --- User Profiles (web account preferences, avatars, identity) ---

    @staticmethod
    def _avatar_bucket() -> AsyncIOMotorGridFSBucket:
        if _db is None:
            raise RuntimeError("Database is not initialized")
        return AsyncIOMotorGridFSBucket(_db, bucket_name="user_avatars")

    @staticmethod
    async def _delete_avatar_file(file_id: Optional[str]) -> None:
        if not file_id:
            return
        try:
            oid = ObjectId(str(file_id))
        except (InvalidId, TypeError, ValueError):
            return
        try:
            await MusicDB._avatar_bucket().delete(oid)
        except Exception as exc:
            LOGGER.debug(f"Could not remove old avatar {file_id}: {exc}")

    @staticmethod
    async def get_user_profile(username: str) -> Dict[str, Any]:
        u = (username or "guest").lower().strip() or "guest"
        doc = await _db.users.find_one({"username": u}, {"_id": 0}) or {}

        # Backfill a stable identity for accounts created before profiles existed.
        if doc and not doc.get("user_id"):
            user_id = str(uuid.uuid4())
            await _db.users.update_one({"username": u}, {"$set": {"user_id": user_id}})
            doc["user_id"] = user_id

        profile_doc = doc.get("profile") or {}
        prefs_doc = doc.get("preferences") or {}
        prefs: Dict[str, Any] = {}
        for key, default in PROFILE_PREFERENCE_DEFAULTS.items():
            value = prefs_doc.get(key, default)
            if key == "streaming_quality" and value not in PROFILE_STREAM_QUALITY_MODES:
                value = default
            elif key == "replay_gain" or key == "autoplay":
                value = bool(value)
            elif key == "lyrics_default" and value not in ("artwork", "lyrics"):
                value = default
            elif key == "volume":
                try:
                    value = max(0.0, min(1.0, float(value)))
                except (TypeError, ValueError):
                    value = default
            prefs[key] = value

        avatar_id = str(profile_doc.get("avatar_file_id") or "")
        avatar_ts = float(profile_doc.get("avatar_updated_at") or 0)
        created_at = float(doc.get("created_at") or time.time())

        return {
            "user_id": str(doc.get("user_id") or ""),
            "username": u,
            "display_name": str(doc.get("display_name") or u),
            "bio": str(profile_doc.get("bio") or ""),
            "has_avatar": bool(avatar_id),
            "avatar_file_id": avatar_id,
            "avatar_updated_at": avatar_ts,
            "avatar_url": f"/api/profile/avatar?v={avatar_id}" if avatar_id else "",
            "created_at": created_at,
            "preferences": prefs,
        }

    @staticmethod
    async def update_user_profile(username: str, data: Dict[str, Any]) -> Dict[str, Any]:
        u = (username or "guest").lower().strip() or "guest"
        unexpected = PROFILE_FORBIDDEN_FIELDS.intersection(data.keys())
        if unexpected:
            raise ValueError(f"Profile fields cannot be updated: {', '.join(sorted(unexpected))}")

        now = time.time()
        changes: Dict[str, Any] = {}
        if "display_name" in data:
            name = str(data.get("display_name") or "").strip()[:60]
            changes["display_name"] = name or u
        if "bio" in data:
            changes["profile.bio"] = str(data.get("bio") or "").strip()[:280]

        raw_prefs = data.get("preferences")
        if raw_prefs is not None:
            if not isinstance(raw_prefs, dict):
                raise ValueError("preferences must be an object")
            for key, default in PROFILE_PREFERENCE_DEFAULTS.items():
                if key not in raw_prefs:
                    continue
                value = raw_prefs[key]
                if key == "streaming_quality":
                    value = value if value in PROFILE_STREAM_QUALITY_MODES else default
                elif key == "replay_gain" or key == "autoplay":
                    value = bool(value)
                elif key == "lyrics_default":
                    value = value if value in ("artwork", "lyrics") else default
                elif key == "volume":
                    try:
                        value = max(0.0, min(1.0, float(value)))
                    except (TypeError, ValueError):
                        value = default
                changes[f"preferences.{key}"] = value

        if not changes:
            return await MusicDB.get_user_profile(u)

        changes["updated_at"] = now
        await _db.users.update_one(
            {"username": u},
            {
                "$set": changes,
                "$setOnInsert": {
                    "user_id": str(uuid.uuid4()),
                    "username": u,
                    "created_at": now,
                },
            },
            upsert=True,
        )
        return await MusicDB.get_user_profile(u)

    @staticmethod
    async def save_user_avatar(username: str, content: bytes, content_type: str = "image/png") -> Dict[str, Any]:
        u = (username or "guest").lower().strip() or "guest"
        previous = await MusicDB.get_user_profile(u)
        now = time.time()
        file_id = await MusicDB._avatar_bucket().upload_from_stream(
            f"avatar-{u}-{int(now)}",
            content,
            metadata={
                "username": u,
                "kind": "profile_avatar",
                "content_type": content_type,
                "uploaded_at": now,
            },
        )
        await _db.users.update_one(
            {"username": u},
            {
                "$set": {
                    "profile.avatar_file_id": str(file_id),
                    "profile.avatar_content_type": content_type,
                    "profile.avatar_updated_at": now,
                    "updated_at": now,
                },
                "$setOnInsert": {
                    "user_id": str(uuid.uuid4()),
                    "username": u,
                    "created_at": now,
                },
            },
            upsert=True,
        )
        if previous.get("avatar_file_id") and previous["avatar_file_id"] != str(file_id):
            await MusicDB._delete_avatar_file(previous["avatar_file_id"])
        return await MusicDB.get_user_profile(u)

    @staticmethod
    async def delete_user_avatar(username: str) -> Dict[str, Any]:
        u = (username or "guest").lower().strip() or "guest"
        previous = await MusicDB.get_user_profile(u)
        now = time.time()
        await _db.users.update_one(
            {"username": u},
            {
                "$set": {
                    "profile.avatar_updated_at": now,
                    "updated_at": now,
                },
                "$unset": {
                    "profile.avatar_file_id": "",
                    "profile.avatar_content_type": "",
                },
                "$setOnInsert": {
                    "user_id": str(uuid.uuid4()),
                    "username": u,
                    "created_at": now,
                },
            },
            upsert=True,
        )
        await MusicDB._delete_avatar_file(previous.get("avatar_file_id"))
        return await MusicDB.get_user_profile(u)

    @staticmethod
    async def get_user_avatar(username: str) -> Optional[Dict[str, Any]]:
        u = (username or "guest").lower().strip() or "guest"
        profile = await MusicDB.get_user_profile(u)
        file_id = profile.get("avatar_file_id")
        if not file_id:
            return None
        try:
            oid = ObjectId(str(file_id))
        except (InvalidId, TypeError, ValueError):
            return None
        bucket = MusicDB._avatar_bucket()
        files = await bucket.find({"_id": oid}).to_list(1)
        if not files:
            return None
        grid_out = files[0]
        stream = await bucket.open_download_stream(oid)
        content: bytes = await stream.read()
        raw_meta = getattr(grid_out, "metadata", None)
        if not isinstance(raw_meta, dict) and isinstance(grid_out, dict):
            raw_meta = grid_out.get("metadata")
        metadata = raw_meta if isinstance(raw_meta, dict) else {}
        return {
            "content": content,
            "content_type": str(metadata.get("content_type") or profile.get("avatar_content_type") or "image/png"),
            "updated_at": profile.get("avatar_updated_at") or 0,
        }

    # --- Smart Playlists ---

    @staticmethod
    def _period_since(period: str) -> Optional[float]:
        now = time.time()
        p = (period or "all").lower().strip()
        if p in ("all", "alltime", "all-time"):
            return None
        if p in ("7d", "7days", "week"):
            return now - 7 * 86400
        if p in ("30d", "30days", "month"):
            return now - 30 * 86400
        if p in ("90d", "90days", "3months"):
            return now - 90 * 86400
        if p in ("year", "1y", "365d", "this-year"):
            return now - 365 * 86400
        if p in ("today", "1d"):
            return now - 86400
        # explicit year like "2026"
        if p.isdigit() and len(p) == 4:
            try:
                from datetime import datetime, timezone
                dt = datetime(int(p), 1, 1, tzinfo=timezone.utc)
                return dt.timestamp()
            except Exception:
                return None
        return None

    @staticmethod
    def _period_label(period: str) -> str:
        labels = {
            "all": "All Time", "alltime": "All Time", "all-time": "All Time",
            "7d": "Last 7 Days", "7days": "Last 7 Days", "week": "Last 7 Days",
            "30d": "Last 30 Days", "30days": "Last 30 Days", "month": "Last 30 Days",
            "90d": "Last 90 Days", "90days": "Last 90 Days", "3months": "Last 90 Days",
            "year": "Last Year", "1y": "Last Year", "365d": "Last Year", "this-year": "This Year",
            "today": "Today", "1d": "Today",
        }
        p = (period or "all").lower().strip()
        if p in labels:
            return labels[p]
        if p.isdigit() and len(p) == 4:
            return p
        return "All Time"

    @staticmethod
    async def _tracks_by_play_history(username: str, since: Optional[float], limit: int = 50) -> List[Dict[str, Any]]:
        u = (username or "admin").lower().strip()
        match: Dict[str, Any] = {"username": u, "track_id": {"$nin": [None, ""]}}
        if since is not None:
            match["timestamp"] = {"$gte": since}
        pipeline = [
            {"$match": match},
            {"$group": {"_id": "$track_id", "plays": {"$sum": 1}, "last_ts": {"$max": "$timestamp"}}},
            {"$sort": {"plays": -1, "last_ts": -1}},
            {"$limit": limit},
        ]
        rows = await _db.playback_history.aggregate(pipeline).to_list(limit)
        ids = [r["_id"] for r in rows if r.get("_id")]
        if not ids:
            return []
        tracks = await MusicDB.get_tracks_by_ids(ids)
        by_id = {t["id"]: t for t in tracks}
        plays = {r["_id"]: r.get("plays", 0) for r in rows}
        ordered = []
        for tid in ids:
            t = by_id.get(tid)
            if t:
                t = dict(t)
                t["recent_play_count"] = plays.get(tid, 0)
                ordered.append(t)
        return ordered

    @staticmethod
    async def get_smart_playlist(smart_id: str, username: str = "admin") -> Optional[Dict[str, Any]]:
        tracks = []
        name = ""
        comment = ""
        u = (username or "admin").lower().strip()

        if smart_id == "smart-top-played":
            name = "Top 50 Most Played"
            comment = "Most streamed tracks across the library"
            cursor = _db.tracks.find({"play_count": {"$gt": 0}}, {"_id": 0}).sort("play_count", -1).limit(250)
            tracks = MusicDB._dedupe_docs(await cursor.to_list(250))[:50]
        elif smart_id == "smart-recently-added":
            name = "Recently Added"
            comment = "Latest 50 songs added to library"
            cursor = _db.tracks.find({}, {"_id": 0}).sort("created_at", -1).limit(250)
            tracks = MusicDB._dedupe_docs(await cursor.to_list(250))[:50]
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
                resolved = await MusicDB.resolve_track_ids(recent_ids)
                seen_canon: set[str] = set()
                tracks = []
                for tid in recent_ids:
                    tr = resolved.get(tid)
                    if not tr:
                        continue
                    key = dedupe_key(tr) or tr.get("id", "")
                    if key in seen_canon:
                        continue
                    seen_canon.add(key)
                    tracks.append(tr)
            else:
                tracks = []
        elif smart_id == "smart-random-100":
            name = "Random 100"
            comment = "Dynamic randomized 100-track mix"
            pipeline = [{"$sample": {"size": 500}}, {"$project": {"_id": 0}}]
            tracks = MusicDB._dedupe_docs(await _db.tracks.aggregate(pipeline).to_list(500))[:100]
        elif smart_id == "smart-on-repeat":
            name = "On Repeat"
            comment = "Your most played tracks in the last 30 days"
            tracks = await MusicDB._tracks_by_play_history(u, MusicDB._period_since("30d"), limit=50)
            if not tracks:
                cursor = _db.tracks.find({"play_count": {"$gt": 0}}, {"_id": 0}).sort("play_count", -1).limit(250)
                tracks = MusicDB._dedupe_docs(await cursor.to_list(250))[:50]
        elif smart_id == "smart-your-top":
            name = "Your Top Songs"
            comment = "Your all-time most played tracks"
            tracks = await MusicDB._tracks_by_play_history(u, None, limit=50)
            if not tracks:
                cursor = _db.tracks.find({"play_count": {"$gt": 0}}, {"_id": 0}).sort("play_count", -1).limit(250)
                tracks = MusicDB._dedupe_docs(await cursor.to_list(250))[:50]
        elif smart_id == "smart-never-played":
            name = "Never Played"
            comment = "Tracks you haven't streamed yet"
            played_pipeline = [
                {"$match": {"username": u, "track_id": {"$nin": [None, ""]}}},
                {"$group": {"_id": "$track_id"}},
            ]
            played = await _db.playback_history.aggregate(played_pipeline).to_list(5000)
            played_ids = [r["_id"] for r in played if r.get("_id")]
            q: Dict[str, Any] = {}
            if played_ids:
                q["id"] = {"$nin": played_ids}
            cursor = _db.tracks.find(q, {"_id": 0}).sort("created_at", -1).limit(300)
            tracks = MusicDB._dedupe_docs(await cursor.to_list(300))[:50]
        elif smart_id == "smart-new-this-week":
            name = "New This Week"
            comment = "Tracks added in the last 7 days"
            since = time.time() - 7 * 86400
            cursor = _db.tracks.find({"created_at": {"$gte": since}}, {"_id": 0}).sort("created_at", -1).limit(300)
            tracks = MusicDB._dedupe_docs(await cursor.to_list(300))[:100]
        elif smart_id == "smart-throwback":
            name = "Throwback Mix"
            comment = "A random mix from your older library"
            cutoff = time.time() - 30 * 86400
            pipeline = [
                {"$match": {"created_at": {"$lt": cutoff}}},
                {"$sample": {"size": 300}},
                {"$project": {"_id": 0}},
            ]
            tracks = MusicDB._dedupe_docs(await _db.tracks.aggregate(pipeline).to_list(300))[:100]
            if not tracks:
                pipeline = [{"$sample": {"size": 200}}, {"$project": {"_id": 0}}]
                tracks = MusicDB._dedupe_docs(await _db.tracks.aggregate(pipeline).to_list(200))[:50]
        elif smart_id.startswith("smart-genre-"):
            genre = smart_id[len("smart-genre-"):].replace("-", " ").strip()
            if not genre:
                return None
            name = f"{genre.title()} Mix"
            comment = f"Tracks in {genre}"
            tracks = await MusicDB.get_songs_by_genre(genre, count=100, offset=0)
        else:
            return None

        total_duration = sum(int(t.get("duration") or 0) for t in tracks)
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
    def _token_query(token_str: str) -> Dict[str, Any]:
        clean = (token_str or "").strip()
        return {"$or": [{"token": clean}, {"token_hash": hash_token(clean)}]}

    @staticmethod
    def _public_token(doc: Dict[str, Any]) -> Dict[str, Any]:
        result = {
            k: v for k, v in doc.items()
            if k not in ("_id", "token_hash", "token_secret_enc")
        }
        # Legacy documents may still hold the raw secret in `token`. New ones
        # only keep the encrypted copy; decrypt it here for the copyable admin
        # console without ever exposing personal tokens.
        raw = str(result.get("token") or "")
        is_personal = bool(doc.get("is_personal", False))
        encrypted = str(doc.get("token_secret_enc") or "")
        if not raw and encrypted and not is_personal:
            try:
                raw = decrypt_secret(encrypted, MusicDB.get_auth_master_secret()) or ""
            except Exception:
                raw = ""
        prefix = str(result.get("token_prefix") or (raw[:8] if raw else ""))
        suffix = str(result.get("token_suffix") or (raw[-6:] if raw else ""))
        result["id"] = str(result.get("id") or "")
        result["token_prefix"] = prefix
        result["masked"] = f"{prefix}...{suffix}" if suffix else f"{prefix}..."
        result["is_personal"] = is_personal
        result["salt_auth_ready"] = bool(raw or encrypted)
        if raw and not is_personal:
            result["token"] = raw
            result["has_secret"] = True
        else:
            result.pop("token", None)
            result["has_secret"] = bool(raw)
        return result

    @staticmethod
    async def create_api_token(
        name: str,
        username: str = "admin",
        daily_limit_gb: float = 0.0,
        monthly_limit_gb: float = 0.0,
        expires_at: Optional[float] = None,
        is_admin: bool = False,
        *,
        personal: bool = False,
        user_id: str = "",
    ) -> Dict[str, Any]:
        import secrets
        token_str = secrets.token_hex(16)
        now = time.time()
        doc: Dict[str, Any] = {
            "id": str(uuid.uuid4()),
            "token_hash": hash_token(token_str),
            "token_prefix": token_str[:8],
            "token_suffix": token_str[-6:],
            "token_secret_enc": MusicDB.encrypt_subsonic_secret(token_str),
            "name": name.strip() or f"User-{token_str[:6]}",
            "username": username.lower().strip(),
            "user_id": user_id or "",
            "daily_limit_gb": float(daily_limit_gb or 0.0),
            "monthly_limit_gb": float(monthly_limit_gb or 0.0),
            "expires_at": float(expires_at) if expires_at else None,
            "is_admin": bool(is_admin),
            "is_personal": bool(personal),
            "is_active": True,
            "created_at": now,
            "updated_at": now,
            "usage": {
                "daily_bytes": 0,
                "monthly_bytes": 0,
                "total_bytes": 0,
                "last_daily_reset": now,
                "last_monthly_reset": now,
                "last_used_at": 0,
            },
        }
        # Never persist the raw secret: the encrypted copy is decrypted on
        # demand for the admin console's copy button.
        await _db.api_tokens.insert_one(doc)
        doc.pop("_id", None)
        public = MusicDB._public_token(doc)
        if not personal and not public.get("token"):
            public["token"] = token_str
        return public

    @staticmethod
    async def create_personal_token(
        username: str,
        name: str,
        *,
        expires_days: float = 0,
        user_id: str = "",
    ) -> Tuple[Dict[str, Any], str]:
        import secrets
        token_str = secrets.token_hex(24)
        doc: Dict[str, Any] = {
            "id": str(uuid.uuid4()),
            "token_hash": hash_token(token_str),
            "token_prefix": token_str[:8],
            "token_suffix": token_str[-6:],
            "token_secret_enc": MusicDB.encrypt_subsonic_secret(token_str),
            "name": (name or "").strip() or f"Personal-{token_str[:6]}",
            "username": (username or "").lower().strip(),
            "user_id": user_id or "",
            "daily_limit_gb": 0.0,
            "monthly_limit_gb": 0.0,
            "expires_at": time.time() + float(expires_days) * 86400 if expires_days and float(expires_days) > 0 else None,
            "is_admin": False,
            "is_personal": True,
            "is_active": True,
            "created_at": time.time(),
            "updated_at": time.time(),
            "usage": {
                "daily_bytes": 0,
                "monthly_bytes": 0,
                "total_bytes": 0,
                "last_daily_reset": time.time(),
                "last_monthly_reset": time.time(),
                "last_used_at": 0,
            },
        }
        await _db.api_tokens.insert_one(doc)
        doc.pop("_id", None)
        return MusicDB._public_token(doc), token_str

    @staticmethod
    async def get_api_tokens(username: Optional[str] = None) -> List[Dict[str, Any]]:
        query: Dict[str, Any] = {}
        if username:
            query["username"] = username.lower().strip()
        cursor = _db.api_tokens.find(query, {"_id": 0, "token_hash": 0}).sort("created_at", -1)
        docs = await cursor.to_list(200)
        return [MusicDB._public_token(doc) for doc in docs]

    @staticmethod
    async def get_api_token(token_str: str) -> Optional[Dict[str, Any]]:
        if _db is None or not token_str or not token_str.strip():
            return None
        doc = await _db.api_tokens.find_one(
            MusicDB._token_query(token_str), {"_id": 0, "token_hash": 0}
        )
        return MusicDB._public_token(doc) if doc else None

    @staticmethod
    async def get_token_auth_secrets(username: str) -> List[Dict[str, Any]]:
        """Return usable Subsonic secrets for a user's active API tokens."""
        cursor = _db.api_tokens.find(
            {"username": username.lower().strip(), "is_active": True},
            {"_id": 0, "token": 1, "token_secret_enc": 1, "expires_at": 1},
        ).sort("created_at", -1)
        docs = await cursor.to_list(100)
        master = MusicDB.get_auth_master_secret()
        now = time.time()
        result: List[Dict[str, Any]] = []
        for doc in docs:
            expires_at = float(doc.get("expires_at") or 0)
            if expires_at and expires_at <= now:
                continue
            candidates: List[str] = []
            raw = str(doc.get("token") or "")
            if raw:
                candidates.append(raw)
            encrypted = str(doc.get("token_secret_enc") or "")
            if encrypted:
                decrypted = decrypt_secret(encrypted, master)
                if decrypted:
                    candidates.append(decrypted)
            for secret in dict.fromkeys(candidates):
                result.append({"secret": secret, "expires_at": expires_at or None})
        return result

    @staticmethod
    async def delete_api_token(token_str: str) -> bool:
        if not token_str or not token_str.strip():
            return False
        res = await _db.api_tokens.delete_one(MusicDB._token_query(token_str))
        return res.deleted_count > 0

    @staticmethod
    async def delete_api_token_by_id(token_id: str, username: Optional[str] = None) -> bool:
        if not token_id:
            return False
        query: Dict[str, Any] = {"id": token_id}
        if username:
            query["username"] = username.lower().strip()
        res = await _db.api_tokens.delete_one(query)
        return res.deleted_count > 0

    @staticmethod
    async def update_api_token(token_str: str, updates: Dict[str, Any]) -> bool:
        clean = {k: v for k, v in updates.items() if k not in ("_id", "token", "token_hash", "id")}
        clean["updated_at"] = time.time()
        res = await _db.api_tokens.update_one(MusicDB._token_query(token_str), {"$set": clean})
        return res.matched_count > 0

    @staticmethod
    async def revoke_admin_tokens(username: str) -> int:
        """Strip admin privileges from every API token owned by ``username``."""
        u = (username or "").lower().strip()
        if not u or _db is None:
            return 0
        # Legacy documents may hold mixed-case or padded usernames. An anchored
        # case-insensitive regex still scopes the write to this one account.
        res = await _db.api_tokens.update_many(
            {
                "username": {"$regex": rf"^\s*{re.escape(u)}\s*$", "$options": "i"},
                "is_admin": True,
            },
            {"$set": {"is_admin": False, "updated_at": time.time()}},
        )
        return int(getattr(res, "modified_count", 0) or 0)

    @staticmethod
    async def deactivate_tokens_for_username(username: str) -> int:
        """Deactivate every API token owned by ``username``.

        Called after a password change so tokens issued under the old secret
        cannot keep working. Mixed-case and padded legacy usernames must match
        the same account; an uninitialised database is a no-op.
        """
        u = (username or "").lower().strip()
        if not u or _db is None:
            return 0
        res = await _db.api_tokens.update_many(
            {
                "username": {"$regex": rf"^\s*{re.escape(u)}\s*$", "$options": "i"},
            },
            {"$set": {"is_active": False, "updated_at": time.time()}},
        )
        return int(getattr(res, "modified_count", 0) or 0)

    @staticmethod
    async def revoke_tokens_by_user_id(user_id: str) -> int:
        """Deactivate and purge all personal tokens bound to a stable user id."""
        uid = str(user_id or "")
        if not uid or _db is None:
            return 0
        query = {"user_id": uid, "is_personal": True}
        res = await _db.api_tokens.update_many(
            query,
            {"$set": {"is_active": False, "updated_at": time.time()}},
        )
        deleted = await _db.api_tokens.delete_many(query)
        modified = int(getattr(res, "modified_count", 0) or 0)
        removed = int(getattr(deleted, "deleted_count", 0) or 0)
        return max(modified, removed)

    @staticmethod
    async def _reset_token_windows(query: Dict[str, Any], now: float) -> None:
        """Reset stale quota windows with a single conditional write per window."""
        if _db is None:
            # Fail-closed callers can still validate tokens when the database is
            # not initialised; there is no window state to reset in that case.
            return
        for field, window in (("daily", 86400.0), ("monthly", 2592000.0)):
            reset_query = {
                "$and": [
                    query,
                    {"$or": [
                        {f"usage.last_{field}_reset": {"$lte": now - window}},
                        {f"usage.last_{field}_reset": {"$exists": False}},
                    ]},
                ]
            }
            await _db.api_tokens.update_one(
                reset_query,
                {"$set": {
                    f"usage.{field}_bytes": 0,
                    f"usage.last_{field}_reset": now,
                    # Settlement reads these starts first; writing both keeps a
                    # reset visible even when it lands between reserve/settle.
                    f"usage.{field}_start": now,
                }},
            )

    @staticmethod
    def _token_quota_reason(
        token: Optional[Dict[str, Any]], now: float, reserve_bytes: int = 0
    ) -> str:
        """Classify why a token cannot carry ``reserve_bytes`` more traffic."""
        if not token or not token.get("is_active", True):
            return "invalid_token"
        expires_at = token.get("expires_at")
        if expires_at:
            try:
                if now > float(expires_at):
                    return "expired"
            except (TypeError, ValueError):
                return "expired"
        usage = token.get("usage") or {}
        reserve = max(0, int(reserve_bytes))
        daily_limit = float(token.get("daily_limit_gb") or 0.0)
        monthly_limit = float(token.get("monthly_limit_gb") or 0.0)
        if daily_limit > 0:
            current = float(usage.get("daily_bytes") or 0)
            if current + reserve > daily_limit * 1024 ** 3:
                return "daily_limit_exceeded"
        if monthly_limit > 0:
            current = float(usage.get("monthly_bytes") or 0)
            if current + reserve > monthly_limit * 1024 ** 3:
                return "monthly_limit_exceeded"
        return ""

    @staticmethod
    async def check_and_reserve_token_quota(
        token_str: str, reserve_bytes: int
    ) -> Tuple[bool, str]:
        """Atomically reserve bandwidth for a token before streaming it.

        Returns ``(True, "")`` when usage counters were incremented, otherwise
        ``(False, reason)`` with an auth/quota reason for the caller to map to
        an HTTP status. The check and increment share one guarded MongoDB write
        so concurrent streams cannot both pass the same quota check.
        """
        if _db is None:
            # No persistent quota state exists: fail closed instead of allowing
            # an unmetered stream or raising inside the request path.
            return False, "invalid_token"
        token_query = MusicDB._token_query(token_str)
        now = time.time()
        await MusicDB._reset_token_windows(token_query, now)

        reserve = max(0, int(reserve_bytes))
        token = await MusicDB.get_api_token(token_str)
        reason = MusicDB._token_quota_reason(token, now, reserve)
        if reason:
            return False, reason
        assert token is not None  # _token_quota_reason rejects missing tokens.

        limit_bytes = 1024 ** 3
        daily_limit = float(token.get("daily_limit_gb") or 0.0) * limit_bytes
        monthly_limit = float(token.get("monthly_limit_gb") or 0.0) * limit_bytes
        guarded: List[Dict[str, Any]] = [
            token_query,
            {"$or": [{"is_active": True}, {"is_active": {"$exists": False}}]},
            {"$or": [
                {"expires_at": None},
                {"expires_at": {"$exists": False}},
                {"expires_at": {"$gt": now}},
            ]},
        ]
        if daily_limit > 0:
            guarded.append({"$or": [
                {"usage.daily_bytes": {"$exists": False}},
                {"usage.daily_bytes": {"$lte": daily_limit - reserve}},
            ]})
        if monthly_limit > 0:
            guarded.append({"$or": [
                {"usage.monthly_bytes": {"$exists": False}},
                {"usage.monthly_bytes": {"$lte": monthly_limit - reserve}},
            ]})

        result = await _db.api_tokens.update_one(
            {"$and": guarded},
            {
                "$inc": {
                    "usage.daily_bytes": reserve,
                    "usage.monthly_bytes": reserve,
                    "usage.total_bytes": reserve,
                },
                "$set": {"last_active": now, "usage.last_used_at": now},
            },
        )
        if getattr(result, "matched_count", 0) > 0:
            return True, ""

        # Something changed between validation and the guarded write; classify
        # once more rather than allowing the stream through uncharged.
        fresh = await MusicDB.get_api_token(token_str)
        return False, MusicDB._token_quota_reason(fresh, now, reserve) or "invalid_token"

    @staticmethod
    def _token_window_starts(token: Dict[str, Any]) -> Tuple[float, float]:
        """Read the daily/monthly window starts from a token document."""
        usage = token.get("usage") or {}
        if not isinstance(usage, dict):
            usage = {}

        def start(*keys: str) -> float:
            for key in keys:
                value = usage.get(key, token.get(key))
                if value is None or value == "":
                    continue
                try:
                    return float(value)
                except (TypeError, ValueError):
                    continue
            return 0.0

        return start("daily_start", "last_daily_reset"), start(
            "monthly_start", "last_monthly_reset"
        )

    @staticmethod
    async def record_token_usage(
        token: str,
        bytes_streamed: int,
        reserved_bytes: int = 0,
        reserved_at: float = 0.0,
        settlement_id: Optional[str] = None,
    ) -> None:
        """Settle a finished stream against its earlier bandwidth reservation.

        The reservation already counted ``reserved_bytes`` in each window.
        Settle each counter independently: a window reset after ``reserved_at``
        no longer holds that reservation, so it bills the full amount without
        refunding bytes from the fresh window. ``total_bytes`` is never reset,
        so it always settles ``actual - reserved``, even when both windows
        rolled. Every counter is clamped at zero in one atomic pipeline update,
        and the rollover comparison reads the live window start inside that
        update, so a reset landing between the token read and the write cannot
        make the settlement undercharge.

        When ``settlement_id`` is supplied, the id guard lives in the same
        update's filter: a retry after an ambiguous commit matches no document
        and therefore cannot double-charge or double-refund. Successful ids are
        kept in a bounded per-token tail inside the same atomic write.
        """
        token_value = (token or "").strip()
        if not token_value or _db is None:
            return
        actual = max(0, int(bytes_streamed))
        reserved = max(0, int(reserved_bytes))
        now = time.time()
        query = MusicDB._token_query(token_value)

        # Reset stale windows before reading the token: a rollover that happens
        # during settlement must be visible to the reservation check below.
        await MusicDB._reset_token_windows(query, now)

        tok = await MusicDB.get_api_token(token_value)
        if not tok:
            return
        if tok.get("id"):
            query = {"id": tok["id"]}

        try:
            reserved_time = float(reserved_at)
        except (TypeError, ValueError):
            reserved_time = 0.0

        # Decide rollover inside the write, not from the pre-read token: a
        # concurrent reset can land between the read and the pipeline. The
        # expression prefers ``daily_start``/``monthly_start`` and falls back to
        # the legacy ``last_*_reset`` fields, mirroring ``_token_window_starts``.
        def window_start(field: str) -> Any:
            return {
                "$ifNull": [
                    {"$ifNull": [
                        f"$usage.{field}_start",
                        f"$usage.last_{field}_reset",
                    ]},
                    {"$ifNull": [
                        f"${field}_start",
                        {"$ifNull": [f"$last_{field}_reset", 0.0]},
                    ]},
                ]
            }

        def rolled(field: str) -> Dict[str, Any]:
            return {"$and": [
                {"$gt": [reserved_time, 0]},
                {"$gt": [window_start(field), reserved_time]},
            ]}

        def delta(field: str) -> Any:
            if field == "total_bytes":
                # Lifetime usage is never reset: the reservation is still in
                # this counter regardless of daily/monthly rollover.
                return actual - reserved
            window = field.removesuffix("_bytes")
            return {
                "$subtract": [
                    actual,
                    {"$cond": [rolled(window), 0, reserved]},
                ]
            }

        deltas: Dict[str, Any] = {
            field: delta(field)
            for field in ("daily_bytes", "monthly_bytes", "total_bytes")
        }
        # A rolled window bills the whole stream; an intact window settles
        # actual - reserved. All clamps happen in the same atomic pipeline.
        adjusted: Dict[str, Any] = {
            f"usage.{field}": {
                "$max": [
                    0,
                    {"$add": [{"$ifNull": [f"$usage.{field}", 0]}, d]},
                ]
            }
            for field, d in deltas.items()
        }
        adjusted["last_active"] = now
        adjusted["usage.last_used_at"] = now
        settlement = (
            str(settlement_id).strip()[:TOKEN_SETTLEMENT_ID_MAX]
            if settlement_id is not None else ""
        )
        if settlement:
            # The id guard is part of the atomic update filter, so two callers
            # retrying the same settlement cannot both match the token.
            query = {"$and": [
                query,
                {"usage.settlement_ids": {"$ne": settlement}},
            ]}
            adjusted["usage.settlement_ids"] = {
                "$slice": [
                    {
                        "$concatArrays": [
                            {
                                "$cond": [
                                    {"$isArray": "$usage.settlement_ids"},
                                    {"$ifNull": ["$usage.settlement_ids", []]},
                                    [],
                                ]
                            },
                            [settlement],
                        ]
                    },
                    -TOKEN_SETTLEMENT_ID_MAX,
                ]
            }
        await _db.api_tokens.update_one(query, [{"$set": adjusted}])

    @staticmethod
    async def verify_token_access(token_str: str) -> Dict[str, Any]:
        """Verify token validity, expiration, and daily/monthly quotas."""
        now = time.time()
        # Roll stale windows forward before reading counters, otherwise a token
        # that once hit a limit would stay denied forever after the window ends.
        if _db is not None:
            await MusicDB._reset_token_windows(MusicDB._token_query(token_str), now)
        tok = await MusicDB.get_api_token(token_str)
        if not tok or not tok.get("is_active", True):
            return {"valid": False, "reason": "invalid_token"}

        # Admin tokens are subject to the same expiry and quota rules as any
        # other token; admin privileges are checked separately after validity.
        expires_at = tok.get("expires_at")
        if expires_at:
            try:
                if now > float(expires_at):
                    return {"valid": False, "reason": "expired", "token": tok}
            except (TypeError, ValueError):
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
        recently_added_docs = await _db.tracks.find({}, {"_id": 0}).sort("created_at", -1).limit(60).to_list(60)
        recently_added = MusicDB._dedupe_docs(recently_added_docs)[:12]
        top_albums = await _db.albums.find({}, {"_id": 0}).sort("created_at", -1).limit(8).to_list(8)
        if top_albums:
            album_counts = await MusicDB._unique_album_counts([alb["id"] for alb in top_albums])
            for alb in top_albums:
                alb["song_count"] = album_counts.get(alb["id"], 0)

        popular_artists = await _db.artists.find({}, {"_id": 0}).limit(8).to_list(8)
        for art in popular_artists:
            art["album_count"] = len(art.get("albums", []))

        top_track_docs = await _db.tracks.find({"play_count": {"$gt": 0}}, {"_id": 0}).sort("play_count", -1).limit(50).to_list(50)
        top_tracks = MusicDB._dedupe_docs(top_track_docs)[:10]
        if not top_tracks:
            fallback_docs = await _db.tracks.find({}, {"_id": 0}).limit(50).to_list(50)
            top_tracks = MusicDB._dedupe_docs(fallback_docs)[:10]

        flac_docs = await _db.tracks.find(
            {"suffix": {"$regex": "^flac$", "$options": "i"}},
            {"_id": 0}
        ).sort("quality_score", -1).limit(50).to_list(50)
        flac_showcase = MusicDB._dedupe_docs(flac_docs)[:10]

        stats = await MusicDB.get_stats()

        return {
            "recently_added": recently_added,
            "top_albums": top_albums,
            "popular_artists": popular_artists,
            "top_tracks": top_tracks,
            "flac_showcase": flac_showcase,
            "stats": stats,
        }


# Module-level entry points for callers that access the database module
# directly (rather than through ``MusicDB``). Both delegate to the same
# guarded implementations, so fail-closed behaviour is identical.
async def ensure_local_user_document(
    username: str, fields: Dict[str, Any]
) -> bool:
    return await MusicDB.ensure_local_user_document(username, fields)


async def mark_scan_failure_permanent(channel_id: int, message_id: int) -> None:
    await MusicDB.mark_scan_failure_permanent(channel_id, message_id)


async def get_permanent_scan_failures(channel_id: int) -> List[int]:
    return await MusicDB.get_permanent_scan_failures(channel_id)


async def clear_scan_failures(
    channel_id: Optional[int] = None, include_permanent: bool = True
) -> int:
    return await MusicDB.clear_scan_failures(
        channel_id, include_permanent=include_permanent
    )

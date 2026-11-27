"""Regression tests for hardened database helpers and the shared token API."""

import hashlib
import re
import time
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

from Backend.config import Config
import Backend.database.db as db_module
from Backend.database.db import MusicDB
from Backend.security import (
    PASSWORD_HASH_ITERATIONS,
    PASSWORD_HASH_PREFIX,
    _b64encode,
    decrypt_secret,
    hash_password,
    verify_password,
)


def _db_mock():
    db = MagicMock()
    db.playlists.find_one = AsyncMock(return_value={"id": "pl", "tracks": []})
    db.playlists.update_one = AsyncMock()
    db.playlists.delete_one = AsyncMock(return_value=MagicMock(deleted_count=1))
    db.api_tokens.update_one = AsyncMock(return_value=MagicMock(matched_count=1))
    return db


def _scan_and_user_db_mock():
    """Mock collections used by scan clearing, user deletion and role writes."""
    db = MagicMock()
    deleted = MagicMock(deleted_count=1)
    db.tracks.distinct = AsyncMock(return_value=[])
    db.tracks.delete_many = AsyncMock(return_value=deleted)
    db.tracks.count_documents = AsyncMock(return_value=0)
    db.albums.delete_many = AsyncMock(return_value=deleted)
    db.artists.delete_many = AsyncMock(return_value=deleted)
    db.playback_history.delete_many = AsyncMock(return_value=deleted)
    db.playlists.update_many = AsyncMock()
    db.playlists.delete_many = AsyncMock(return_value=deleted)
    db.channels.update_one = AsyncMock()
    db.channels.update_many = AsyncMock()
    db.scan_state.delete_many = AsyncMock(return_value=deleted)
    db.scan_failures.delete_many = AsyncMock(return_value=MagicMock(deleted_count=7))
    db.users.delete_one = AsyncMock(return_value=deleted)
    db.users.update_one = AsyncMock(return_value=MagicMock(matched_count=1))
    db.sessions.delete_many = AsyncMock()
    db.api_tokens.delete_many = AsyncMock(return_value=MagicMock(deleted_count=2))
    db.stars.delete_many = AsyncMock()
    db.user_playback.delete_many = AsyncMock()
    return db


def _init_db_mock(settings_doc=None):
    """Mock the collections touched by init_db() so seeding can be inspected."""
    db = MagicMock()
    collections = (
        "tracks", "artists", "albums", "channels", "playback_history",
        "playlists", "stars", "users", "api_tokens", "sessions",
        "scan_state", "scan_failures", "settings",
    )
    for name in collections:
        collection = getattr(db, name)
        collection.create_index = AsyncMock()
    db.api_tokens.drop_index = AsyncMock(side_effect=Exception("no legacy index"))
    db.channels.count_documents = AsyncMock(return_value=0)
    db.channels.update_one = AsyncMock()
    db.settings.find_one = AsyncMock(return_value=settings_doc)
    db.settings.update_one = AsyncMock(
        return_value=MagicMock(matched_count=0, upserted_id=None)
    )
    return db


def _cursor_mock(docs):
    cursor = MagicMock()
    cursor.sort = MagicMock(return_value=cursor)
    cursor.limit = MagicMock(return_value=cursor)
    cursor.to_list = AsyncMock(return_value=docs)
    return cursor


def _usage(**overrides):
    usage = {
        "daily_bytes": 5000,
        "monthly_bytes": 5000,
        "total_bytes": 5000,
        "last_daily_reset": 50.0,
        "last_monthly_reset": 50.0,
        "last_used_at": 0,
    }
    usage.update(overrides)
    return usage


def _weak_hash(password: str) -> str:
    salt = b"weak-salt-value"
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 10_000)
    return f"{PASSWORD_HASH_PREFIX}$10000${_b64encode(salt)}${_b64encode(digest)}"


def _token_doc(**overrides):
    now = time.time()
    doc = {
        "id": "token-id",
        "is_active": True,
        "expires_at": None,
        "daily_limit_gb": 1.0,
        "monthly_limit_gb": 2.0,
        "usage": {
            "daily_bytes": 0,
            "monthly_bytes": 0,
            "total_bytes": 0,
            "last_daily_reset": now,
            "last_monthly_reset": now,
        },
    }
    doc.update(overrides)
    return doc


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("env_password", "skip_seed", "expect_credentials"),
    [
        ("change-me", True, False),
        ("S3cure-passphrase-!", True, True),
        ("change-me", False, True),
    ],
)
async def test_init_db_credential_seed_skips_only_weak_env_values(
    monkeypatch, env_password, skip_seed, expect_credentials
):
    db = _init_db_mock()
    client = MagicMock()
    client.get_default_database.return_value = db
    monkeypatch.setattr(db_module, "_client", None)
    monkeypatch.setattr(db_module, "_db", None)
    monkeypatch.setattr(db_module, "_skip_weak_credential_seed", False)
    monkeypatch.setattr(MusicDB, "_settings_cache", None)
    monkeypatch.setattr(Config, "SUBSONIC_PASS", env_password)

    with patch("Backend.database.db.AsyncIOMotorClient", return_value=client), patch.object(
        MusicDB, "migrate_canonical_tracks", new_callable=AsyncMock
    ), patch.object(MusicDB, "migrate_auth_records", new_callable=AsyncMock):
        await db_module.init_db(skip_weak_credential_seed=skip_seed)

    seed_call = next(
        call for call in db.settings.update_one.call_args_list
        if "streaming_chunk_size_kb" in call.args[1]["$set"]
    )
    seed = seed_call.args[1]["$set"]
    assert seed_call.kwargs["upsert"] is True
    if expect_credentials:
        assert seed["subsonic_user"] == Config.SUBSONIC_USER
        assert seed["subsonic_pass"] == env_password
    else:
        assert "subsonic_user" not in seed
        assert "subsonic_pass" not in seed
    assert seed["multi_tokens"] == []
    assert seed["base_url"] == Config.BASE_URL
    assert seed["streaming_chunk_size_kb"] == 512
    assert seed["prefetch_chunks"] == 4
    assert any(
        "auth_secret" in call.args[1]["$set"]
        for call in db.settings.update_one.call_args_list
    )


@pytest.mark.asyncio
async def test_init_db_skip_weak_seed_preserves_existing_stored_credentials(monkeypatch):
    stored = {
        "subsonic_user": "owner",
        "subsonic_pass": "StoredStrongPass123!",
        "auth_secret": "existing-secret",
    }
    db = _init_db_mock(settings_doc=dict(stored))
    client = MagicMock()
    client.get_default_database.return_value = db
    monkeypatch.setattr(db_module, "_client", None)
    monkeypatch.setattr(db_module, "_db", None)
    monkeypatch.setattr(db_module, "_skip_weak_credential_seed", False)
    monkeypatch.setattr(MusicDB, "_settings_cache", None)
    monkeypatch.setattr(Config, "SUBSONIC_PASS", "admin")

    with patch("Backend.database.db.AsyncIOMotorClient", return_value=client), patch.object(
        MusicDB, "migrate_canonical_tracks", new_callable=AsyncMock
    ), patch.object(MusicDB, "migrate_auth_records", new_callable=AsyncMock):
        await db_module.init_db(skip_weak_credential_seed=True)
        assert MusicDB._settings_cache["subsonic_user"] == stored["subsonic_user"]
        assert MusicDB._settings_cache["subsonic_pass"] == stored["subsonic_pass"]

    writes = [
        call.args[1].get("$set", {})
        for call in db.settings.update_one.call_args_list
    ]
    assert all(
        "subsonic_user" not in payload and "subsonic_pass" not in payload
        for payload in writes
    )


@pytest.mark.asyncio
async def test_authenticate_user_flags_weak_pbkdf2_for_rehash():
    stored = _weak_hash("secret123")
    assert stored != hash_password("secret123")

    with patch("Backend.database.db._db", _db_mock()), patch.object(
        MusicDB,
        "get_user",
        new_callable=AsyncMock,
        return_value={"username": "tester", "password_hash": stored},
    ):
        user, needs_upgrade = await MusicDB.authenticate_user("tester", "secret123")

    assert user is not None
    assert needs_upgrade is True


@pytest.mark.asyncio
async def test_authenticate_user_accepts_current_hash_without_upgrade():
    stored = hash_password("secret123")
    assert PASSWORD_HASH_ITERATIONS > 10_000

    with patch("Backend.database.db._db", _db_mock()), patch.object(
        MusicDB,
        "get_user",
        new_callable=AsyncMock,
        return_value={"username": "tester", "password_hash": stored},
    ):
        user, needs_upgrade = await MusicDB.authenticate_user("tester", "secret123")

    assert user is not None
    assert needs_upgrade is False


@pytest.mark.asyncio
async def test_playlist_reads_and_writes_share_owner_public_filter():
    db = _db_mock()
    expected = {"id": "pl", "$or": [{"owner": "alice"}, {"public": True}]}

    with patch("Backend.database.db._db", db):
        playlist = await MusicDB.get_playlist("pl", "Alice")
        assert playlist is not None
        assert await MusicDB.update_playlist("pl", name="renamed", owner="ALICE") is True
        assert await MusicDB.delete_playlist("pl", owner="alice") is True

    assert db.playlists.find_one.call_args_list[0].args[0] == expected
    assert db.playlists.find_one.call_args_list[1].args[0] == expected
    assert db.playlists.update_one.call_args.args[0] == expected
    assert db.playlists.delete_one.call_args.args[0] == expected

    with patch("Backend.database.db._db", db):
        await MusicDB.get_playlist("pl")
    assert db.playlists.find_one.call_args.args[0] == {"id": "pl"}


@pytest.mark.asyncio
async def test_quota_reservation_resets_windows_and_increments_atomically():
    db = _db_mock()
    token = _token_doc()

    with patch("Backend.database.db._db", db), patch.object(
        MusicDB, "get_api_token", new_callable=AsyncMock, return_value=token
    ):
        allowed, reason = await MusicDB.check_and_reserve_token_quota("tok", 4096)

    assert (allowed, reason) == (True, "")
    assert db.api_tokens.update_one.await_count == 3
    updates = [call.args[1] for call in db.api_tokens.update_one.call_args_list]
    assert updates[0]["$set"]["usage.daily_bytes"] == 0
    assert updates[1]["$set"]["usage.monthly_bytes"] == 0
    final = updates[2]
    assert final["$inc"] == {
        "usage.daily_bytes": 4096,
        "usage.monthly_bytes": 4096,
        "usage.total_bytes": 4096,
    }
    assert "last_active" in final["$set"]
    assert "usage.last_used_at" in final["$set"]

    guarded = db.api_tokens.update_one.call_args_list[-1].args[0]["$and"]
    assert any("expires_at" in str(part) for part in guarded)
    assert any("usage.daily_bytes" in str(part) for part in guarded)
    assert any("usage.monthly_bytes" in str(part) for part in guarded)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"is_active": False}, "invalid_token"),
        ({"expires_at": time.time() - 1}, "expired"),
        (
            {
                "usage": {
                    "daily_bytes": 1024**3,
                    "monthly_bytes": 0,
                    "last_daily_reset": time.time(),
                    "last_monthly_reset": time.time(),
                }
            },
            "daily_limit_exceeded",
        ),
        (
            {
                "usage": {
                    "daily_bytes": 0,
                    "monthly_bytes": 2 * 1024**3,
                    "last_daily_reset": time.time(),
                    "last_monthly_reset": time.time(),
                }
            },
            "monthly_limit_exceeded",
        ),
    ],
)
async def test_quota_reservation_rejects_invalid_or_over_quota_tokens(overrides, expected):
    db = _db_mock()
    token = _token_doc(**overrides)

    with patch("Backend.database.db._db", db), patch.object(
        MusicDB, "get_api_token", new_callable=AsyncMock, return_value=token
    ):
        allowed, reason = await MusicDB.check_and_reserve_token_quota("tok", 1024)

    assert (allowed, reason) == (False, expected)
    # The reservation write must never happen for a rejected token.
    assert db.api_tokens.update_one.await_count == 2


_REMOVE = object()


def _eval_expr(expr, doc):
    """Evaluate the small aggregation expression subset used by settlement."""
    if expr == "$$REMOVE":
        return _REMOVE
    if isinstance(expr, str):
        if not expr.startswith("$"):
            return expr
        value = doc
        for part in expr[1:].split("."):
            if not isinstance(value, dict) or part not in value:
                return None
            value = value[part]
        return value
    if not isinstance(expr, dict):
        return expr
    assert len(expr) == 1, expr
    op, args = next(iter(expr.items()))
    if op == "$cond":
        branch = args[1] if _eval_expr(args[0], doc) else args[2]
        return _eval_expr(branch, doc)
    if op == "$and":
        return all(_eval_expr(item, doc) for item in args)
    if op == "$gt":
        return _eval_expr(args[0], doc) > _eval_expr(args[1], doc)
    if op == "$subtract":
        return _eval_expr(args[0], doc) - _eval_expr(args[1], doc)
    if op == "$add":
        return sum(_eval_expr(item, doc) for item in args)
    if op == "$ifNull":
        value = _eval_expr(args[0], doc)
        return _eval_expr(args[1] if value is None else args[0], doc)
    if op == "$max":
        return max(_eval_expr(item, doc) for item in args)
    if op == "$isArray":
        return isinstance(_eval_expr(args, doc), list)
    if op == "$concatArrays":
        result = []
        for item in args:
            result.extend(_eval_expr(item, doc))
        return result
    if op == "$slice":
        values = _eval_expr(args[0], doc)
        count = int(_eval_expr(args[1], doc))
        return values[count:] if count < 0 else values[:count]
    raise AssertionError(f"unsupported aggregation operator: {op}")


def _path_parts(path):
    return path.split(".")


def _set_path(doc, path, value):
    parts = _path_parts(path)
    target = doc
    for part in parts[:-1]:
        child = target.get(part)
        if not isinstance(child, dict):
            child = {}
            target[part] = child
        target = child
    target[parts[-1]] = value


def _remove_path(doc, path):
    parts = _path_parts(path)
    target = doc
    for part in parts[:-1]:
        target = target.get(part)
        if not isinstance(target, dict):
            return
    target.pop(parts[-1], None)


def _apply_set_pipeline(update, doc):
    """Apply a single ``[{"$set": ...}]`` pipeline update to a test document."""
    assert isinstance(update, list) and len(update) == 1
    stage = update[0]["$set"]
    result = dict(doc)
    for path, expr in stage.items():
        value = _eval_expr(expr, doc)
        if value is _REMOVE:
            _remove_path(result, path)
        else:
            _set_path(result, path, value)
    return result


def _array_ne_matches(query, doc):
    """Model the settlement id guard: arrays containing the id do not match."""
    guard = query["$and"][1]["usage.settlement_ids"]["$ne"]
    value = (doc.get("usage") or {}).get("settlement_ids")
    if isinstance(value, list):
        return guard not in value
    return value != guard


def _usage_delta(update, field="total_bytes", doc=None):
    """Return the signed byte adjustment for one usage counter."""
    assert isinstance(update, list) and len(update) == 1
    stage = update[0]["$set"]
    expr = stage[f"usage.{field}"]["$max"][1]["$add"]
    assert expr[0] == {"$ifNull": [f"$usage.{field}", 0]}
    return _eval_expr(expr[1], doc or {})


@pytest.mark.asyncio
async def test_record_token_usage_charges_only_unreserved_excess():
    db = _db_mock()

    with patch("Backend.database.db._db", db), patch.object(
        MusicDB, "get_api_token", new_callable=AsyncMock, return_value=_token_doc()
    ):
        await MusicDB.record_token_usage("tok", 1000, reserved_bytes=400)
        update = db.api_tokens.update_one.call_args.args[1]
        assert _usage_delta(update) == 600
        assert "usage.settlement_ids" not in update[0]["$set"]

        await MusicDB.record_token_usage("tok", 1000, reserved_bytes=0)
        assert _usage_delta(db.api_tokens.update_one.call_args.args[1]) == 1000


@pytest.mark.asyncio
async def test_record_token_usage_refunds_unused_reservation_without_negative_counters():
    db = _db_mock()
    token = _token_doc(usage={
        "daily_bytes": 5000,
        "monthly_bytes": 5000,
        "total_bytes": 5000,
        "last_daily_reset": time.time(),
        "last_monthly_reset": time.time(),
    })

    with patch("Backend.database.db._db", db), patch.object(
        MusicDB, "get_api_token", new_callable=AsyncMock, return_value=token
    ):
        await MusicDB.record_token_usage("tok", 1000, reserved_bytes=4000)

    update = db.api_tokens.update_one.call_args.args[1]
    delta = _usage_delta(update)
    assert delta == -3000
    stage = update[0]["$set"]
    for field in ("daily_bytes", "monthly_bytes", "total_bytes"):
        expr = stage[f"usage.{field}"]["$max"]
        assert expr[0] == 0
        assert expr[1]["$add"][0] == {"$ifNull": [f"$usage.{field}", 0]}
        assert max(0, 5000 + delta) == 2000
    assert stage["usage.last_used_at"] > 0
    assert stage["last_active"] > 0


@pytest.mark.asyncio
async def test_record_token_usage_aborted_range_stream_does_not_exhaust_quota():
    db = _db_mock()
    token = _token_doc(usage={
        "daily_bytes": 0,
        "monthly_bytes": 0,
        "total_bytes": 0,
        "last_daily_reset": time.time(),
        "last_monthly_reset": time.time(),
    })

    with patch("Backend.database.db._db", db), patch.object(
        MusicDB, "get_api_token", new_callable=AsyncMock, return_value=token
    ):
        await MusicDB.record_token_usage("tok", 0, reserved_bytes=8192)

    stage = db.api_tokens.update_one.call_args.args[1][0]["$set"]
    assert _usage_delta(db.api_tokens.update_one.call_args.args[1]) == -8192
    # Clamped at zero: the refund cannot make a counter negative.
    for field in ("daily_bytes", "monthly_bytes", "total_bytes"):
        assert stage[f"usage.{field}"]["$max"][0] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("window_overrides", "expected"),
    [
        (
            {"last_daily_reset": 200.0, "last_monthly_reset": 50.0},
            {"daily_bytes": 1000, "monthly_bytes": -3000, "total_bytes": -3000},
        ),
        (
            {"last_daily_reset": 50.0, "last_monthly_reset": 200.0},
            {"daily_bytes": -3000, "monthly_bytes": 1000, "total_bytes": -3000},
        ),
        (
            {"last_daily_reset": 200.0, "last_monthly_reset": 200.0},
            {"daily_bytes": 1000, "monthly_bytes": 1000, "total_bytes": -3000},
        ),
        (
            {"last_daily_reset": 50.0, "last_monthly_reset": 50.0},
            {"daily_bytes": -3000, "monthly_bytes": -3000, "total_bytes": -3000},
        ),
    ],
)
async def test_record_token_usage_settles_each_rolled_window_independently(
    window_overrides, expected
):
    db = _db_mock()
    token = _token_doc(usage=_usage(**window_overrides))
    # The pipeline reads these timestamps from the document at write time.
    at_write = _token_doc(usage=_usage(**window_overrides))

    with patch("Backend.database.db._db", db), patch.object(
        MusicDB, "get_api_token", new_callable=AsyncMock, return_value=token
    ):
        await MusicDB.record_token_usage(
            "tok", 1000, reserved_bytes=4000, reserved_at=100.0
        )

    update = db.api_tokens.update_one.call_args.args[1]
    # A rolled window bills the whole stream and ignores the old reservation;
    # an intact window settles actual - reserved. Lifetime bytes are never
    # reset, so they always settle actual - reserved, even when both windows
    # rolled over.
    for field, delta in expected.items():
        assert _usage_delta(update, field, at_write) == delta
        assert update[0]["$set"][f"usage.{field}"]["$max"][0] == 0


@pytest.mark.asyncio
async def test_record_token_usage_detects_reset_performed_during_settlement():
    db = _db_mock()
    reserved_at = 100.0
    # The token read before the write is stale: neither window has rolled yet.
    stale = _token_doc(usage=_usage(
        last_daily_reset=reserved_at - 10,
        last_monthly_reset=reserved_at - 10,
        daily_bytes=9000,
        monthly_bytes=9000,
        total_bytes=9000,
    ))

    with patch("Backend.database.db._db", db), patch.object(
        MusicDB, "get_api_token", new_callable=AsyncMock, return_value=stale
    ):
        await MusicDB.record_token_usage(
            "tok", 700, reserved_bytes=5000, reserved_at=reserved_at
        )

    update = db.api_tokens.update_one.call_args.args[1]
    assert _usage_delta(update, "daily_bytes", stale) == -4300
    assert _usage_delta(update, "monthly_bytes", stale) == -4300

    # A reset landing between the read and the guarded write is visible to
    # the pipeline, because the rollover decision is made inside MongoDB.
    fresh = _token_doc(usage=_usage(
        last_daily_reset=reserved_at + 10,
        last_monthly_reset=reserved_at - 10,
        daily_bytes=0,
        monthly_bytes=9000,
        total_bytes=9000,
    ))
    assert _usage_delta(update, "daily_bytes", fresh) == 700
    assert _usage_delta(update, "monthly_bytes", fresh) == -4300
    # Lifetime bytes never reset, so even a fresh window refunds the excess
    # reservation instead of charging the full stream.
    assert _usage_delta(update, "total_bytes", fresh) == -4300
    rendered = str(update)
    assert "$cond" in rendered
    assert "$usage.daily_start" in rendered
    assert "$usage.last_daily_reset" in rendered


@pytest.mark.asyncio
async def test_record_token_usage_total_never_bills_full_amount_after_rollover():
    db = _db_mock()
    token = _token_doc(usage=_usage(
        daily_start=200.0,
        monthly_start=200.0,
        daily_bytes=0,
        monthly_bytes=0,
        total_bytes=50_000,
    ))

    with patch("Backend.database.db._db", db), patch.object(
        MusicDB, "get_api_token", new_callable=AsyncMock, return_value=token
    ):
        await MusicDB.record_token_usage(
            "tok", 1000, reserved_bytes=4000, reserved_at=100.0
        )

    update = db.api_tokens.update_one.call_args.args[1]
    assert _usage_delta(update, "daily_bytes", token) == 1000
    assert _usage_delta(update, "monthly_bytes", token) == 1000
    assert _usage_delta(update, "total_bytes", token) == -3000


@pytest.mark.asyncio
async def test_record_token_usage_settlement_id_is_atomically_idempotent():
    db = _db_mock()
    token = _token_doc(usage=_usage(
        daily_start=200.0,
        monthly_start=200.0,
        daily_bytes=0,
        monthly_bytes=0,
        total_bytes=5000,
    ))

    with patch("Backend.database.db._db", db), patch.object(
        MusicDB, "get_api_token", new_callable=AsyncMock, return_value=token
    ):
        await MusicDB.record_token_usage(
            "tok", 1000, reserved_bytes=4000, reserved_at=100.0,
            settlement_id="  settle-1  ",
        )

    query, update = db.api_tokens.update_one.call_args.args
    assert query["$and"][0] == {"id": "token-id"}
    # The id guard is in the same atomic filter as the token lookup.
    assert query["$and"][1] == {"usage.settlement_ids": {"$ne": "settle-1"}}
    stage = update[0]["$set"]
    assert "usage.settlement_ids" in stage
    assert _usage_delta(update, "daily_bytes", token) == 1000
    assert _usage_delta(update, "monthly_bytes", token) == 1000
    assert _usage_delta(update, "total_bytes", token) == -3000
    assert stage["usage.daily_bytes"]["$max"][0] == 0
    assert stage["usage.monthly_bytes"]["$max"][0] == 0
    assert stage["usage.total_bytes"]["$max"][0] == 0

    applied = _apply_set_pipeline(update, token)
    assert applied["usage"]["settlement_ids"] == ["settle-1"]
    assert applied["usage"]["daily_bytes"] == 1000
    assert applied["usage"]["total_bytes"] == 2000

    # A retry after an ambiguous commit sees the id already stored and matches
    # no document, so it cannot apply the counters a second time.
    assert _array_ne_matches(query, applied) is False
    assert _array_ne_matches(query, {"usage": {"settlement_ids": ["older"]}}) is True


@pytest.mark.asyncio
async def test_record_token_usage_settlement_ids_are_bounded():
    db = _db_mock()
    old_ids = [f"s-{i}" for i in range(205)]
    token = _token_doc(usage=_usage(settlement_ids=list(old_ids)))

    with patch("Backend.database.db._db", db), patch.object(
        MusicDB, "get_api_token", new_callable=AsyncMock, return_value=token
    ):
        await MusicDB.record_token_usage("tok", 50, settlement_id="s-new")

    update = db.api_tokens.update_one.call_args.args[1]
    applied = _apply_set_pipeline(update, token)
    recorded = applied["usage"]["settlement_ids"]
    assert len(recorded) == db_module.TOKEN_SETTLEMENT_ID_MAX
    assert recorded == old_ids[6:] + ["s-new"]

    # A malformed legacy scalar must not abort settlement or grow unbounded.
    malformed = _token_doc(usage=_usage(settlement_ids="legacy"))
    assert _apply_set_pipeline(update, malformed)["usage"]["settlement_ids"] == ["s-new"]


@pytest.mark.asyncio
async def test_reset_token_windows_maintains_start_and_reset_fields():
    db = _db_mock()

    with patch("Backend.database.db._db", db):
        await MusicDB._reset_token_windows({"id": "token-id"}, 1234.5)

    assert db.api_tokens.update_one.await_count == 2
    daily, monthly = [
        call.args[1]["$set"] for call in db.api_tokens.update_one.call_args_list
    ]
    assert daily == {
        "usage.daily_bytes": 0,
        "usage.last_daily_reset": 1234.5,
        "usage.daily_start": 1234.5,
    }
    assert monthly == {
        "usage.monthly_bytes": 0,
        "usage.last_monthly_reset": 1234.5,
        "usage.monthly_start": 1234.5,
    }
    for field in ("daily", "monthly"):
        condition = db.api_tokens.update_one.call_args_list[
            0 if field == "daily" else 1
        ].args[0]["$and"][1]["$or"]
        assert any(f"usage.last_{field}_reset" in str(part) for part in condition)

    with patch("Backend.database.db._db", None):
        assert await MusicDB._reset_token_windows({"id": "token-id"}, 1234.5) is None


@pytest.mark.asyncio
async def test_settlement_pipeline_observes_reset_start_written_mid_request():
    db = _db_mock()
    reserved_at = 100.0
    stale = _token_doc(usage=_usage(
        daily_start=90.0,
        monthly_start=90.0,
        last_daily_reset=90.0,
        last_monthly_reset=90.0,
        daily_bytes=9000,
        monthly_bytes=9000,
        total_bytes=9000,
    ))

    with patch("Backend.database.db._db", db), patch.object(
        MusicDB, "get_api_token", new_callable=AsyncMock, return_value=stale
    ):
        await MusicDB.record_token_usage(
            "tok", 700, reserved_bytes=5000, reserved_at=reserved_at
        )

    update = db.api_tokens.update_one.call_args.args[1]
    # A concurrent reset writes both fields below; the pipeline reads the
    # preferred *_start inside MongoDB, not the stale token read above.
    reset = _token_doc(usage=_usage(
        daily_start=110.0,
        monthly_start=90.0,
        last_daily_reset=110.0,
        last_monthly_reset=90.0,
        daily_bytes=0,
        monthly_bytes=9000,
        total_bytes=9000,
    ))
    assert _usage_delta(update, "daily_bytes", reset) == 700
    assert _usage_delta(update, "monthly_bytes", reset) == -4300
    assert _usage_delta(update, "total_bytes", reset) == -4300
    assert "$usage.daily_start" in str(update)


@pytest.mark.asyncio
async def test_profile_and_avatar_upserts_preserve_existing_admin_role():
    db = _db_mock()
    db.users.update_one = AsyncMock()
    bucket = MagicMock()
    bucket.upload_from_stream = AsyncMock(return_value="avatar-file-id")

    with patch("Backend.database.db._db", db), patch.object(
        MusicDB, "get_user_profile", new_callable=AsyncMock, return_value={}
    ), patch.object(MusicDB, "_avatar_bucket", return_value=bucket):
        await MusicDB.update_user_profile("alice", {"display_name": "Alice"})
        await MusicDB.save_user_avatar("alice", b"png")
        await MusicDB.delete_user_avatar("alice")

    assert db.users.update_one.await_count == 3
    for call_args in db.users.update_one.call_args_list:
        payload = call_args.args[1]
        # A missing adminRole means "no local role"; these upserts must never
        # introduce or delete one, so the env-username fallback still applies.
        assert "adminRole" not in payload.get("$set", {})
        assert "adminRole" not in payload.get("$setOnInsert", {})
        assert "adminRole" not in payload.get("$unset", {})


@pytest.mark.asyncio
async def test_admin_session_validity_rechecks_database_role():
    session = {
        "session_id": "sid",
        "username": "admin",
        "is_admin": True,
        "expires_at": time.time() + 600,
        "last_seen": time.time(),
    }
    with patch("Backend.database.db._db", MagicMock()), patch.object(
        MusicDB, "get_session", new_callable=AsyncMock, return_value=session
    ), patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, return_value={"adminRole": False}
    ):
        assert await MusicDB.is_session_valid("sid", "admin", expected_admin=True) is False

    with patch("Backend.database.db._db", MagicMock()), patch.object(
        MusicDB, "get_session", new_callable=AsyncMock, return_value=session
    ), patch.object(
        MusicDB, "get_user", new_callable=AsyncMock, return_value={"adminRole": True}
    ):
        assert await MusicDB.is_session_valid("sid", "admin", expected_admin=True) is True


@pytest.mark.asyncio
async def test_admin_session_without_user_is_only_valid_for_env_admin():
    session = {
        "session_id": "sid",
        "username": "admin",
        "is_admin": True,
        "expires_at": time.time() + 600,
        "last_seen": time.time(),
    }
    with patch("Backend.database.db._db", MagicMock()), patch.object(
        MusicDB, "get_session", new_callable=AsyncMock, return_value=session
    ), patch.object(MusicDB, "get_user", new_callable=AsyncMock, return_value=None), patch.object(
        Config, "SUBSONIC_USER", "admin"
    ):
        assert await MusicDB.is_session_valid("sid", "admin", expected_admin=True) is True

    with patch("Backend.database.db._db", MagicMock()), patch.object(
        MusicDB, "get_session", new_callable=AsyncMock, return_value=session
    ), patch.object(MusicDB, "get_user", new_callable=AsyncMock, return_value=None), patch.object(
        Config, "SUBSONIC_USER", "someone-else"
    ):
        assert await MusicDB.is_session_valid("sid", "admin", expected_admin=True) is False


@pytest.mark.asyncio
async def test_create_session_stores_auth_token_for_revalidation():
    db = MagicMock()
    db.sessions.insert_one = AsyncMock()

    with patch("Backend.database.db._db", db):
        session = await MusicDB.create_session(
            "Alice",
            is_admin=True,
            auth_method="token",
            ip="127.0.0.1",
            user_agent="TestAgent",
            auth_token="raw-token-value",
        )

    stored = db.sessions.insert_one.call_args.args[0]
    assert stored["auth_token"] == "raw-token-value"
    assert session["auth_token"] == "raw-token-value"
    assert stored["username"] == "alice"
    assert stored["is_admin"] is True
    assert stored["auth_method"] == "token"
    assert stored["ip"] == "127.0.0.1"
    assert stored["user_agent"] == "TestAgent"
    assert stored["expires_at"] > stored["created_at"]

    with patch("Backend.database.db._db", db):
        plain = await MusicDB.create_session("Bob")
    assert db.sessions.insert_one.call_args.args[0]["auth_token"] == ""
    assert plain["auth_token"] == ""


@pytest.mark.asyncio
async def test_list_user_sessions_excludes_raw_auth_token():
    db = _db_mock()
    sessions = [{"session_id": "sid", "auth_token": "raw-token-value"}]
    db.sessions.find = MagicMock(return_value=_cursor_mock(sessions))

    with patch("Backend.database.db._db", db):
        listed = await MusicDB.list_user_sessions(" Alice ")

    assert listed == sessions
    query, projection = db.sessions.find.call_args.args
    assert query == {"username": "alice"}
    assert projection == {"_id": 0, "auth_token": 0}

    with patch("Backend.database.db._db", None):
        assert await MusicDB.list_user_sessions("alice") == []


@pytest.mark.asyncio
async def test_update_user_hashes_password_and_unsets_legacy_value():
    db = _db_mock()
    db.users.update_one = AsyncMock(return_value=MagicMock(matched_count=1))

    with patch("Backend.database.db._db", db):
        ok = await MusicDB.update_user("Alice", {
            "password": "new-secret",
            "email": "alice@example.test",
            "password_hash": "attacker-controlled",
            "user_id": "attacker-controlled",
        })

    assert ok is True
    payload = db.users.update_one.call_args.args[1]
    clean = payload["$set"]
    assert db.users.update_one.call_args.args[0] == {"username": "alice"}
    assert verify_password("new-secret", clean["password_hash"]) is True
    assert clean["password_hash"] != "attacker-controlled"
    assert decrypt_secret(
        clean["subsonic_secret_enc"], MusicDB.get_auth_master_secret()
    ) == "new-secret"
    assert clean["password_source"] == "db"
    assert clean["password_changed_at"] > 0
    assert clean["email"] == "alice@example.test"
    assert clean["updated_at"] > 0
    assert "password" not in clean
    assert "user_id" not in clean
    assert payload["$unset"] == {"password": ""}


@pytest.mark.asyncio
async def test_update_user_without_password_leaves_credentials_untouched():
    db = _db_mock()
    db.users.update_one = AsyncMock(return_value=MagicMock(matched_count=1))

    with patch("Backend.database.db._db", db):
        await MusicDB.update_user("alice", {"email": "x@y.test"})

    payload = db.users.update_one.call_args.args[1]
    assert "$unset" not in payload
    assert not {"password_hash", "password_source", "password_changed_at"} & set(payload["$set"])


@pytest.mark.asyncio
async def test_ensure_local_user_document_inserts_only_minimal_non_credential_fields():
    db = _db_mock()
    db.users.update_one = AsyncMock(
        return_value=MagicMock(upserted_id="oid", matched_count=0)
    )

    with patch("Backend.database.db._db", db):
        created = await MusicDB.ensure_local_user_document("  Alice  ", {
            "adminRole": False,
            "owner": "  BOB  ",
            "password": "attacker",
            "password_hash": "attacker-hash",
            "subsonic_secret_enc": "attacker-secret",
            "password_source": "db",
            "password_changed_at": 1.0,
            "user_id": "forged",
        })

    assert created is True
    query, update = db.users.update_one.call_args.args
    assert query == {"username": "alice"}
    assert db.users.update_one.call_args.kwargs["upsert"] is True
    assert set(update) == {"$setOnInsert"}
    inserted = update["$setOnInsert"]
    assert inserted["username"] == "alice"
    assert inserted["owner"] == "bob"
    assert inserted["adminRole"] is False
    assert inserted["settingsRole"] is False
    assert inserted["streamRole"] is True
    assert inserted["email"] == "alice@local"
    assert inserted["created_at"] > 0
    assert inserted["updated_at"] > 0
    assert not {
        "password", "password_hash", "subsonic_secret_enc", "password_source",
        "password_changed_at", "user_id",
    } & set(inserted)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("admin_role", "settings_role", "expected_admin", "expected_settings"),
    [
        ("false", "yes", False, True),
        ("maybe", "off", False, False),
        ("TRUE", "1", True, True),
    ],
)
async def test_ensure_local_user_document_normalizes_role_strings(
    admin_role, settings_role, expected_admin, expected_settings
):
    db = _db_mock()
    db.users.update_one = AsyncMock(
        return_value=MagicMock(upserted_id="oid", matched_count=0)
    )

    with patch("Backend.database.db._db", db):
        created = await MusicDB.ensure_local_user_document(
            "Alice", {"adminRole": admin_role, "settingsRole": settings_role}
        )

    assert created is True
    inserted = db.users.update_one.call_args.args[1]["$setOnInsert"]
    assert inserted["adminRole"] is expected_admin
    assert inserted["settingsRole"] is expected_settings


@pytest.mark.asyncio
async def test_ensure_local_user_document_never_rewrites_existing_account():
    db = _db_mock()
    db.users.update_one = AsyncMock(
        return_value=MagicMock(upserted_id=None, matched_count=1)
    )

    with patch("Backend.database.db._db", db):
        exists = await db_module.ensure_local_user_document("Alice", {
            "password_hash": "must-not-overwrite",
        })

    assert exists is True
    query, update = db.users.update_one.call_args.args
    assert query == {"username": "alice"}
    assert set(update) == {"$setOnInsert"}
    assert all(
        key not in update["$setOnInsert"]
        for key in ("password", "password_hash", "subsonic_secret_enc")
    )

    with patch("Backend.database.db._db", None):
        assert await MusicDB.ensure_local_user_document("alice", {}) is False
        assert await db_module.ensure_local_user_document("alice", {}) is False
    with patch("Backend.database.db._db", db):
        assert await MusicDB.ensure_local_user_document("  ", {}) is False
    assert db.users.update_one.await_count == 1


@pytest.mark.asyncio
async def test_verify_token_access_resets_stale_quota_windows_before_reading():
    stale_usage = {
        "daily_bytes": 2 * 1024**3,
        "monthly_bytes": 0,
        "last_daily_reset": time.time() - 90000,
        "last_monthly_reset": time.time(),
    }
    stale = _token_doc(usage=dict(stale_usage))
    fresh = _token_doc(usage=dict(stale_usage))
    assert MusicDB._token_quota_reason(stale, time.time()) == "daily_limit_exceeded"

    async def reset_windows(query, now):
        fresh["usage"]["daily_bytes"] = 0
        fresh["usage"]["last_daily_reset"] = now

    with patch("Backend.database.db._db", _db_mock()), patch.object(
        MusicDB, "_reset_token_windows", new_callable=AsyncMock, side_effect=reset_windows
    ) as reset, patch.object(
        MusicDB, "get_api_token", new_callable=AsyncMock, return_value=fresh
    ):
        result = await MusicDB.verify_token_access("tok")

    assert result["valid"] is True
    assert reset.await_count == 1
    assert reset.call_args.args[0] == MusicDB._token_query("tok")
    assert reset.call_args.args[1] > 0


@pytest.mark.asyncio
async def test_revoke_admin_tokens_matches_case_and_whitespace_variants():
    db = _db_mock()
    db.api_tokens.update_many = AsyncMock(return_value=MagicMock(modified_count=3))

    with patch("Backend.database.db._db", db):
        revoked = await MusicDB.revoke_admin_tokens("  Alice  ")

    assert revoked == 3
    query, update = db.api_tokens.update_many.call_args.args
    assert query["is_admin"] is True
    username_match = query["username"]
    assert username_match["$options"] == "i"
    assert re.match(username_match["$regex"], "Alice", re.IGNORECASE)
    assert re.match(username_match["$regex"], "  ALICE ", re.IGNORECASE)
    assert not re.match(username_match["$regex"], "alicia", re.IGNORECASE)
    assert not re.match(username_match["$regex"], "bob", re.IGNORECASE)
    assert update["$set"]["is_admin"] is False
    assert update["$set"]["updated_at"] > 0

    with patch("Backend.database.db._db", db):
        assert await MusicDB.revoke_admin_tokens("") == 0
    assert db.api_tokens.update_many.await_count == 1


@pytest.mark.asyncio
async def test_deactivate_tokens_for_username_covers_all_owner_variants():
    db = _db_mock()
    db.api_tokens.update_many = AsyncMock(return_value=MagicMock(modified_count=4))

    with patch("Backend.database.db._db", db):
        deactivated = await MusicDB.deactivate_tokens_for_username("  Alice  ")

    assert deactivated == 4
    query, update = db.api_tokens.update_many.call_args.args
    username_match = query["username"]
    assert username_match["$options"] == "i"
    assert re.match(username_match["$regex"], "Alice", re.IGNORECASE)
    assert re.match(username_match["$regex"], "  ALICE ", re.IGNORECASE)
    assert not re.match(username_match["$regex"], "alicia", re.IGNORECASE)
    assert not re.match(username_match["$regex"], "bob", re.IGNORECASE)
    assert update["$set"]["is_active"] is False
    assert update["$set"]["updated_at"] > 0
    assert "is_admin" not in update["$set"]

    with patch("Backend.database.db._db", db):
        assert await MusicDB.deactivate_tokens_for_username("") == 0
    assert db.api_tokens.update_many.await_count == 1


@pytest.mark.asyncio
async def test_revoke_tokens_by_user_id_deactivates_and_purges_personal_tokens():
    db = _db_mock()
    db.api_tokens.update_many = AsyncMock(return_value=MagicMock(modified_count=2))
    db.api_tokens.delete_many = AsyncMock(return_value=MagicMock(deleted_count=2))

    with patch("Backend.database.db._db", db):
        revoked = await MusicDB.revoke_tokens_by_user_id("uid-123")

    assert revoked == 2
    expected = {"user_id": "uid-123", "is_personal": True}
    assert db.api_tokens.update_many.call_args.args[0] == expected
    assert db.api_tokens.update_many.call_args.args[1]["$set"]["is_active"] is False
    assert db.api_tokens.delete_many.call_args.args[0] == expected

    with patch("Backend.database.db._db", db):
        assert await MusicDB.revoke_tokens_by_user_id("") == 0
    assert db.api_tokens.update_many.await_count == 1
    assert db.api_tokens.delete_many.await_count == 1


@pytest.mark.asyncio
async def test_session_with_auth_token_remains_valid_for_matching_user():
    session = {
        "session_id": "sid",
        "username": "tester",
        "auth_token": "tok",
        "expires_at": time.time() + 600,
        "last_seen": time.time(),
    }
    with patch("Backend.database.db._db", MagicMock()), patch.object(
        MusicDB, "get_session", new_callable=AsyncMock, return_value=session
    ):
        assert await MusicDB.is_session_valid("sid", "TESTER", touch=False) is True
        assert await MusicDB.is_session_valid("sid", "someone-else", touch=False) is False


@pytest.mark.asyncio
async def test_scan_failure_state_round_trips_and_can_be_cleared():
    db = MagicMock()
    db.scan_failures.update_one = AsyncMock()
    # Deliberately include rows that only survive a broken query or projection:
    # future backoff, expired TTL, exhausted budget, permanent marker, and a
    # malformed id. The string id must be normalised by the mapping step.
    db.scan_failures.find = MagicMock(
        return_value=_cursor_mock([
            {"message_id": 9, "attempts": 1, "next_retry_at": 333.0, "expires_at": 2000.0},
            {"message_id": 4, "attempts": 2, "next_retry_at": 300.0, "expires_at": 2000.0},
            {"message_id": "42", "attempts": 0, "next_retry_at": 320.0, "expires_at": 2000.0},
            {"message_id": 5, "attempts": 1, "next_retry_at": 400.0, "expires_at": 2000.0},
            {"message_id": 6, "attempts": 1, "next_retry_at": 300.0, "expires_at": 330.0},
            {"message_id": 7, "attempts": 3, "next_retry_at": 300.0, "expires_at": 2000.0},
            {
                "message_id": 8,
                "attempts": 1,
                "next_retry_at": 300.0,
                "expires_at": 2000.0,
                "permanent_failure": True,
            },
            {"message_id": "bad", "attempts": 1, "next_retry_at": 300.0, "expires_at": 2000.0},
        ])
    )
    db.scan_failures.delete_one = AsyncMock(return_value=MagicMock(deleted_count=1))

    with patch("Backend.database.db._db", db):
        await MusicDB.record_scan_failure(77, 9, 3, 111.5)
        # A later scan replaces the retry state instead of starting over.
        await MusicDB.record_scan_failure(77, 9, 4, 333.0)
        due = await MusicDB.get_due_scan_failures(77, 334.0)
        await MusicDB.clear_scan_failure(77, 9)

    assert due == [
        {"message_id": 9, "attempts": 1},
        {"message_id": 4, "attempts": 2},
        {"message_id": 42, "attempts": 0},
    ]

    query, update = db.scan_failures.update_one.call_args.args
    assert query == {"channel_id": 77, "message_id": 9}
    assert db.scan_failures.update_one.call_args.kwargs["upsert"] is True
    stage = update[0]["$set"]
    assert stage["attempts"] == 4
    assert stage["next_retry_at"] == 333.0
    assert stage["expires_at"]["$cond"][2] > 333.0
    assert stage["created_at"]["$ifNull"][1] > 0
    assert "$unset" not in str(update)

    find_query, projection = db.scan_failures.find.call_args.args
    assert find_query == {
        "channel_id": 77,
        "next_retry_at": {"$lte": 334.0},
        "expires_at": {"$gt": 334.0},
        "permanent_failure": {"$ne": True},
        "$or": [
            {"attempts": {"$lt": 3}},
            {"attempts": {"$exists": False}},
        ],
    }
    assert projection == {
        "_id": 0,
        "message_id": 1,
        "attempts": 1,
        "next_retry_at": 1,
        "expires_at": 1,
        "permanent_failure": 1,
    }
    assert db.scan_failures.delete_one.call_args.args[0] == {
        "channel_id": 77, "message_id": 9
    }


@pytest.mark.asyncio
async def test_get_due_scan_failures_bounds_and_reports_retry_budget():
    db = _db_mock()
    cursor = _cursor_mock([
        {
            "message_id": 7,
            "attempts": 1,
            "next_retry_at": 900.0,
            "expires_at": 2000.0,
        },
        {
            "message_id": 3,
            "attempts": 2,
            "next_retry_at": 950.0,
            "expires_at": 2000.0,
        },
        {
            "message_id": 8,
            "attempts": 3,
            "next_retry_at": 800.0,
            "expires_at": 2000.0,
        },  # exhausted budget, filtered defensively
        {
            "message_id": 11,
            "attempts": 1,
            "next_retry_at": 1200.0,
            "expires_at": 2000.0,
        },  # backoff has not elapsed
        {
            "message_id": 12,
            "attempts": 1,
            "next_retry_at": 800.0,
            "expires_at": 900.0,
        },  # already expired
    ])
    db.scan_failures.find = MagicMock(return_value=cursor)

    with patch("Backend.database.db._db", db):
        due = await MusicDB.get_due_scan_failures(77, 1000.0, max_attempts=3)

    assert due == [
        {"message_id": 7, "attempts": 1},
        {"message_id": 3, "attempts": 2},
    ]
    query, projection = db.scan_failures.find.call_args.args
    assert query == {
        "channel_id": 77,
        "next_retry_at": {"$lte": 1000.0},
        "expires_at": {"$gt": 1000.0},
        "permanent_failure": {"$ne": True},
        "$or": [
            {"attempts": {"$lt": 3}},
            {"attempts": {"$exists": False}},
        ],
    }
    assert projection == {
        "_id": 0,
        "message_id": 1,
        "attempts": 1,
        "next_retry_at": 1,
        "expires_at": 1,
        "permanent_failure": 1,
    }
    cursor.sort.assert_called_once_with("next_retry_at", 1)
    cursor.limit.assert_called_once_with(500)
    cursor.to_list.assert_awaited_once_with(500)


@pytest.mark.asyncio
async def test_get_due_scan_failures_includes_legacy_rows_and_skips_bad_ids():
    db = _db_mock()
    cursor = _cursor_mock([
        {"message_id": "not-an-int"},  # malformed legacy row: skip, do not abort
        {"message_id": "42", "next_retry_at": 900.0, "expires_at": 2000.0},
        {
            "message_id": 5,
            "attempts": 1,
            "next_retry_at": 900.0,
            "expires_at": 2000.0,
        },
        {
            "message_id": 6,
            "attempts": 0,
            "next_retry_at": 1100.0,  # backoff not elapsed (re-checked in Python)
            "expires_at": 2000.0,
        },
        {
            "message_id": 7,
            "attempts": 0,
            "next_retry_at": 900.0,
            "expires_at": 999.0,  # expired (re-checked in Python)
        },
        {
            "message_id": 8,
            "attempts": 0,
            "next_retry_at": 900.0,
            "expires_at": 2000.0,
            "permanent_failure": True,
        },
    ])
    db.scan_failures.find = MagicMock(return_value=cursor)

    with patch("Backend.database.db._db", db):
        due = await MusicDB.get_due_scan_failures(77, 1000.0)

    assert due == [
        {"message_id": 42, "attempts": 0},
        {"message_id": 5, "attempts": 1},
    ]
    query, projection = db.scan_failures.find.call_args.args
    assert query["$or"] == [
        {"attempts": {"$lt": 3}},
        {"attempts": {"$exists": False}},
    ]
    assert projection["next_retry_at"] == 1
    assert projection["expires_at"] == 1


@pytest.mark.asyncio
async def test_mark_scan_failure_permanent_removes_ttl_and_excludes_from_due():
    db = _db_mock()
    db.scan_failures.update_one = AsyncMock()
    db.scan_failures.count_documents = AsyncMock(return_value=1)
    db.scan_failures.find = MagicMock(return_value=_cursor_mock([]))
    db.scan_failures.delete_many = AsyncMock()

    with patch("Backend.database.db._db", db):
        await MusicDB.mark_scan_failure_permanent(77, 9)
        # The module-level entry point used by callers outside MusicDB.
        assert await db_module.mark_scan_failure_permanent(77, 10) is None

    first, second = db.scan_failures.update_one.call_args_list
    assert first.args[0] == {"channel_id": 77, "message_id": 9}
    assert second.args[0] == {"channel_id": 77, "message_id": 10}
    for call_args in (first, second):
        update = call_args.args[1]
        assert update["$set"]["permanent_failure"] is True
        assert update["$unset"] == {"expires_at": ""}
        assert "expires_at" not in update["$set"]

    with patch("Backend.database.db._db", None):
        assert await MusicDB.mark_scan_failure_permanent(77, 9) is None
        assert await db_module.mark_scan_failure_permanent(77, 9) is None


@pytest.mark.asyncio
async def test_record_scan_failure_preserves_permanent_ttl_and_marker():
    db = _db_mock()
    db.scan_failures.update_one = AsyncMock()

    with patch("Backend.database.db._db", db):
        await MusicDB.record_scan_failure(77, 9, 5, 111.0)

    query, update = db.scan_failures.update_one.call_args.args
    assert query == {"channel_id": 77, "message_id": 9}
    assert db.scan_failures.update_one.call_args.kwargs["upsert"] is True
    stage = update[0]["$set"]
    assert stage["expires_at"]["$cond"][2] > 111.0

    # A retry must not re-add TTL to an existing permanent audit record.
    permanent = {"permanent_failure": True, "created_at": 10.0, "expires_at": None}
    after_retry = _apply_set_pipeline(update, permanent)
    assert "expires_at" not in after_retry
    assert after_retry["permanent_failure"] is True
    assert after_retry["created_at"] == 10.0
    assert after_retry["attempts"] == 5

    # Fresh failures still receive a bounded TTL window.
    fresh = _apply_set_pipeline(update, {})
    assert fresh["expires_at"] > 111.0
    assert "permanent_failure" not in fresh
    assert fresh["created_at"] > 0


@pytest.mark.asyncio
async def test_mark_scan_failure_permanent_prunes_oldest_records_beyond_cap():
    db = _db_mock()
    db.scan_failures.update_one = AsyncMock()
    excess = 2
    db.scan_failures.count_documents = AsyncMock(
        return_value=db_module.SCAN_FAILURE_MAX_PERMANENT + excess
    )
    cursor = _cursor_mock([{"_id": "old-1"}, {"_id": "old-2"}])
    db.scan_failures.find = MagicMock(return_value=cursor)
    db.scan_failures.delete_many = AsyncMock()

    with patch("Backend.database.db._db", db):
        await MusicDB.mark_scan_failure_permanent(77, 9)

    permanent_query = {"channel_id": 77, "permanent_failure": True}
    db.scan_failures.count_documents.assert_awaited_once_with(permanent_query)
    query, projection = db.scan_failures.find.call_args.args
    assert query == permanent_query
    assert projection == {"_id": 1}
    cursor.sort.assert_called_once_with("created_at", 1)
    cursor.limit.assert_called_once_with(excess)
    db.scan_failures.delete_many.assert_awaited_once_with(
        {"_id": {"$in": ["old-1", "old-2"]}}
    )

    # A channel below the cap must not issue a delete.
    db.scan_failures.delete_many.reset_mock()
    db.scan_failures.count_documents.return_value = db_module.SCAN_FAILURE_MAX_PERMANENT
    with patch("Backend.database.db._db", db):
        await MusicDB.mark_scan_failure_permanent(77, 10)
    db.scan_failures.delete_many.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_permanent_scan_failures_bounded_oldest_first_and_skips_bad_ids():
    db = _db_mock()
    cursor = _cursor_mock([
        {"message_id": "bad", "permanent_failure": True},
        {"message_id": "12", "permanent_failure": True},
        {"message_id": 7, "permanent_failure": True},
        {"message_id": 8, "permanent_failure": False},  # defensive re-check
        {"permanent_failure": True},  # missing id
        {"message_id": None, "permanent_failure": True},
    ])
    db.scan_failures.find = MagicMock(return_value=cursor)

    with patch("Backend.database.db._db", db):
        ids = await MusicDB.get_permanent_scan_failures(77)
        assert await MusicDB.get_permanent_scan_failures("not-a-channel") == []

    assert ids == [12, 7]
    query, projection = db.scan_failures.find.call_args.args
    assert query == {"channel_id": 77, "permanent_failure": True}
    assert projection == {"_id": 0, "message_id": 1, "permanent_failure": 1}
    cursor.sort.assert_called_once_with("created_at", 1)
    cursor.limit.assert_called_once_with(db_module.SCAN_FAILURE_MAX_PERMANENT)
    cursor.to_list.assert_awaited_once_with(db_module.SCAN_FAILURE_MAX_PERMANENT)

    with patch("Backend.database.db._db", None):
        assert await MusicDB.get_permanent_scan_failures(77) == []


@pytest.mark.asyncio
async def test_scan_failure_helpers_no_op_when_database_is_uninitialized():
    with patch("Backend.database.db._db", None):
        assert await MusicDB.record_scan_failure(1, 2, 1, 3.0) is None
        assert await MusicDB.get_due_scan_failures(1, 3.0) == []
        assert await MusicDB.get_permanent_scan_failures(1) == []
        assert await db_module.get_permanent_scan_failures(1) == []
        assert await MusicDB.mark_scan_failure_permanent(1, 2) is None
        assert await MusicDB.clear_scan_failure(1, 2) is None


@pytest.mark.asyncio
async def test_mutations_fail_safe_when_database_is_uninitialized():
    with patch("Backend.database.db._db", None):
        assert await MusicDB.update_user("alice", {"password": "new-pass"}) is False
        assert await MusicDB.delete_user_sessions("alice") == 0
        assert await MusicDB.revoke_admin_tokens("alice") == 0
        assert await MusicDB.deactivate_tokens_for_username("alice") == 0
        assert await MusicDB.revoke_tokens_by_user_id("uid-123") == 0
        assert await MusicDB.delete_session("sid") is False
        await MusicDB.touch_session("sid", "alice")
        assert await MusicDB.record_token_usage("tok", 100, reserved_bytes=200) is None
        assert await MusicDB.record_token_usage(
            "tok", 100, reserved_bytes=200, reserved_at=time.time()
        ) is None
        assert await MusicDB.record_token_usage(
            "tok", 100, settlement_id="settle-1"
        ) is None
        assert await MusicDB.check_and_reserve_token_quota("tok", 100) == (False, "invalid_token")

    # The usage helpers must not even try to resolve a token without a database.
    with patch("Backend.database.db._db", None), patch.object(
        MusicDB, "get_api_token", new_callable=AsyncMock, return_value=_token_doc()
    ) as get_token:
        await MusicDB.record_token_usage("tok", 0, reserved_bytes=1024)
        await MusicDB.record_token_usage("tok", 0, reserved_bytes=1024, settlement_id="sid")
        assert await MusicDB.check_and_reserve_token_quota("tok", 1024) == (False, "invalid_token")
    assert get_token.await_count == 0


@pytest.mark.asyncio
async def test_clear_scan_failures_scopes_permanent_records_and_fails_closed():
    db = _scan_and_user_db_mock()

    with patch("Backend.database.db._db", db):
        assert await MusicDB.clear_scan_failures(77) == 7
        assert db.scan_failures.delete_many.await_args.args[0] == {"channel_id": 77}

        assert await MusicDB.clear_scan_failures(77, include_permanent=False) == 7
        assert db.scan_failures.delete_many.await_args.args[0] == {
            "channel_id": 77,
            "permanent_failure": {"$ne": True},
        }

        assert await db_module.clear_scan_failures() == 7
        assert db.scan_failures.delete_many.await_args.args[0] == {}

    with patch("Backend.database.db._db", None):
        assert await MusicDB.clear_scan_failures() == 0
        assert await db_module.clear_scan_failures(77) == 0

    assert db.scan_failures.delete_many.await_count == 3


@pytest.mark.asyncio
async def test_clear_scan_database_clears_permanent_failures_for_both_scopes():
    db = _scan_and_user_db_mock()

    with patch("Backend.database.db._db", db), patch.object(
        MusicDB, "clear_scan_failures", new_callable=AsyncMock, return_value=7
    ) as clear_failures:
        scoped = await MusicDB.clear_scan_database(channel_id=77)
        assert scoped["cleared_scope"] == "channel_77"
        assert scoped["deleted_tracks"] == 1
        clear_failures.assert_awaited_once_with(77, include_permanent=True)

        entire = await MusicDB.clear_scan_database()
        assert entire["cleared_scope"] == "all"
        assert entire["deleted_tracks"] == 1
        assert clear_failures.await_args_list == [
            call(77, include_permanent=True),
            call(include_permanent=True),
        ]


@pytest.mark.asyncio
async def test_delete_user_purges_tokens_with_variant_owner_spelling():
    db = _scan_and_user_db_mock()

    with patch("Backend.database.db._db", db), patch.object(
        MusicDB, "_avatar_bucket", side_effect=RuntimeError("no gridfs")
    ):
        assert await MusicDB.delete_user(" Bob ") is True

    db.users.delete_one.assert_awaited_once_with({"username": "bob"})
    username_match = db.api_tokens.delete_many.await_args.args[0]["username"]
    assert username_match["$options"] == "i"
    for owner in ("Bob", " BOB ", "bob", "  bob  "):
        assert re.match(username_match["$regex"], owner, re.IGNORECASE)
    for owner in ("bobby", "robert", "bob-2"):
        assert not re.match(username_match["$regex"], owner, re.IGNORECASE)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (True, True),
        (False, False),
        (1, True),
        (0, False),
        (2, True),
        ("true", True),
        (" FALSE ", False),
        ("Yes", True),
        ("no", False),
        ("ON", True),
        ("off", False),
        ("1", True),
        ("0", False),
        (None, False),
        ("", False),
        ("maybe", False),
        ({}, False),
    ],
)
async def test_update_user_normalizes_admin_role_on_every_write(value, expected):
    db = _scan_and_user_db_mock()

    with patch("Backend.database.db._db", db):
        ok = await MusicDB.update_user(
            "Alice", {"adminRole": value, "email": "alice@example.test"}
        )

    assert ok is True
    stored = db.users.update_one.await_args.args[1]["$set"]
    assert stored["adminRole"] is expected
    assert stored["email"] == "alice@example.test"
    assert "adminRole" not in db.users.update_one.await_args.kwargs

    # An unrelated update must not silently rewrite the role.
    with patch("Backend.database.db._db", db):
        await MusicDB.update_user("alice", {"email": "other@example.test"})
    assert "adminRole" not in db.users.update_one.await_args.args[1]["$set"]


@pytest.mark.asyncio
async def test_admin_session_roleless_doc_uses_normalized_effective_admin():
    async def verdict(
        user_doc,
        *,
        username="env-admin",
        admin_username=None,
        config_admin=" Env-Admin ",
    ):
        session = {
            "session_id": "sid",
            "username": username,
            "is_admin": True,
            "expires_at": time.time() + 600,
            "last_seen": time.time(),
        }
        with patch("Backend.database.db._db", MagicMock()), patch.object(
            MusicDB, "get_session", new_callable=AsyncMock, return_value=session
        ), patch.object(
            MusicDB, "get_user", new_callable=AsyncMock, return_value=user_doc
        ), patch.object(Config, "SUBSONIC_USER", config_admin):
            return await MusicDB.is_session_valid(
                "sid",
                username,
                touch=False,
                expected_admin=True,
                admin_username=admin_username,
            )

    # A document without adminRole means "no local override", not "deny".
    assert await verdict({"username": "env-admin"}) is True
    assert await verdict({}, admin_username=" Env-Admin ") is True
    assert await verdict({"adminRole": True}, admin_username="someone-else") is True

    # An explicit role is authoritative, including legacy string values.
    assert await verdict({"adminRole": False}, admin_username=" ENV-ADMIN ") is False
    assert await verdict({"adminRole": "false"}, admin_username=" env-admin ") is False

    # Docless or non-effective accounts must never inherit admin.
    assert await verdict(None, admin_username=" Env-Admin ") is True
    assert await verdict(None, admin_username="someone-else") is False
    assert await verdict(None, username="bob", admin_username="env-admin") is False
    assert await verdict({"username": "bob"}, username="bob", admin_username="env-admin") is False

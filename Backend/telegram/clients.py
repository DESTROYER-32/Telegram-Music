import asyncio
import time
from typing import Any, Dict, List, Optional, Set, Tuple
from pyrogram import Client

from Backend.config import Config
from Backend.logger import LOGGER
from Backend.telegram.bot import StreamBot

DEFAULT_MAX_HELPER_BOTS = 32

# A hung scan must not be able to keep a revoked/changed bot token alive
# forever. Pending swaps are force-applied after this hold even if streams are
# still in flight; transient reload failures back off exponentially.
PENDING_RELOAD_MAX_HOLD_SECONDS = 300.0
# Detached marks inherit that same deadline. After it passes, an abandoned
# generation can no longer hold a replacement client "busy" forever.
DETACHED_WORKLOAD_MAX_HOLD_SECONDS = PENDING_RELOAD_MAX_HOLD_SECONDS
PENDING_RELOAD_RETRY_BASE_SECONDS = 0.5
PENDING_RELOAD_RETRY_MAX_SECONDS = 30.0

# Registry of bot clients: index 0 is always the primary StreamBot
multi_clients: Dict[int, Client] = {}
work_loads: Dict[int, int] = {}
# Owner-scoped marks back ``work_loads``. A forced token swap detaches the old
# generation's marks so its ``finally`` release cannot decrement the
# replacement client's count; detached marks still keep the replacement busy
# until the abandoned scan actually releases them.
_workload_marks: Dict[int, Dict[str, int]] = {}
_detached_workload_marks: Dict[int, Dict[str, int]] = {}
# Last time each detached owner was acquired or released. Used to expire marks
# left behind by an abandoned generation after a forced token swap.
_detached_workload_since: Dict[int, Dict[str, float]] = {}
client_dc_map: Dict[int, Optional[int]] = {}
client_failures: Dict[int, int] = {}
client_tokens: Dict[int, str] = {}

_rr_counter: int = 0
_pool_lock = asyncio.Lock()

# Tokens that could not be applied yet because the old client still has live
# streams. Kept separately from client_tokens so the configured replacement is
# remembered and applied as soon as the workload drains.
# None means "stop this client once its streams drain" (token was removed).
_pending_token_reloads: Dict[int, Optional[str]] = {}
# When each pending swap was first deferred, for the bounded-hold safeguard.
_pending_reload_since: Dict[int, float] = {}
_pending_reload_task: Optional[asyncio.Task] = None
_pending_reload_wakeup: Optional[asyncio.Event] = None
# Set by shutdown handling (or tests) so a watcher cancelled while the service
# is stopping does not immediately spawn a replacement.
_reload_shutdown: bool = False


def _normalize_tokens(tokens: Any) -> List[str]:
    """Validate, de-duplicate and bound the configured helper bot tokens."""
    if not isinstance(tokens, (list, tuple)):
        LOGGER.warning("Ignoring invalid multi_tokens configuration (expected a list of strings)")
        return []

    try:
        configured = int(getattr(Config, "MAX_HELPER_BOTS", DEFAULT_MAX_HELPER_BOTS))
    except (TypeError, ValueError):
        configured = DEFAULT_MAX_HELPER_BOTS
    max_clients = max(1, min(DEFAULT_MAX_HELPER_BOTS, configured))

    primary_token = (Config.BOT_TOKEN or "").strip()
    cleaned: List[str] = []
    seen = set()
    for token in tokens:
        if not isinstance(token, str):
            LOGGER.warning("Ignoring non-string helper bot token in multi_tokens")
            continue
        token = token.strip()
        if not token or token in seen or token == primary_token:
            continue
        seen.add(token)
        cleaned.append(token)
        if len(cleaned) >= max_clients:
            LOGGER.warning(f"multi_tokens capped at {max_clients} helper bots")
            break
    return cleaned


async def start_client(client_id: int, token: str) -> Optional[Client]:
    """Start an auxiliary helper bot client."""
    client: Optional[Client] = None
    started = False
    try:
        LOGGER.info(f"Starting Auxiliary Helper Bot Client #{client_id}...")
        client = Client(
            name=f"tg_music_helper_{client_id}",
            api_id=Config.API_ID,
            api_hash=Config.API_HASH,
            bot_token=token.strip(),
            sleep_threshold=60,
            no_updates=True,
            in_memory=True,
        )
        await client.start()
        started = True
        me = await client.get_me()

        try:
            dc_id = await client.storage.dc_id()
        except Exception:
            dc_id = None

        client_dc_map[client_id] = dc_id
        # A replacement inherits marks detached from the old client: a forced
        # swap must not make an in-flight fetch look idle.
        work_loads[client_id] = _detached_workload_total(client_id)
        client_failures[client_id] = 0
        client_tokens[client_id] = token.strip()
        multi_clients[client_id] = client

        LOGGER.info(f"Helper Bot #{client_id} started: @{me.username} (DC {dc_id})")
        return client
    except BaseException as e:
        # Anything raised after client.start() (including CancelledError) leaves
        # a live session behind; stop it before giving up or propagating.
        if started and client is not None:
            try:
                await client.stop()
            except Exception as stop_exc:
                LOGGER.warning(
                    f"Error stopping half-initialized Helper Bot #{client_id}: {stop_exc}"
                )
        if isinstance(e, asyncio.CancelledError) or not isinstance(e, Exception):
            raise
        LOGGER.error(f"Failed to start Helper Bot #{client_id}: {e}", exc_info=True)
        return None


async def stop_client(client_id: int) -> None:
    """Stop an auxiliary bot client and clean up registries."""
    client = multi_clients.pop(client_id, None)
    # Active marks belong to the stopped generation. Detached marks are kept:
    # the old scan still needs to release them without touching a replacement.
    _workload_marks.pop(client_id, None)
    work_loads.pop(client_id, None)
    client_dc_map.pop(client_id, None)
    client_failures.pop(client_id, None)
    client_tokens.pop(client_id, None)

    if client:
        try:
            await client.stop()
            LOGGER.info(f"Stopped Helper Bot #{client_id}")
        except Exception as e:
            LOGGER.warning(f"Error stopping Helper Bot #{client_id}: {e}")


async def initialize_clients(extra_tokens: Optional[List[str]] = None) -> None:
    """Initialize primary StreamBot as client 0, then start any secondary bots."""
    # Register primary bot as client 0
    multi_clients[0] = StreamBot
    work_loads[0] = 0
    client_failures[0] = 0
    try:
        main_dc = await StreamBot.storage.dc_id()
        client_dc_map[0] = main_dc
        LOGGER.info(f"Primary StreamBot registered in pool on DC {main_dc}")
    except Exception as e:
        client_dc_map[0] = None
        LOGGER.warning(f"Could not get DC for primary StreamBot: {e}")

    tokens = extra_tokens or []
    if not tokens:
        # Also check MongoDB settings
        from Backend.database.db import MusicDB
        try:
            settings = await MusicDB.get_settings()
            tokens = settings.get("multi_tokens", [])
        except Exception:
            tokens = []

    clean_tokens = _normalize_tokens(tokens)
    if not clean_tokens:
        LOGGER.info("No secondary helper bots configured. Running with primary bot only.")
        return

    LOGGER.info(f"Initializing {len(clean_tokens)} secondary helper bot(s)...")
    tasks = [start_client(i + 1, tok) for i, tok in enumerate(clean_tokens)]
    await asyncio.gather(*tasks, return_exceptions=True)
    LOGGER.info(f"Multi-bot client pool ready with {len(multi_clients)} active client(s).")


def _desired_tokens() -> List[str]:
    """Rebuild the configured token list, including any deferred replacements."""
    tokens: List[str] = []
    for idx in sorted(set(client_tokens) | set(_pending_token_reloads)):
        if idx == 0:
            continue
        token = (
            _pending_token_reloads[idx]
            if idx in _pending_token_reloads
            else client_tokens.get(idx)
        )
        if token:
            tokens.append(token)
    return tokens


def _expire_detached_workloads(
    client_id: Optional[int] = None, now: Optional[float] = None
) -> None:
    """Drop detached marks that have gone quiet within the forced-swap deadline.

    A forced swap lets an old generation release marks against a detached
    bucket so it cannot decrement the replacement's active count. If that
    generation hangs or dies without releasing, the marks must not pin the
    replacement client as busy forever.
    """
    current = time.monotonic() if now is None else now
    ids = [int(client_id)] if client_id is not None else list(_detached_workload_marks)
    for cid in ids:
        marks = _detached_workload_marks.get(cid)
        if not marks:
            _detached_workload_since.pop(cid, None)
            continue
        since = _detached_workload_since.setdefault(cid, {})
        for owner in list(marks):
            marked_at = since.get(owner)
            if marked_at is None:
                since[owner] = current
                continue
            if current - marked_at < DETACHED_WORKLOAD_MAX_HOLD_SECONDS:
                continue
            dropped = marks.pop(owner, 0)
            since.pop(owner, None)
            if dropped > 0:
                work_loads[cid] = max(0, work_loads.get(cid, 0) - dropped)
        if not marks:
            _detached_workload_marks.pop(cid, None)
            _detached_workload_since.pop(cid, None)


def _detached_workload_total(client_id: int) -> int:
    """Marks a replacement must keep while the old generation finishes."""
    cid = int(client_id)
    _expire_detached_workloads(cid)
    return sum(_detached_workload_marks.get(cid, {}).values())


def _detach_client_workloads(client_id: int) -> None:
    """Transfer held marks out of a client that is being force-stopped.

    The stopped generation keeps releasing its own marks, but after the swap
    those releases apply to the detached bucket instead of the replacement's
    active marks. ``work_loads`` still reports the held count so a pending
    change cannot be mistaken for an idle client mid-fetch.
    """
    cid = int(client_id)
    _expire_detached_workloads(cid)
    active = _workload_marks.pop(cid, {})
    if active:
        detached = _detached_workload_marks.setdefault(cid, {})
        since = _detached_workload_since.setdefault(cid, {})
        marked_at = time.monotonic()
        for owner, count in active.items():
            detached[owner] = detached.get(owner, 0) + count
            since[owner] = marked_at
    work_loads[cid] = _detached_workload_total(cid)


def mark_client_busy(client_id: int, owner: Optional[str] = None) -> None:
    """Record one in-flight operation on a client.

    Deferred token reloads use ``work_loads`` to decide when it is safe to stop
    a helper bot, so every long-running client operation must be visible here.
    ``owner`` scopes the mark to a scan generation; a mark re-taken by an
    abandoned generation after a forced swap stays in the detached bucket.
    """
    cid = int(client_id)
    key = owner or "legacy"
    _expire_detached_workloads(cid)
    detached = _detached_workload_marks.get(cid)
    if detached is not None and key in detached:
        detached[key] += 1
        _detached_workload_since.setdefault(cid, {})[key] = time.monotonic()
    else:
        active = _workload_marks.setdefault(cid, {})
        active[key] = active.get(key, 0) + 1
    work_loads[cid] = work_loads.get(cid, 0) + 1


def mark_client_idle(client_id: int, owner: Optional[str] = None) -> None:
    """Release one in-flight operation, never letting the count go negative.

    An owner that no longer holds a mark (for example after a forced swap)
    must not decrement a replacement client's count.
    """
    cid = int(client_id)
    key = owner or "legacy"
    _expire_detached_workloads(cid)
    released = False
    for bucket in (_workload_marks, _detached_workload_marks):
        marks = bucket.get(cid)
        if marks and marks.get(key, 0) > 0:
            marks[key] -= 1
            if marks[key] == 0:
                marks.pop(key, None)
                if bucket is _detached_workload_marks:
                    since = _detached_workload_since.get(cid)
                    if since is not None:
                        since.pop(key, None)
                        if not since:
                            _detached_workload_since.pop(cid, None)
            if not marks:
                bucket.pop(cid, None)
            released = True
            break
    if owner is not None and not released:
        return
    work_loads[cid] = max(0, work_loads.get(cid, 0) - 1)


def _wake_pending_reload() -> None:
    if _pending_reload_wakeup is not None:
        _pending_reload_wakeup.set()


def _forget_pending(client_id: int) -> None:
    _pending_token_reloads.pop(client_id, None)
    _pending_reload_since.pop(client_id, None)


def mark_reload_shutdown() -> None:
    """Stop deferred reloads before the service tears its event loop down."""
    global _reload_shutdown
    _reload_shutdown = True
    _wake_pending_reload()
    task = _pending_reload_task
    if task is not None and not task.done():
        # Cancel the watcher here rather than leaving it for asyncio.run()'s
        # final task sweep, where a cancelled watcher used to spawn an orphan.
        task.cancel()


def _loop_is_closing() -> bool:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return True
    checker = getattr(loop, "is_closing", None) or getattr(loop, "is_closed", None)
    if checker is not None and checker():
        return True
    return bool(getattr(loop, "_stopping", False))


def _loop_is_tearing_down(current: Optional[asyncio.Task]) -> bool:
    """Detect a loop-wide cancellation (as done by ``asyncio.run`` shutdown).

    A watcher cancelled on its own still gets replaced. When the loop is
    tearing down every remaining task is being cancelled too, so spawning a
    replacement would only create another orphan task.
    """
    if current is None:
        return False
    cancelling = getattr(current, "cancelling", None)
    if not callable(cancelling) or cancelling() == 0:
        return False
    try:
        others = [t for t in asyncio.all_tasks() if t is not current and not t.done()]
    except RuntimeError:
        return True
    if not others:
        return True
    return all(getattr(t, "cancelling", lambda: 0)() > 0 for t in others)


def _schedule_pending_reload() -> None:
    """Watch deferred token swaps and apply them when their workload is free."""
    global _pending_reload_task, _pending_reload_wakeup
    # A watcher cancelled during shutdown must never spawn a replacement.
    if _reload_shutdown or not _pending_token_reloads:
        return
    if _pending_reload_task is not None and not _pending_reload_task.done():
        # A watcher already exists; wake it so newly queued entries are checked
        # immediately instead of waiting for the polling timeout.
        _wake_pending_reload()
        return
    wakeup = asyncio.Event()
    _pending_reload_wakeup = wakeup

    async def _wait_for_idle() -> None:
        global _pending_reload_task, _pending_reload_wakeup
        failures = 0
        try:
            while _pending_token_reloads:
                now = time.monotonic()
                _expire_detached_workloads(now=now)
                for cid in list(_pending_token_reloads):
                    _pending_reload_since.setdefault(cid, now)
                expired = {
                    cid for cid, since in _pending_reload_since.items()
                    if cid in _pending_token_reloads
                    and now - since >= PENDING_RELOAD_MAX_HOLD_SECONDS
                }
                if all(work_loads.get(cid, 0) <= 0 for cid in _pending_token_reloads) or expired:
                    if expired:
                        LOGGER.warning(
                            "Deferred helper bot change held for over %.0fs on client(s) %s; "
                            "forcing token change/revocation despite active streams.",
                            PENDING_RELOAD_MAX_HOLD_SECONDS,
                            sorted(expired),
                        )
                    try:
                        if expired:
                            await reload_multi_token_clients(
                                _desired_tokens(), force_ids=expired
                            )
                        else:
                            # Keep the original call shape for normal reloads.
                            await reload_multi_token_clients(_desired_tokens())
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        # Keep the pending entries and retry with capped
                        # exponential backoff: a transient store/start failure
                        # must neither abandon the swap nor spin in a hot loop.
                        failures += 1
                        delay = min(
                            PENDING_RELOAD_RETRY_BASE_SECONDS * (2 ** min(failures - 1, 8)),
                            PENDING_RELOAD_RETRY_MAX_SECONDS,
                        )
                        LOGGER.warning(
                            f"Deferred client reload failed (attempt {failures}): {e}; "
                            f"keeping pending token changes and retrying in {delay:.1f}s."
                        )
                        wakeup.clear()
                        try:
                            await asyncio.wait_for(wakeup.wait(), timeout=delay)
                        except asyncio.TimeoutError:
                            pass
                        continue
                    failures = 0
                    # A reload can leave *new* deferred entries behind (for
                    # example when a replacement failed to start). Back off
                    # instead of spinning, then let the finally block install
                    # a replacement watcher.
                    if _pending_token_reloads:
                        failures += 1
                        delay = min(
                            PENDING_RELOAD_RETRY_BASE_SECONDS * (2 ** min(failures - 1, 8)),
                            PENDING_RELOAD_RETRY_MAX_SECONDS,
                        )
                        LOGGER.warning(
                            f"Deferred client reload still has pending token changes; "
                            f"retrying in {delay:.1f}s."
                        )
                        wakeup.clear()
                        try:
                            await asyncio.wait_for(wakeup.wait(), timeout=delay)
                        except asyncio.TimeoutError:
                            pass
                    return
                wakeup.clear()
                try:
                    # Workloads are decremented in the streamer and by the
                    # scanner; this poll is the fallback when no new
                    # reload/settings change occurs.
                    await asyncio.wait_for(wakeup.wait(), timeout=0.5)
                except asyncio.TimeoutError:
                    pass
        finally:
            if _pending_reload_wakeup is wakeup:
                _pending_reload_wakeup = None
            current = asyncio.current_task()
            if _pending_reload_task is current:
                _pending_reload_task = None
            # Never exit with orphaned pending tokens, including when this
            # watcher was cancelled. Only a real shutdown (explicit flag, a
            # closing loop, or loop-wide cancellation) suppresses the
            # replacement; `_schedule_pending_reload` refuses to create a
            # second live watcher.
            if (
                _pending_token_reloads
                and not _reload_shutdown
                and not _loop_is_closing()
                and not _loop_is_tearing_down(current)
            ):
                _schedule_pending_reload()
            elif not _pending_token_reloads:
                _pending_reload_since.clear()

    _pending_reload_task = asyncio.create_task(_wait_for_idle())


async def reload_multi_token_clients(
    new_tokens: List[str], *, force_ids: Optional[Set[int]] = None
) -> List[Dict[str, Any]]:
    """Hot-reload helper bots when tokens are updated in settings.

    ``force_ids`` marks deferred changes whose hold time expired; those clients
    are stopped even with live streams so a revoked token cannot be kept alive
    by a hung scan.
    """
    forced = {int(cid) for cid in (force_ids or ())}
    async with _pool_lock:
        _expire_detached_workloads()
        clean_new = {i + 1: tok for i, tok in enumerate(_normalize_tokens(new_tokens))}
        current_ids = set(k for k in multi_clients.keys() if k != 0)

        # Stop bots whose tokens were removed/changed or which are no longer
        # connected, but never tear down a client with streams in flight.
        to_stop = []
        for cid in current_ids:
            desired = clean_new.get(cid)
            active_work = work_loads.get(cid, 0) > 0
            token_changed = desired is None or client_tokens.get(cid) != desired
            connected = getattr(multi_clients.get(cid), "is_connected", False)
            if token_changed or not connected:
                if active_work and cid not in forced:
                    # Remember the replacement (or removal) instead of tearing
                    # down a client with live streams. It is applied by the
                    # deferred watcher once the workload reaches zero, or when
                    # the bounded hold expires.
                    if cid not in _pending_token_reloads:
                        _pending_reload_since[cid] = time.monotonic()
                    _pending_token_reloads[cid] = desired
                    LOGGER.warning(
                        f"Helper Bot #{cid} still has {work_loads[cid]} active stream(s); "
                        "deferring token change until playback finishes."
                    )
                    continue
                to_stop.append(cid)
                # Keep any deferred entry until the replacement actually
                # starts; ``start_client`` swallows failures and returns None.
            else:
                # Token is back in sync (or an earlier reload was applied).
                _forget_pending(cid)

        for cid in to_stop:
            if cid in forced:
                # The old scan keeps its marks, but they must be released
                # against a detached bucket, not the replacement's count.
                _detach_client_workloads(cid)
            await stop_client(cid)

        # Re-check deferred replacements: a workload may have drained while
        # this reload was processing another client.
        for cid, desired in list(_pending_token_reloads.items()):
            if cid not in multi_clients:
                continue
            if clean_new.get(cid) != desired:
                _forget_pending(cid)
            elif work_loads.get(cid, 0) <= 0 or cid in forced:
                if cid in forced:
                    _detach_client_workloads(cid)
                await stop_client(cid)

        # Start newly added bots and replacements for stopped slots. This also
        # covers index shifts: a token that moved to a lower index is started
        # in its new slot instead of being lost.
        to_start = {cid: tok for cid, tok in clean_new.items() if cid not in multi_clients}
        for cid, tok in to_start.items():
            # Never start a duplicate live client for a token still held by an
            # old busy slot waiting to drain.
            if any(
                other_cid != cid and client_tokens.get(other_cid) == tok
                for other_cid in multi_clients
            ):
                if cid not in _pending_token_reloads:
                    _pending_reload_since[cid] = time.monotonic()
                _pending_token_reloads[cid] = tok
                LOGGER.warning(
                    f"Helper Bot #{cid} token is still active in another draining slot; "
                    "deferring start until the old slot stops."
                )
                continue
            client = await start_client(cid, tok)
            # Test doubles sometimes register a client without returning it;
            # a registered client is a successful start either way.
            if client is not None or cid in multi_clients:
                _forget_pending(cid)
                if cid in _detached_workload_marks:
                    work_loads[cid] = _detached_workload_total(cid)
            else:
                # A failed start must not consume the configured replacement:
                # remember the newest token so the watcher can retry it.
                if cid not in _pending_token_reloads:
                    _pending_reload_since[cid] = time.monotonic()
                _pending_token_reloads[cid] = tok
                LOGGER.warning(
                    f"Helper Bot #{cid} replacement failed to start; keeping the "
                    "pending token change for a later retry."
                )

        # Drop stale pending entries for tokens no longer configured, but keep
        # deferred removals (desired is None) for clients that are still alive:
        # those must be applied by the watcher when their workload drains.
        for cid, desired in list(_pending_token_reloads.items()):
            if cid in clean_new or (desired is None and cid in multi_clients):
                continue
            _forget_pending(cid)

        if _pending_token_reloads:
            _schedule_pending_reload()
        _wake_pending_reload()
        return get_clients_status()


def select_best_client(target_dc: int = 0) -> Tuple[int, Client]:
    """
    Pick the best bot client for a given media DC:
    Prefers a bot whose main session is on the same DC, with least workload.
    """
    global _rr_counter

    if not multi_clients:
        return 0, StreamBot

    def _score(idx: int) -> int:
        return work_loads.get(idx, 0) + 3 * client_failures.get(idx, 0)

    # 1. Connected clients matching target DC
    matching = [
        idx for idx, dc in client_dc_map.items()
        if dc == target_dc and idx in multi_clients and getattr(multi_clients[idx], "is_connected", False)
    ]
    if not matching:
        matching = [
            idx for idx, c in multi_clients.items()
            if getattr(c, "is_connected", False)
        ]

    if not matching:
        return 0, StreamBot

    min_score = min(_score(i) for i in matching)
    tied = sorted(i for i in matching if _score(i) == min_score)
    selected = tied[_rr_counter % len(tied)]
    _rr_counter = (_rr_counter + 1) % max(len(multi_clients), 1)

    return selected, multi_clients.get(selected, StreamBot)


def get_clients_status() -> List[Dict[str, Any]]:
    """Return status of all clients in the pool for admin dashboard."""
    status = []
    for idx, client in multi_clients.items():
        me = getattr(client, "me", None)
        status.append({
            "client_index": idx,
            "is_primary": idx == 0,
            "username": f"@{me.username}" if me else f"Client #{idx}",
            "dc_id": client_dc_map.get(idx),
            "workload": work_loads.get(idx, 0),
            "is_connected": getattr(client, "is_connected", False),
        })
    return status

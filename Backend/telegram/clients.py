import asyncio
from typing import Any, Dict, List, Optional, Tuple
from pyrogram import Client

from Backend.config import Config
from Backend.logger import LOGGER
from Backend.telegram.bot import StreamBot

DEFAULT_MAX_HELPER_BOTS = 32

# Registry of bot clients: index 0 is always the primary StreamBot
multi_clients: Dict[int, Client] = {}
work_loads: Dict[int, int] = {}
client_dc_map: Dict[int, Optional[int]] = {}
client_failures: Dict[int, int] = {}
client_tokens: Dict[int, str] = {}

_rr_counter: int = 0
_pool_lock = asyncio.Lock()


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
        me = await client.get_me()

        try:
            dc_id = await client.storage.dc_id()
        except Exception:
            dc_id = None

        client_dc_map[client_id] = dc_id
        work_loads[client_id] = 0
        client_failures[client_id] = 0
        client_tokens[client_id] = token.strip()
        multi_clients[client_id] = client

        LOGGER.info(f"Helper Bot #{client_id} started: @{me.username} (DC {dc_id})")
        return client
    except Exception as e:
        LOGGER.error(f"Failed to start Helper Bot #{client_id}: {e}", exc_info=True)
        return None


async def stop_client(client_id: int) -> None:
    """Stop an auxiliary bot client and clean up registries."""
    client = multi_clients.pop(client_id, None)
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


async def reload_multi_token_clients(new_tokens: List[str]) -> List[Dict[str, Any]]:
    """Hot-reload helper bots when tokens are updated in settings."""
    async with _pool_lock:
        clean_new = {i + 1: tok for i, tok in enumerate(_normalize_tokens(new_tokens))}
        current_ids = set(k for k in multi_clients.keys() if k != 0)

        # Stop bots whose tokens were removed/changed or which are no longer
        # connected, but never tear down a client with streams in flight.
        to_stop = []
        for cid in current_ids:
            active_work = work_loads.get(cid, 0) > 0
            token_changed = (
                cid not in clean_new or client_tokens.get(cid) != clean_new[cid]
            )
            connected = getattr(multi_clients.get(cid), "is_connected", False)
            if active_work:
                LOGGER.warning(
                    f"Helper Bot #{cid} still has {work_loads[cid]} active stream(s); "
                    "deferring client restart to avoid breaking playback."
                )
                continue
            if token_changed or not connected:
                to_stop.append(cid)

        for cid in to_stop:
            await stop_client(cid)

        # Start newly added bots
        to_start = {cid: tok for cid, tok in clean_new.items() if cid not in multi_clients}
        for cid, tok in to_start.items():
            await start_client(cid, tok)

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

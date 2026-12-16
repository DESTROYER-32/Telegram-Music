import hashlib
import hmac
import time
from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple
from Backend.config import Config, validate_subsonic_password_strength
from Backend.logger import LOGGER
from Backend.security import (
    PASSWORD_HASH_ITERATIONS,
    decrypt_secret,
    is_hashed_password,
    password_needs_upgrade,
    verify_password,
)
from Backend.streaming.analytics import is_loopback_exempt_ip
from Backend.streaming.utils import LRUCache

# In-memory failure tracking for IP rate limiting: ip -> list of failure timestamps
_FAILED_ATTEMPTS: Dict[str, List[float]] = defaultdict(list)
_MAX_FAILURES = 10
_WINDOW_SECONDS = 180  # 3 minutes
# A hard ceiling stops an unauthenticated caller with a rotating source IP from
# growing this map without bound. Dict insertion order doubles as LRU order:
# every new failure reinserts the IP, so evicting the first key drops the least
# recently used entry.
_MAX_TRACKED_IPS = 4096
# Sweeping the whole map on every request would make auth O(distinct IPs), so
# stale entries are removed globally at most once per this interval.
_FAILURE_PRUNE_INTERVAL_SECONDS = 60.0
_last_failure_prune: Optional[float] = None


def _evict_excess_failed_attempts() -> None:
    """Keep the failure map bounded, dropping least-recently-used IPs first."""
    while len(_FAILED_ATTEMPTS) > _MAX_TRACKED_IPS:
        oldest = next(iter(_FAILED_ATTEMPTS), None)
        if oldest is None:
            break
        _FAILED_ATTEMPTS.pop(oldest, None)


def _prune_failed_attempts(now: float) -> None:
    """Forget failure history that can no longer trigger rate limiting."""
    global _last_failure_prune
    if (
        _last_failure_prune is not None
        and now - _last_failure_prune < _FAILURE_PRUNE_INTERVAL_SECONDS
    ):
        return
    _last_failure_prune = now
    cutoff = now - _WINDOW_SECONDS
    for ip in list(_FAILED_ATTEMPTS):
        recent = [timestamp for timestamp in _FAILED_ATTEMPTS.get(ip, ()) if timestamp > cutoff]
        if recent:
            _FAILED_ATTEMPTS[ip] = recent
        else:
            _FAILED_ATTEMPTS.pop(ip, None)
    _evict_excess_failed_attempts()


def get_effective_subsonic_creds() -> Tuple[str, str]:
    from Backend.database.db import MusicDB
    user = str(MusicDB.get_cached_setting("subsonic_user", Config.SUBSONIC_USER) or Config.SUBSONIC_USER).strip()
    pwd = str(MusicDB.get_cached_setting("subsonic_pass", Config.SUBSONIC_PASS) or Config.SUBSONIC_PASS).strip()
    return user, pwd


def is_effective_subsonic_username(username: Any) -> bool:
    """Case-insensitive match against the effective (stored or env) username."""
    candidate = str(username or "").strip().lower()
    if not candidate:
        return False
    expected_user, _ = get_effective_subsonic_creds()
    return candidate == str(expected_user or "").strip().lower()


async def validate_effective_subsonic_credentials() -> None:
    """Reject unusable usernames and placeholder passwords used for auth.

    ``Config.validate_runtime_security()`` only inspects environment values,
    but authentication prefers credentials persisted in Mongo (see
    :func:`get_effective_subsonic_creds`). A weak password saved through the
    settings screen would pass that env-only check while remaining in effect.
    ``admin`` is a documented, valid username; only an empty username is
    unusable and rejected here.

    Raises:
        RuntimeError: The effective username is blank or the effective password
            is a known placeholder, without ``ALLOW_INSECURE_DEFAULTS``.
    """
    if getattr(Config, "ALLOW_INSECURE_DEFAULTS", False):
        return

    from Backend.database.db import MusicDB

    if getattr(MusicDB, "_settings_cache", None) is None:
        try:
            await MusicDB.get_settings()
        except Exception as exc:
            # Before the database is ready, authentication also falls back to
            # environment values; validate those instead of aborting here.
            LOGGER.debug(f"Could not load stored Subsonic settings: {exc}")

    username, password = get_effective_subsonic_creds()
    weak: List[str] = []
    if not str(username).strip():
        weak.append("SUBSONIC_USER")
    strong, _ = validate_subsonic_password_strength(password)
    if not strong:
        weak.append("SUBSONIC_PASS")
    if weak:
        raise RuntimeError(
            "Refusing to start with insecure effective Subsonic credentials for "
            + ", ".join(weak)
            + ". Set a strong password in the server settings or config.env, or "
            "set ALLOW_INSECURE_DEFAULTS=1 for local development only."
        )


def is_exempt_ip(ip: str) -> bool:
    """Exempt local callers from auth rate limiting unless a proxy is trusted.

    Loopback is delegated to the shared helper: when TRUSTED_PROXY_IPS is set,
    a local proxy makes every client look like 127.0.0.1, so exempting it
    unconditionally would disable throttling for all proxied clients. The
    ``testclient`` sentinel and empty identities keep their previous behaviour.
    """
    if not ip:
        return True
    ip = ip.strip()
    if ip == "testclient":
        return True
    return is_loopback_exempt_ip(ip)


def reset_ip_rate_limit(ip: Optional[str] = None):
    if ip:
        _FAILED_ATTEMPTS.pop(ip, None)
    else:
        _FAILED_ATTEMPTS.clear()


def is_ip_rate_limited(ip: str) -> bool:
    if not ip or is_exempt_ip(ip):
        return False
    now = time.time()
    _prune_failed_attempts(now)
    attempts = [t for t in _FAILED_ATTEMPTS.get(ip, ()) if now - t < _WINDOW_SECONDS]
    if attempts:
        _FAILED_ATTEMPTS[ip] = attempts
    return len(attempts) >= _MAX_FAILURES


def record_auth_failure(ip: str):
    if ip and not is_exempt_ip(ip):
        now = time.time()
        _prune_failed_attempts(now)
        # Reinsert so a repeat offender is always the most recently used entry.
        attempts = _FAILED_ATTEMPTS.pop(ip, [])
        attempts.append(now)
        _FAILED_ATTEMPTS[ip] = attempts
        _evict_excess_failed_attempts()


def record_auth_success(ip: str):
    if ip in _FAILED_ATTEMPTS:
        _FAILED_ATTEMPTS.pop(ip, None)


def safe_str_compare(val1: Optional[str], val2: Optional[str]) -> bool:
    if val1 is None or val2 is None:
        return False
    return hmac.compare_digest(val1.encode("utf-8"), val2.encode("utf-8"))


_USERS_CACHE: LRUCache[str, Dict[str, Any]] = LRUCache(maxsize=1000, ttl=300.0)


def cache_user(user_doc: Dict[str, Any]):
    if user_doc and "username" in user_doc:
        _USERS_CACHE[user_doc["username"].lower().strip()] = user_doc


def uncache_user(username: str):
    if username:
        _USERS_CACHE.pop(username.lower().strip(), None)


def _decode_subsonic_enc(value: str) -> Optional[str]:
    """Decode a Subsonic ``enc:<hex>`` password strictly as UTF-8."""
    stripped = str(value).strip()
    if not stripped.startswith("enc:"):
        return None
    try:
        return bytes.fromhex(stripped[4:]).decode("utf-8", errors="strict")
    except (ValueError, UnicodeDecodeError):
        return ""


def _dummy_pbkdf2() -> None:
    """Equalize password-check timing when an account has no PBKDF2 hash."""
    hashlib.pbkdf2_hmac("sha256", b"dummy-password", b"tgmusic-timing-salt", PASSWORD_HASH_ITERATIONS)


def _validate_credentials(
    stored_secret: str,
    p: Optional[str],
    t: Optional[str],
    s: Optional[str],
    *,
    token_secret: Optional[str] = None,
) -> bool:
    if p:
        if is_hashed_password(stored_secret):
            if verify_password(p, stored_secret):
                return True
            decoded = _decode_subsonic_enc(p)
            if decoded:
                if verify_password(decoded, stored_secret):
                    return True
            return False
        # Account uses a non-PBKDF2 secret (e.g. env admin): run a dummy PBKDF2
        # step so response timing does not distinguish it from DB accounts.
        _dummy_pbkdf2()
        if verify_password(p, stored_secret):
            return True
        decoded = _decode_subsonic_enc(p)
        if decoded:
            if verify_password(decoded, stored_secret):
                return True

    # Subsonic token auth needs the original plaintext; hashed local passwords
    # must use plain (or enc:) password mode instead.
    if t and s and token_secret:
        expected = hashlib.md5((token_secret + s).encode("utf-8")).hexdigest()
        if safe_str_compare(t.lower(), expected.lower()):
            return True

    return False


def _reusable_token_secret(user_doc: Dict[str, Any], *, env_fallback: str = "") -> str:
    """Return the plaintext-equivalent secret needed for Subsonic salt auth."""
    encrypted = str(user_doc.get("subsonic_secret_enc") or "")
    if encrypted:
        from Backend.database.db import MusicDB
        decrypted = decrypt_secret(encrypted, MusicDB.get_auth_master_secret())
        if decrypted:
            return decrypted

    legacy = str(user_doc.get("password") or "")
    if password_needs_upgrade(legacy):
        return legacy
    return env_fallback


def verify_subsonic_auth(
    u: Optional[str] = None,
    p: Optional[str] = None,
    t: Optional[str] = None,
    s: Optional[str] = None,
    client_ip: Optional[str] = None,
) -> bool:
    client_ip = client_ip if isinstance(client_ip, str) else None
    if client_ip and is_ip_rate_limited(client_ip):
        LOGGER.warning(f"Auth blocked for IP {client_ip} due to rate limiting.")
        return False

    success = False
    if u:
        u_clean = u.lower().strip()
        expected_user, expected_pass = get_effective_subsonic_creds()
        if safe_str_compare(u_clean, expected_user.lower().strip()):
            # A locally changed password overrides the environment password.
            local_doc = _USERS_CACHE.get(u_clean)
            if local_doc and (local_doc.get("password_hash") or local_doc.get("password_source") == "db"):
                stored = str(local_doc.get("password_hash") or local_doc.get("password") or "")
                token_secret = _reusable_token_secret(local_doc)
                success = _validate_credentials(stored, p, t, s, token_secret=token_secret)
            else:
                success = _validate_credentials(expected_pass, p, t, s, token_secret=expected_pass)
        elif u_clean in _USERS_CACHE:
            cached = _USERS_CACHE[u_clean]
            stored = str(cached.get("password_hash") or cached.get("password") or "")
            token_secret = _reusable_token_secret(cached)
            success = _validate_credentials(stored, p, t, s, token_secret=token_secret)
        elif p:
            _dummy_pbkdf2()
    elif p:
        _dummy_pbkdf2()

    if client_ip:
        if success:
            record_auth_success(client_ip)
        else:
            record_auth_failure(client_ip)

    return success


async def get_api_token_identity(token_str: Optional[str]) -> Optional[Dict[str, Any]]:
    """Return the live token document for an API key/password token.

    Used to resolve the authenticated *owner* of a credential. Callers must
    never trust a client-supplied ``u`` when authenticating with a token.
    """
    if not token_str or not str(token_str).strip():
        return None
    if not isinstance(token_str, str):
        token_str = str(token_str)
    try:
        from Backend.database.db import MusicDB
        tok = await MusicDB.get_api_token(token_str.strip())
    except Exception:
        return None
    if not tok or not tok.get("is_active", True):
        return None
    expires_at = tok.get("expires_at")
    if expires_at:
        try:
            if float(expires_at) <= time.time():
                return None
        except (TypeError, ValueError):
            return None
    return tok


async def verify_api_key(api_key: Optional[str], client_ip: Optional[str] = None) -> bool:
    """Verify an OpenSubsonic ``apiKey`` credential."""
    client_ip = client_ip if isinstance(client_ip, str) else None
    if client_ip and is_ip_rate_limited(client_ip):
        LOGGER.warning(f"Auth blocked for IP {client_ip} due to rate limiting.")
        return False

    if not api_key or not str(api_key).strip():
        if client_ip:
            record_auth_failure(client_ip)
        return False

    tok = await get_api_token_identity(api_key)
    valid = bool(tok and str(tok.get("username") or "").strip())
    if client_ip:
        if valid:
            record_auth_success(client_ip)
        else:
            record_auth_failure(client_ip)
    return valid


async def resolve_subsonic_token(
    u: Optional[str] = None,
    p: Optional[str] = None,
    t: Optional[str] = None,
    s: Optional[str] = None,
) -> tuple[Optional[Dict[str, Any]], Optional[str]]:
    """If ``p`` or ``t``/``s`` authenticates via an API token, return ``(tok_doc, raw_token)``."""
    u_clean = str(u or "").lower().strip()
    if p:
        raw_p = str(p).strip()
        decoded = _decode_subsonic_enc(raw_p)
        candidate = decoded if decoded is not None else raw_p
        if candidate:
            tok = await get_api_token_identity(candidate)
            if tok:
                token_user = str(tok.get("username") or "").lower().strip()
                if token_user and u_clean and token_user == u_clean:
                    return tok, candidate
    if t and s and u_clean:
        from Backend.database.db import MusicDB
        try:
            entries = await MusicDB.get_token_auth_secrets(u_clean)
        except Exception:
            entries = []
        for entry in entries or []:
            secret = str(entry.get("secret") or "")
            if not secret:
                continue
            expected = hashlib.md5((secret + str(s)).encode("utf-8")).hexdigest()
            if safe_str_compare(str(t).lower(), expected.lower()):
                tok = await get_api_token_identity(secret)
                if tok and str(tok.get("username") or "").lower().strip() == u_clean:
                    return tok, secret
                break
    return None, None


async def verify_subsonic_auth_async(
    u: Optional[str] = None,
    p: Optional[str] = None,
    t: Optional[str] = None,
    s: Optional[str] = None,
    client_ip: Optional[str] = None,
) -> bool:
    client_ip = client_ip if isinstance(client_ip, str) else None
    if client_ip and is_ip_rate_limited(client_ip):
        LOGGER.warning(f"Auth blocked for IP {client_ip} due to rate limiting.")
        return False

    u_clean = (u or "").lower().strip()

    # Personal API tokens can be used as a Subsonic password in apps that only
    # expose the classic username/password fields.
    if p:
        raw_p = str(p).strip()
        decoded = _decode_subsonic_enc(raw_p)
        token_secret = decoded if decoded is not None else raw_p
        if token_secret:
            tok = await get_api_token_identity(token_secret)
            if tok:
                token_user = str(tok.get("username") or "").lower().strip()
                # A token without an owner has no identity to inherit; accepting
                # it would let any caller borrow the effective admin account by
                # simply supplying ``u=admin``. Require both sides to be present
                # and to match so a token can never select a different user.
                if token_user and u_clean and token_user == u_clean:
                    if client_ip:
                        record_auth_success(client_ip)
                    return True

    # API tokens also work in Subsonic salted-token mode. The raw token is
    # encrypted at rest so the server can compute MD5(token + salt).
    if t and s and u_clean:
        from Backend.database.db import MusicDB
        try:
            token_secrets = await MusicDB.get_token_auth_secrets(u_clean)
        except Exception:
            token_secrets = []
        for entry in token_secrets or []:
            expected = hashlib.md5(
                (str(entry.get("secret") or "") + str(s)).encode("utf-8")
            ).hexdigest()
            if safe_str_compare(str(t).lower(), expected.lower()):
                if client_ip:
                    record_auth_success(client_ip)
                return True

    pending_migration: Optional[str] = None
    if u:
        # Always re-read the account from Mongo on password auth. A warm
        # in-process cache can be up to 300s stale and another worker may have
        # rotated or deleted the user; letting the sync helper reuse that cache
        # would accept a password that no longer exists. Token paths above
        # already validate a freshly loaded token document.
        from Backend.database.db import MusicDB
        try:
            user_doc = await MusicDB.get_user(u_clean)
            if user_doc:
                expected_user, _ = get_effective_subsonic_creds()
                is_env_user = u_clean == expected_user.lower().strip()
                local_override = user_doc.get("password_source") == "db"
                legacy_password = user_doc.get("password") or ""
                if legacy_password and (not is_env_user or local_override):
                    pending_migration = str(legacy_password)
                cache_user(user_doc)
            else:
                # The account may have been deleted since the cache was filled.
                uncache_user(u_clean)
        except Exception as exc:
            # Fail closed: falling through to the env/settings password after
            # a failed lookup would revive credentials rotated out in Mongo,
            # so no password/token check may run after this point.
            LOGGER.debug(f"Subsonic user lookup failed for {u_clean}: {exc}")
            if client_ip:
                record_auth_failure(client_ip)
            return False

    authenticated = verify_subsonic_auth(u=u, p=p, t=t, s=s, client_ip=client_ip)
    if authenticated and pending_migration:
        from Backend.database.db import MusicDB
        try:
            await MusicDB.migrate_user_password(u_clean, pending_migration)
            refreshed = await MusicDB.get_user(u_clean)
            if refreshed:
                cache_user(refreshed)
        except Exception as exc:
            LOGGER.debug(f"Deferred legacy password migration failed for {u_clean}: {exc}")
    return authenticated

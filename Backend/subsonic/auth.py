import hashlib
import hmac
import ipaddress
import time
from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple
from Backend.config import Config
from Backend.logger import LOGGER
from Backend.security import decrypt_secret, password_needs_upgrade, verify_password
from Backend.streaming.utils import LRUCache

# In-memory failure tracking for IP rate limiting: ip -> list of failure timestamps
_FAILED_ATTEMPTS: Dict[str, List[float]] = defaultdict(list)
_MAX_FAILURES = 10
_WINDOW_SECONDS = 180  # 3 minutes


def get_effective_subsonic_creds() -> Tuple[str, str]:
    from Backend.database.db import MusicDB
    user = str(MusicDB.get_cached_setting("subsonic_user", Config.SUBSONIC_USER) or Config.SUBSONIC_USER).strip()
    pwd = str(MusicDB.get_cached_setting("subsonic_pass", Config.SUBSONIC_PASS) or Config.SUBSONIC_PASS).strip()
    return user, pwd


def is_exempt_ip(ip: str) -> bool:
    """Only loopback and testclient addresses are exempt from auth rate limiting."""
    if not ip:
        return True
    ip = ip.strip()
    if ip in ("127.0.0.1", "localhost", "::1", "testclient"):
        return True
    try:
        addr = ipaddress.ip_address(ip)
        return addr.is_loopback
    except ValueError:
        return False


def reset_ip_rate_limit(ip: Optional[str] = None):
    if ip:
        _FAILED_ATTEMPTS.pop(ip, None)
    else:
        _FAILED_ATTEMPTS.clear()


def is_ip_rate_limited(ip: str) -> bool:
    if not ip or is_exempt_ip(ip):
        return False
    now = time.time()
    attempts = [t for t in _FAILED_ATTEMPTS.get(ip, []) if now - t < _WINDOW_SECONDS]
    _FAILED_ATTEMPTS[ip] = attempts
    return len(attempts) >= _MAX_FAILURES


def record_auth_failure(ip: str):
    if ip and not is_exempt_ip(ip):
        _FAILED_ATTEMPTS[ip].append(time.time())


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


def _validate_credentials(
    stored_secret: str,
    p: Optional[str],
    t: Optional[str],
    s: Optional[str],
    *,
    token_secret: Optional[str] = None,
) -> bool:
    if p:
        if verify_password(p, stored_secret):
            return True
        if p.startswith("enc:"):
            try:
                decoded = bytes.fromhex(p[4:]).decode("utf-8", errors="ignore")
                if verify_password(decoded, stored_secret):
                    return True
            except Exception:
                pass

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
    if not api_key or not str(api_key).strip():
        return False
    client_ip = client_ip if isinstance(client_ip, str) else None
    if client_ip and is_ip_rate_limited(client_ip):
        LOGGER.warning(f"Auth blocked for IP {client_ip} due to rate limiting.")
        return False

    valid = await get_api_token_identity(api_key) is not None
    if client_ip:
        if valid:
            record_auth_success(client_ip)
        else:
            record_auth_failure(client_ip)
    return valid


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
        token_secret = str(p)
        if token_secret.startswith("enc:"):
            try:
                token_secret = bytes.fromhex(token_secret[4:]).decode("utf-8", errors="ignore")
            except Exception:
                token_secret = ""
        if token_secret:
            tok = await get_api_token_identity(token_secret)
            if tok:
                token_user = str(tok.get("username") or "").lower().strip()
                if not u_clean or not token_user or token_user == u_clean:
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

    if u:
        if u_clean not in _USERS_CACHE:
            from Backend.database.db import MusicDB
            try:
                user_doc = await MusicDB.get_user(u_clean)
                if user_doc:
                    expected_user, _ = get_effective_subsonic_creds()
                    is_env_user = u_clean == expected_user.lower().strip()
                    local_override = user_doc.get("password_source") == "db"
                    legacy_password = user_doc.get("password") or ""
                    if legacy_password and (not is_env_user or local_override):
                        await MusicDB.migrate_user_password(u_clean, legacy_password)
                        user_doc = await MusicDB.get_user(u_clean)
                    if user_doc:
                        cache_user(user_doc)
            except Exception as exc:
                # A transient database failure must not lock out the configured
                # environment credentials; the final check below still runs.
                LOGGER.debug(f"Subsonic user lookup failed for {u_clean}: {exc}")

    return verify_subsonic_auth(u=u, p=p, t=t, s=s, client_ip=client_ip)

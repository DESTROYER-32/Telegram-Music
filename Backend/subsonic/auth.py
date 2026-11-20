import hashlib
import hmac
import ipaddress
import time
from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple
from Backend.config import Config
from Backend.logger import LOGGER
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


_USERS_CACHE = LRUCache(maxsize=1000, ttl=300.0)


def cache_user(user_doc: Dict[str, Any]):
    if user_doc and "username" in user_doc:
        _USERS_CACHE[user_doc["username"].lower().strip()] = user_doc


def uncache_user(username: str):
    if username:
        _USERS_CACHE.pop(username.lower().strip(), None)


def _validate_credentials(password: str, p: Optional[str], t: Optional[str], s: Optional[str]) -> bool:
    if p:
        if safe_str_compare(p, password):
            return True
        if p.startswith("enc:"):
            try:
                decoded = bytes.fromhex(p[4:]).decode("utf-8", errors="ignore")
                if safe_str_compare(decoded, password):
                    return True
            except Exception:
                pass

    if t and s:
        expected = hashlib.md5((password + s).encode("utf-8")).hexdigest()
        if safe_str_compare(t.lower(), expected.lower()):
            return True

    return False


def verify_subsonic_auth(
    u: Optional[str] = None,
    p: Optional[str] = None,
    t: Optional[str] = None,
    s: Optional[str] = None,
    client_ip: Optional[str] = None,
) -> bool:
    if client_ip and is_ip_rate_limited(client_ip):
        LOGGER.warning(f"Auth blocked for IP {client_ip} due to rate limiting.")
        return False

    success = False
    if u:
        u_clean = u.lower().strip()
        expected_user, expected_pass = get_effective_subsonic_creds()
        if safe_str_compare(u_clean, expected_user.lower().strip()):
            success = _validate_credentials(expected_pass, p, t, s)
        elif u_clean in _USERS_CACHE:
            user_pass = _USERS_CACHE[u_clean].get("password", "")
            success = _validate_credentials(user_pass, p, t, s)

    if client_ip:
        if success:
            record_auth_success(client_ip)
        else:
            record_auth_failure(client_ip)

    return success


async def verify_subsonic_auth_async(
    u: Optional[str] = None,
    p: Optional[str] = None,
    t: Optional[str] = None,
    s: Optional[str] = None,
    client_ip: Optional[str] = None,
) -> bool:
    if client_ip and is_ip_rate_limited(client_ip):
        LOGGER.warning(f"Auth blocked for IP {client_ip} due to rate limiting.")
        return False

    if u:
        u_clean = u.lower().strip()
        if u_clean not in _USERS_CACHE:
            from Backend.database.db import MusicDB
            user_doc = await MusicDB.get_user(u_clean)
            if user_doc:
                cache_user(user_doc)

    return verify_subsonic_auth(u=u, p=p, t=t, s=s, client_ip=client_ip)

import hashlib
from typing import Optional
from Backend.config import Config


def verify_subsonic_auth(
    u: Optional[str] = None,
    p: Optional[str] = None,
    t: Optional[str] = None,
    s: Optional[str] = None,
) -> bool:
    if not u or u != Config.SUBSONIC_USER:
        return False

    # 1. Plaintext password check
    if p:
        # Some clients send enc:hex string, check direct match
        return p == Config.SUBSONIC_PASS or p == f"enc:{Config.SUBSONIC_PASS.encode('utf-8').hex()}"

    # 2. Token + Salt check (md5(password + salt))
    if t and s:
        expected = hashlib.md5((Config.SUBSONIC_PASS + s).encode("utf-8")).hexdigest()
        return t.lower() == expected.lower()

    return False

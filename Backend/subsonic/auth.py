import hashlib
from typing import Optional
from Backend.config import Config


def verify_subsonic_auth(
    u: Optional[str] = None,
    p: Optional[str] = None,
    t: Optional[str] = None,
    s: Optional[str] = None,
) -> bool:
    if not u or u.lower() != Config.SUBSONIC_USER.lower():
        return False

    # 1. Plaintext or hex-encoded password check
    if p:
        if p == Config.SUBSONIC_PASS:
            return True
        if p.startswith("enc:"):
            try:
                decoded = bytes.fromhex(p[4:]).decode("utf-8", errors="ignore")
                if decoded == Config.SUBSONIC_PASS:
                    return True
            except Exception:
                pass

    # 2. Token + Salt check (md5(password + salt))
    if t and s:
        expected = hashlib.md5((Config.SUBSONIC_PASS + s).encode("utf-8")).hexdigest()
        if t.lower() == expected.lower():
            return True

    return False

"""Password and token primitives for local accounts.

Passwords are stored as PBKDF2-SHA256 hashes. Legacy plaintext passwords remain
readable only until the next successful sign-in, at which point they are
migrated and removed.
"""

import base64
import hashlib
import hmac
import secrets
from functools import lru_cache

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

PASSWORD_HASH_PREFIX = "pbkdf2_sha256"
PASSWORD_HASH_ITERATIONS = 260_000
# Bound the iteration count read from storage: a corrupted/tampered record must
# neither downgrade the hash nor block an event-loop thread for minutes.
MIN_PASSWORD_HASH_ITERATIONS = 10_000
MAX_PASSWORD_HASH_ITERATIONS = 2_000_000
TOKEN_HASH_PREFIX = "sha256"
SECRET_ENC_PREFIX = "aesgcm1"
LEGACY_SECRET_ENC_PREFIX = "secretbox1"
_SECRET_CONTEXT = b"tgmusic-subsonic-token-secret-v1"
_AESGCM_NONCE_BYTES = 12


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


def is_hashed_password(value: str) -> bool:
    return bool(value) and value.startswith(f"{PASSWORD_HASH_PREFIX}$")


def hash_password(password: str) -> str:
    """Return a salted PBKDF2 hash suitable for MongoDB storage."""
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt,
        PASSWORD_HASH_ITERATIONS,
    )
    return f"{PASSWORD_HASH_PREFIX}${PASSWORD_HASH_ITERATIONS}${_b64encode(salt)}${_b64encode(digest)}"


def verify_password(password: str, stored: str) -> bool:
    """Verify a password against a PBKDF2 hash or a legacy plaintext value."""
    if not password or not stored:
        return False

    if not is_hashed_password(stored):
        return hmac.compare_digest(password.encode("utf-8"), stored.encode("utf-8"))

    parsed = _parse_password_hash(stored)
    if parsed is None:
        return False
    iterations, salt, expected = parsed
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, iterations
    )
    return hmac.compare_digest(digest, expected)


def _parse_password_hash(stored: str):
    try:
        prefix, iterations_str, salt, expected = stored.split("$", 3)
        if prefix != PASSWORD_HASH_PREFIX:
            return None
        iterations = int(iterations_str)
        if not MIN_PASSWORD_HASH_ITERATIONS <= iterations <= MAX_PASSWORD_HASH_ITERATIONS:
            return None
        salt_bytes = _b64decode(salt)
        expected_bytes = _b64decode(expected)
        if not salt_bytes or not expected_bytes:
            return None
        return iterations, salt_bytes, expected_bytes
    except (ValueError, TypeError):
        return None


def password_needs_upgrade(stored: str) -> bool:
    if not stored:
        return False
    parsed = _parse_password_hash(stored)
    if parsed is None:
        # Malformed/hashes with unsafe iteration counts must be rehashed too.
        return True
    return parsed[0] < PASSWORD_HASH_ITERATIONS


def hash_token(token: str) -> str:
    """Return a deterministic fingerprint for a bearer token."""
    if not token:
        return ""
    digest = hashlib.sha256(token.strip().encode("utf-8")).digest()
    return f"{TOKEN_HASH_PREFIX}${_b64encode(digest)}"


@lru_cache(maxsize=8)
def _secret_key(master_secret: str) -> bytes:
    return hashlib.pbkdf2_hmac(
        "sha256",
        master_secret.encode("utf-8"),
        _SECRET_CONTEXT,
        20_000,
        dklen=32,
    )


def _xor_bytes(left: bytes, right: bytes) -> bytes:
    """Only used to read secrets written by the pre-AESGCM legacy format."""
    return bytes(a ^ b for a, b in zip(left, right))


def _keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    """Only used to read secrets written by the pre-AESGCM legacy format."""
    chunks = []
    counter = 0
    produced = 0
    while produced < length:
        chunk = hmac.new(
            key,
            nonce + counter.to_bytes(4, "big"),
            hashlib.sha256,
        ).digest()
        chunks.append(chunk)
        produced += len(chunk)
        counter += 1
    return b"".join(chunks)[:length]


def encrypt_secret(value: str, master_secret: str) -> str:
    """Encrypt a reusable Subsonic secret with AES-256-GCM.

    Subsonic token auth (``t``/``s``) needs the server to know the original
    password so it can compute ``MD5(password + salt)``. That value is stored
    encrypted and separate from the PBKDF2 password hash.
    """
    if not value or not master_secret:
        return ""
    key = _secret_key(master_secret)
    nonce = secrets.token_bytes(_AESGCM_NONCE_BYTES)
    ciphertext = AESGCM(key).encrypt(nonce, value.encode("utf-8"), None)
    return "$".join([
        SECRET_ENC_PREFIX,
        _b64encode(nonce),
        _b64encode(ciphertext),
    ])


def _decrypt_legacy_secret(parts: list[str], key: bytes) -> str:
    """Read the old custom encrypt-then-MAC format without writing it again."""
    _prefix, nonce_b64, cipher_b64, mac_b64 = parts
    nonce = _b64decode(nonce_b64)
    ciphertext = _b64decode(cipher_b64)
    expected_mac = _b64decode(mac_b64)
    actual_mac = hmac.new(
        key,
        LEGACY_SECRET_ENC_PREFIX.encode("ascii") + b"$" + nonce + ciphertext,
        hashlib.sha256,
    ).digest()
    if not hmac.compare_digest(actual_mac, expected_mac):
        return ""
    return _xor_bytes(ciphertext, _keystream(key, nonce, len(ciphertext))).decode("utf-8")


def decrypt_secret(stored: str, master_secret: str) -> str:
    """Reverse :func:`encrypt_secret`, returning an empty string on failure.

    Legacy ``secretbox1`` values are still accepted so an in-development
    database does not need a migration step; all new writes use AESGCM.
    """
    if not stored or not master_secret:
        return ""
    try:
        parts = stored.split("$", 3)
        prefix = parts[0]
        key = _secret_key(master_secret)
        if prefix == LEGACY_SECRET_ENC_PREFIX and len(parts) == 4:
            return _decrypt_legacy_secret(parts, key)
        if prefix != SECRET_ENC_PREFIX or len(parts) != 3:
            return ""
        nonce = _b64decode(parts[1])
        ciphertext = _b64decode(parts[2])
        if len(nonce) != _AESGCM_NONCE_BYTES:
            return ""
        return AESGCM(key).decrypt(nonce, ciphertext, None).decode("utf-8")
    except (ValueError, TypeError, UnicodeDecodeError, InvalidTag):
        return ""

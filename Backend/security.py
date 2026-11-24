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

PASSWORD_HASH_PREFIX = "pbkdf2_sha256"
PASSWORD_HASH_ITERATIONS = 260_000
TOKEN_HASH_PREFIX = "sha256"
SECRET_ENC_PREFIX = "secretbox1"
_SECRET_CONTEXT = b"tgmusic-subsonic-token-secret-v1"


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

    try:
        prefix, iterations, salt, expected = stored.split("$", 3)
        if prefix != PASSWORD_HASH_PREFIX:
            return False
        digest = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            _b64decode(salt),
            int(iterations),
        )
        return hmac.compare_digest(digest, _b64decode(expected))
    except (ValueError, TypeError):
        return False


def password_needs_upgrade(stored: str) -> bool:
    return bool(stored) and not is_hashed_password(stored)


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
    return bytes(a ^ b for a, b in zip(left, right))


def _keystream(key: bytes, nonce: bytes, length: int) -> bytes:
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
    """Encrypt a reusable Subsonic secret with an authenticated stream cipher.

    Subsonic token auth (``t``/``s``) needs the server to know the original
    password so it can compute ``MD5(password + salt)``. That value is stored
    encrypted and separate from the PBKDF2 password hash.
    """
    if not value or not master_secret:
        return ""
    key = _secret_key(master_secret)
    nonce = secrets.token_bytes(16)
    raw = value.encode("utf-8")
    ciphertext = _xor_bytes(raw, _keystream(key, nonce, len(raw)))
    mac = hmac.new(
        key,
        SECRET_ENC_PREFIX.encode("ascii") + b"$" + nonce + ciphertext,
        hashlib.sha256,
    ).digest()
    return "$".join([
        SECRET_ENC_PREFIX,
        _b64encode(nonce),
        _b64encode(ciphertext),
        _b64encode(mac),
    ])


def decrypt_secret(stored: str, master_secret: str) -> str:
    """Reverse :func:`encrypt_secret`, returning an empty string on failure."""
    if not stored or not master_secret:
        return ""
    try:
        prefix, nonce_b64, cipher_b64, mac_b64 = stored.split("$", 3)
        if prefix != SECRET_ENC_PREFIX:
            return ""
        nonce = _b64decode(nonce_b64)
        ciphertext = _b64decode(cipher_b64)
        expected_mac = _b64decode(mac_b64)
        key = _secret_key(master_secret)
        actual_mac = hmac.new(
            key,
            SECRET_ENC_PREFIX.encode("ascii") + b"$" + nonce + ciphertext,
            hashlib.sha256,
        ).digest()
        if not hmac.compare_digest(actual_mac, expected_mac):
            return ""
        return _xor_bytes(ciphertext, _keystream(key, nonce, len(ciphertext))).decode("utf-8")
    except (ValueError, TypeError, UnicodeDecodeError):
        return ""

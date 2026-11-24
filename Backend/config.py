import errno
import os
import secrets
from dotenv import load_dotenv

# Load from config.env in root directory
root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
load_dotenv(os.path.join(root_dir, "config.env"))


def _int_env(key: str, default: int = 0) -> int:
    val = os.getenv(key, "").strip()
    try:
        return int(val) if val else default
    except ValueError:
        return default


def _list_env(key: str) -> list[str]:
    raw = os.getenv(key, "")
    return [item.strip() for item in raw.split(",") if item.strip()]


class Config:
    API_ID = _int_env("API_ID")
    API_HASH = os.getenv("API_HASH", "").strip()
    BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
    OWNER_ID = _int_env("OWNER_ID")

    MUSIC_CHANNELS = [
        int(ch) for ch in _list_env("MUSIC_CHANNELS") if ch.lstrip("-").isdigit()
    ]
    # Telegram user ids allowed to request a personal streaming token via the bot.
    TOKEN_ALLOWED_USERS = {
        int(item) for item in _list_env("TOKEN_ALLOWED_USERS") if item.lstrip("-").isdigit()
    }
    # IPs of reverse proxies whose forwarding headers may be trusted. When
    # empty, only the TCP peer is trusted (headers are ignored).
    TRUSTED_PROXY_IPS = {
        ip.strip() for ip in _list_env("TRUSTED_PROXY_IPS") if ip.strip()
    }

    DATABASE_URL = os.getenv("DATABASE_URL", "").strip()

    PORT = _int_env("PORT", 8080)
    HOST = os.getenv("HOST", "0.0.0.0").strip()
    BASE_URL = os.getenv("BASE_URL", "").strip().rstrip("/")

    SUBSONIC_USER = os.getenv("SUBSONIC_USER", "admin").strip()
    SUBSONIC_PASS = os.getenv("SUBSONIC_PASS", "admin").strip()

    # Trusted browser origins for credentialed CORS. When BASE_URL is set it
    # is the only origin allowed by default; otherwise nothing is trusted.
    _origins_env = os.getenv("ALLOWED_ORIGINS", "").strip()
    ALLOWED_ORIGINS = [
        origin.strip().rstrip("/")
        for origin in (_origins_env.split(",") if _origins_env else ([BASE_URL] if BASE_URL else []))
        if origin.strip()
    ]

    _secret_file = os.path.join(root_dir, ".session_secret")
    _env_secret = os.getenv("SESSION_SECRET", "").strip()
    if _env_secret:
        SESSION_SECRET = _env_secret
    else:
        _secret = ""
        try:
            with open(_secret_file, "r") as _sf:
                _secret = _sf.read().strip()
        except OSError:
            pass
        if not _secret:
            _secret = secrets.token_hex(32)
            try:
                # O_EXCL + 0600 avoids a race where multiple workers generate
                # different secrets and avoids a world-readable signing key.
                fd = os.open(_secret_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w") as _sf:
                    _sf.write(_secret)
            except OSError as exc:
                if exc.errno == errno.EEXIST:
                    try:
                        with open(_secret_file, "r") as _sf:
                            _secret = _sf.read().strip() or _secret
                    except OSError:
                        pass
        SESSION_SECRET = _secret

    SERVER_NAME = "Telegram-Music"

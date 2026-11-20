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

    DATABASE_URL = os.getenv("DATABASE_URL", "").strip()

    PORT = _int_env("PORT", 8080)
    HOST = os.getenv("HOST", "0.0.0.0").strip()
    BASE_URL = os.getenv("BASE_URL", "").strip().rstrip("/")

    SUBSONIC_USER = os.getenv("SUBSONIC_USER", "admin").strip()
    SUBSONIC_PASS = os.getenv("SUBSONIC_PASS", "admin").strip()

    _secret_file = os.path.join(root_dir, ".session_secret")
    _env_secret = os.getenv("SESSION_SECRET", "").strip()
    if _env_secret:
        SESSION_SECRET = _env_secret
    elif os.path.exists(_secret_file):
        try:
            with open(_secret_file, "r") as _sf:
                SESSION_SECRET = _sf.read().strip() or secrets.token_hex(32)
        except Exception:
            SESSION_SECRET = secrets.token_hex(32)
    else:
        SESSION_SECRET = secrets.token_hex(32)
        try:
            with open(_secret_file, "w") as _sf:
                _sf.write(SESSION_SECRET)
        except Exception:
            pass

    SERVER_NAME = "Telegram-Music"

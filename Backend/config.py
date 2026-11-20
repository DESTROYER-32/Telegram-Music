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
    SESSION_SECRET = os.getenv("SESSION_SECRET", "").strip() or "REPLACE_WITH_RANDOM_SECRET"
    SERVER_NAME = "Telegram-Music"

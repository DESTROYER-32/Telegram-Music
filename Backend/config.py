import errno
import os
import re
import secrets
from dotenv import load_dotenv

__all__ = [
    "Config",
    "validate_runtime_security",
    "is_insecure_subsonic_password",
    "normalize_admin_role",
    "validate_subsonic_password_strength",
]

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


# Compared against a lowercase, punctuation-stripped password, so that
# "change-me", "change_me" and "CHANGEME" are all rejected. The placeholder in
# sample_config.env is included so copying the sample verbatim fails closed.
_INSECURE_SUBSONIC_PASSWORDS = frozenset({
    "",
    "000000",
    "111111",
    "123456",
    "12345678",
    "123456789",
    "admin",
    "administrator",
    "changeme",
    "changepassword",
    "changeit",
    "default",
    "defaultpassword",
    "demo",
    "guest",
    "letmein",
    "none",
    "null",
    "pass",
    "passwd",
    "password",
    "password1",
    "password123",
    "pwd",
    "qwerty",
    "replaceme",
    "replacewithalongrandompassword",
    "replacewithstrongpassword",
    "root",
    "sample",
    "secret",
    "strongpassword",
    "temp",
    "temporary",
    "test",
    "testpass",
    "testpassword",
    "testing",
    "toor",
    "undefined",
    "unknown",
    "yourpass",
    "yourpassword",
    "yoursecret",
})


def is_insecure_subsonic_password(value: object) -> bool:
    """Whether ``value`` is a known placeholder Subsonic password.

    Comparison ignores case and punctuation, so ``change-me``, ``CHANGE_ME``
    and ``password!`` are all rejected. Both the environment validator and the
    effective-credential check (which also sees Mongo-stored settings) use this
    helper so the two cannot drift apart.
    """
    normalized = re.sub(r"[^a-z0-9]", "", str(value or "").casefold())
    return normalized in _INSECURE_SUBSONIC_PASSWORDS


def validate_subsonic_password_strength(value: object) -> tuple[bool, str]:
    """Validate password strength for Subsonic accounts and administrative settings.

    Rejects passwords shorter than 8 characters or matching known placeholder/insecure
    defaults. Returns (True, "") if acceptable, or (False, reason) explaining why.
    """
    password = str(value or "")
    if len(password) < 8:
        return False, "Password must be at least 8 characters"
    if is_insecure_subsonic_password(password):
        return False, "Password is too weak or uses a known default value"
    return True, ""


_TRUE_ROLE_VALUES = frozenset({"true", "1", "yes", "on"})
_FALSE_ROLE_VALUES = frozenset({"false", "0", "no", "off"})


def normalize_admin_role(value: object) -> bool:
    """Coerce a stored or submitted role to a real bool, failing closed.

    A string such as ``"false"`` must never grant admin simply because it is
    truthy; unexpected types, missing values, and whitespace all deny access.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().casefold()
        if text in _TRUE_ROLE_VALUES:
            return True
        if text in _FALSE_ROLE_VALUES or not text:
            return False
    return False


class Config:
    # Shipped defaults are intentionally unsafe; validate_runtime_security()
    # refuses to start with them unless the operator opts in explicitly.
    DEFAULT_SUBSONIC_PASS = "admin"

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

    # Keep this aligned with Dockerfile EXPOSE / HEALTHCHECK and sample_config.env.
    PORT = _int_env("PORT", 8087)
    HOST = os.getenv("HOST", "0.0.0.0").strip()
    BASE_URL = os.getenv("BASE_URL", "").strip().rstrip("/")

    SUBSONIC_USER = os.getenv("SUBSONIC_USER", "admin").strip()
    SUBSONIC_PASS = os.getenv("SUBSONIC_PASS", DEFAULT_SUBSONIC_PASS).strip()

    # Only an explicit opt-in permits the shipped insecure defaults at runtime.
    ALLOW_INSECURE_DEFAULTS = os.getenv("ALLOW_INSECURE_DEFAULTS", "").strip().lower() in {
        "1", "true", "yes", "on"
    }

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
    # An unset SESSION_SECRET is a "default" for startup validation even though
    # a random secret is generated below for this process.
    _SESSION_SECRET_CONFIGURED = bool(_env_secret)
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

    @classmethod
    def validate_runtime_security(cls, *, check_subsonic_pass: bool = True) -> None:
        """Fail closed if shipped defaults or obvious placeholders are in use.

        Call this once from ``Backend.__main__.main()`` before starting any
        services (the startup owner owns that call site). ``SUBSONIC_PASS`` left
        at ``admin``, ``change-me``, the sample placeholder, or another known
        weak value aborts startup, as does ``SESSION_SECRET`` left unset (and
        therefore auto-generated). The operator must explicitly opt in with
        ``ALLOW_INSECURE_DEFAULTS=1`` to override this. The opt-in is read once
        when this module is imported, just like the rest of the configuration;
        changing ``os.environ`` afterwards has no effect.

        ``check_subsonic_pass=False`` skips the *environment* password check so
        startup can defer to the effective-credential validator, which prefers
        a strong password persisted in Mongo over a leftover sample value in
        ``config.env``. ``SESSION_SECRET`` is always validated. The default
        remains ``True`` so existing callers keep the strict env-only behavior.

        Raises:
            RuntimeError: An insecure default is in use without the opt-in.
        """
        insecure: list[str] = []
        if check_subsonic_pass:
            strong, _ = validate_subsonic_password_strength(cls.SUBSONIC_PASS)
            if not strong:
                insecure.append("SUBSONIC_PASS")
        if not getattr(cls, "SESSION_SECRET", "") or not cls._SESSION_SECRET_CONFIGURED:
            insecure.append("SESSION_SECRET")
        if insecure and not cls.ALLOW_INSECURE_DEFAULTS:
            raise RuntimeError(
                "Refusing to start with insecure default configuration for "
                + ", ".join(insecure)
                + ". Set strong values in config.env, or set ALLOW_INSECURE_DEFAULTS=1 "
                "for local development only."
            )


def validate_runtime_security(*, check_subsonic_pass: bool = True) -> None:
    """Convenience alias for :meth:`Config.validate_runtime_security`."""
    Config.validate_runtime_security(check_subsonic_pass=check_subsonic_pass)

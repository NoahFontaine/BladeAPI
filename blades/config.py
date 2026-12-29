import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from cryptography.fernet import Fernet


def check_origin(name: str, value: str) -> str:
    """Return an address as browsers send it in the Origin header: scheme and host, without a final slash."""
    if "*" in value:
        raise RuntimeError(f"{name} must be an exact address, not a wildcard")
    origin = value.lower().removesuffix("/")
    try:
        url = urlsplit(origin)
        host_only = origin == f"{url.scheme}://{url.netloc}" and url.hostname and "@" not in url.netloc
        local = url.scheme == "http" and url.hostname in ("localhost", "127.0.0.1")
        # Browsers leave a default port out of the Origin header, so it would never match.
        default_port = url.port == {"https": 443, "http": 80}.get(url.scheme)
    except ValueError:
        host_only = local = default_port = False
    if not host_only or default_port or not (url.scheme == "https" or local):
        raise RuntimeError(
            f"{name} must look like https://your-app.onrender.com, without a path or default port. "
            "http:// is only allowed for localhost and 127.0.0.1"
        )
    return origin


@dataclass(frozen=True)
class Settings:
    mongo_uri: str = field(repr=False)
    db_name: str
    firebase_project_id: str
    allowed_origins: tuple[str, ...]
    coach_emails: frozenset[str] = frozenset()
    auth_emulator: bool = False
    # Only needed for connections to calendars and WHOOP
    frontend_url: str = ""
    google_client_id: str = ""
    google_client_secret: str = field(default="", repr=False)
    microsoft_client_id: str = ""
    microsoft_client_secret: str = field(default="", repr=False)
    whoop_client_id: str = ""
    whoop_client_secret: str = field(default="", repr=False)
    token_encryption_key: str = field(default="", repr=False)

    def __post_init__(self):
        for name in ("google", "microsoft", "whoop"):
            if bool(getattr(self, f"{name}_client_id")) != bool(getattr(self, f"{name}_client_secret")):
                raise RuntimeError(f"Set both {name.upper()}_CLIENT_ID and {name.upper()}_CLIENT_SECRET, or neither")
        if self.google_client_id or self.microsoft_client_id or self.whoop_client_id:
            if not self.frontend_url:
                raise RuntimeError("Set FRONTEND_URL in the environment, syncing calendars or WHOOP needs it")
            try:
                Fernet(self.token_encryption_key)
            except ValueError:
                raise RuntimeError(
                    "Syncing calendars or WHOOP needs a valid TOKEN_ENCRYPTION_KEY. Make one with: python -c "
                    '"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"'
                ) from None

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> "Settings":
        def required(name: str) -> str:
            value = env.get(name, "").strip()
            if not value:
                raise RuntimeError(f"Set {name} in the environment")
            return value

        def items(value: str) -> list[str]:
            return [item.strip() for item in value.split(",") if item.strip()]

        origins = tuple(check_origin("ALLOWED_ORIGINS", o) for o in items(required("ALLOWED_ORIGINS")))
        frontend_url = env.get("FRONTEND_URL", "").strip()
        if frontend_url:
            frontend_url = check_origin("FRONTEND_URL", frontend_url)
            if frontend_url not in origins:
                raise RuntimeError("FRONTEND_URL must be one of the ALLOWED_ORIGINS")

        # The emulator's tokens are unsigned, so anyone could forge one in production.
        emulator = bool(env.get("FIREBASE_AUTH_EMULATOR_HOST"))
        if emulator and env.get("RENDER"):
            raise RuntimeError("FIREBASE_AUTH_EMULATOR_HOST must not be set on Render")

        return cls(
            mongo_uri=required("MONGO_URI"),
            db_name=required("DB_NAME"),
            firebase_project_id=required("FIREBASE_PROJECT_ID"),
            allowed_origins=origins,
            coach_emails=frozenset(e.lower() for e in items(env.get("COACH_EMAILS", ""))),
            auth_emulator=emulator,
            frontend_url=frontend_url,
            google_client_id=env.get("GOOGLE_CLIENT_ID", "").strip(),
            google_client_secret=env.get("GOOGLE_CLIENT_SECRET", "").strip(),
            microsoft_client_id=env.get("MICROSOFT_CLIENT_ID", "").strip(),
            microsoft_client_secret=env.get("MICROSOFT_CLIENT_SECRET", "").strip(),
            whoop_client_id=env.get("WHOOP_CLIENT_ID", "").strip(),
            whoop_client_secret=env.get("WHOOP_CLIENT_SECRET", "").strip(),
            token_encryption_key=env.get("TOKEN_ENCRYPTION_KEY", "").strip(),
        )

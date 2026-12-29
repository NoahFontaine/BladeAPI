import os
from collections.abc import Mapping
from dataclasses import dataclass, field

from cryptography.fernet import Fernet


@dataclass(frozen=True)
class Settings:
    mongo_uri: str = field(repr=False)
    db_name: str
    firebase_project_id: str
    allowed_origins: tuple[str, ...]
    coach_emails: frozenset[str] = frozenset()
    auth_emulator: bool = False
    # Only needed for calendar sync
    frontend_url: str = ""
    google_client_id: str = ""
    google_client_secret: str = field(default="", repr=False)
    microsoft_client_id: str = ""
    microsoft_client_secret: str = field(default="", repr=False)
    token_encryption_key: str = field(default="", repr=False)

    def __post_init__(self):
        for name in ("google", "microsoft"):
            if bool(getattr(self, f"{name}_client_id")) != bool(getattr(self, f"{name}_client_secret")):
                raise RuntimeError(f"Set both {name.upper()}_CLIENT_ID and {name.upper()}_CLIENT_SECRET, or neither")
        if self.google_client_id or self.microsoft_client_id:
            if not self.frontend_url:
                raise RuntimeError("Set FRONTEND_URL in the environment, calendar sync needs it")
            try:
                Fernet(self.token_encryption_key)
            except ValueError:
                raise RuntimeError(
                    "Calendar sync needs a valid TOKEN_ENCRYPTION_KEY. Make one with: python -c "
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

        origins = tuple(o.rstrip("/") for o in items(required("ALLOWED_ORIGINS")))
        if any("*" in origin for origin in origins):
            raise RuntimeError("ALLOWED_ORIGINS must list exact origins, not a wildcard")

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
            frontend_url=env.get("FRONTEND_URL", "").strip().rstrip("/"),
            google_client_id=env.get("GOOGLE_CLIENT_ID", "").strip(),
            google_client_secret=env.get("GOOGLE_CLIENT_SECRET", "").strip(),
            microsoft_client_id=env.get("MICROSOFT_CLIENT_ID", "").strip(),
            microsoft_client_secret=env.get("MICROSOFT_CLIENT_SECRET", "").strip(),
            token_encryption_key=env.get("TOKEN_ENCRYPTION_KEY", "").strip(),
        )

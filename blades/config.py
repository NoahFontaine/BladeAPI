import os
from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    mongo_uri: str
    db_name: str
    firebase_project_id: str
    allowed_origins: tuple[str, ...]
    coach_emails: frozenset[str] = frozenset()
    auth_emulator: bool = False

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
        )

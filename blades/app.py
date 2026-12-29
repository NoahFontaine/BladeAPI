import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pymongo import AsyncMongoClient
from pymongo.errors import PyMongoError

from . import calendars, club, events, fitness, hidden, users, workouts
from .auth import guard
from .clock import Clock
from .config import Settings
from .db import prepare_indexes
from .kinds import FITNESS
from .providers import configured_providers
from .sync import Syncer
from .tokens import TokenVerifier

log = logging.getLogger(__name__)

READY_TIMEOUT = 2  # seconds


def create_app(settings: Settings, auto_sync: bool = False) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with AsyncMongoClient(settings.mongo_uri, tz_aware=True) as client:
            app.state.db = client[settings.db_name]
            await prepare_indexes(app.state.db)
            await FITNESS.delete_old_copies(app.state.db, app.state.clock.now())
            app.state.syncer = Syncer(app.state.db, settings, app.state.providers, app.state.clock)
            if not (auto_sync and app.state.providers):
                yield
                return
            task = asyncio.create_task(app.state.syncer.run_forever())
            try:
                yield
            finally:
                task.cancel()
                await asyncio.wait([task])  # before the database connection closes

    # The interactive docs are public, so they are only served locally.
    docs = {} if settings.auth_emulator else {"docs_url": None, "redoc_url": None, "openapi_url": None}
    app = FastAPI(title="BladeAPI", lifespan=lifespan, dependencies=[Depends(guard)], **docs)
    app.state.settings = settings
    app.state.verifier = TokenVerifier(settings.firebase_project_id, settings.auth_emulator)
    app.state.providers = configured_providers(settings)
    app.state.clock = Clock()

    app.add_middleware(JsonErrors)
    app.add_middleware(  # added last, so it is outermost and covers errors too
        CORSMiddleware,
        allow_origins=settings.allowed_origins,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=["Authorization", "Content-Type"],
    )
    app.add_exception_handler(RequestValidationError, validation_error)
    app.include_router(users.router)
    app.include_router(club.router)
    app.include_router(workouts.router)
    app.include_router(events.router)
    app.include_router(hidden.router)
    app.include_router(calendars.router)
    app.include_router(fitness.router)

    @app.get("/")
    async def root():
        return {"message": "Welcome to BladeAPI"}

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.get("/ready")
    async def ready(response: Response):
        """Also checks the database. Kept apart from /health, so a database outage does not make Render restart us."""
        try:
            async with asyncio.timeout(READY_TIMEOUT):
                await app.state.db.command("ping")
        except (PyMongoError, TimeoutError) as error:
            log.warning("Database not reachable: %s", type(error).__name__)
            response.status_code = 503
            return {"status": "unavailable"}
        return {"status": "ok"}

    return app


class JsonErrors:
    """Turns a crash into a JSON 500 inside the CORS middleware.

    Starlette's own handler runs outside it, so browsers would hide the response from the app.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        started = False

        async def tracked_send(message):
            nonlocal started
            started = True
            await send(message)

        try:
            await self.app(scope, receive, tracked_send)
        except Exception:
            if scope["type"] != "http" or started:
                raise
            log.exception("%s %s failed", scope["method"], scope["path"])
            await JSONResponse({"detail": "Something went wrong on our side"}, 500)(scope, receive, send)


async def validation_error(request: Request, error: RequestValidationError) -> JSONResponse:
    # FastAPI's own handler echoes the input, and crashes when that is NaN or broken unicode.
    details = [{k: e[k] for k in ("type", "loc", "msg")} for e in error.errors()]
    return JSONResponse({"detail": jsonable_encoder(details)}, 422)

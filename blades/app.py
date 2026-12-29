from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pymongo import AsyncMongoClient

from . import users, workouts
from .config import Settings
from .db import prepare_indexes
from .tokens import TokenVerifier


def create_app(settings: Settings) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with AsyncMongoClient(settings.mongo_uri) as client:
            app.state.db = client[settings.db_name]
            await prepare_indexes(app.state.db)
            yield

    # The interactive docs are public, so they are only served locally.
    docs = {} if settings.auth_emulator else {"docs_url": None, "redoc_url": None, "openapi_url": None}
    app = FastAPI(title="BladeAPI", lifespan=lifespan, **docs)
    app.state.settings = settings
    app.state.verifier = TokenVerifier(settings.firebase_project_id, settings.auth_emulator)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.allowed_origins,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=["Authorization", "Content-Type"],
    )
    app.add_exception_handler(RequestValidationError, validation_error)
    app.include_router(users.router)
    app.include_router(workouts.router)

    @app.get("/")
    async def root():
        return {"message": "Welcome to BladeAPI"}

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    return app


async def validation_error(request: Request, error: RequestValidationError) -> JSONResponse:
    # FastAPI's own handler echoes the input, and crashes when that is NaN or broken unicode.
    details = [{k: e[k] for k in ("type", "loc", "msg")} for e in error.errors()]
    return JSONResponse({"detail": jsonable_encoder(details)}, 422)

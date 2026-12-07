"""The FastAPI application: :func:`create_app` wires routes, auth and resources."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import timedelta

from fastapi import Depends, FastAPI, Request, Response
from fastapi.routing import APIRoute
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

import api
from api.auth import SessionSigner
from api.config import ApiSettings
from api.deps import Res, Resources, require_login
from api.routes import auth, control, data, events, overview
from api.schemas import HealthOut
from common.bus import RedisPublisher
from common.config import Settings
from common.logs import get_logger

__all__ = ["build_resources", "create_app"]

log = get_logger(__name__)

TITLE = "kalshi-trader API"


def build_resources(settings: Settings, api_settings: ApiSettings) -> Resources:
    """Connect to Postgres and Redis from settings (connections open lazily)."""
    if settings.database_url is None:
        raise ValueError("DATABASE_URL is not set (see .env.example)")
    engine = create_async_engine(settings.database_url.get_secret_value(), pool_pre_ping=True)
    redis = Redis.from_url(str(settings.redis_url))
    return Resources(
        settings=settings,
        api=api_settings,
        engine=engine,
        redis=redis,
        publisher=RedisPublisher(redis),
        signer=SessionSigner(
            api_settings.session_secret.get_secret_value(),
            timedelta(hours=api_settings.session_hours),
        ),
    )


def create_app(resources: Resources | None = None) -> FastAPI:
    """Build the app. With no ``resources`` (OpenAPI export) the routes exist but can't serve."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        yield
        if resources is not None:
            await resources.engine.dispose()
            await resources.redis.aclose()

    app = FastAPI(
        title=TITLE,
        version=api.__version__,
        description=(
            "REST and live events for the kalshi-trader dashboard. Every route except "
            "`/health` and `/auth/*` needs a session from `POST /auth/login`. Money, prices "
            "and contract counts are exact decimal strings."
        ),
        lifespan=lifespan,
        generate_unique_id_function=_operation_id,
    )
    app.state.resources = resources

    @app.get("/health", response_model=HealthOut, tags=["health"])
    async def health(resources: Res) -> HealthOut:
        """Public liveness check: can the API reach Postgres and Redis?"""
        database = redis_ok = True
        try:
            async with resources.engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
        except Exception:
            database = False
        try:
            await resources.redis.ping()
        except Exception:
            redis_ok = False
        ok = database and redis_ok
        return HealthOut(status="ok" if ok else "degraded", database=database, redis=redis_ok)

    protected = [Depends(require_login)]
    app.include_router(auth.router)
    app.include_router(overview.router, dependencies=protected)
    app.include_router(data.router, dependencies=protected)
    app.include_router(control.router, dependencies=protected)
    app.include_router(events.router)  # checks the session itself (WebSockets have no 401)

    @app.middleware("http")
    async def record(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        started = time.perf_counter()
        response = await call_next(request)
        route = request.scope.get("route")
        path = route.path if isinstance(route, APIRoute) else "unmatched"
        if request.app.state.resources is not None:
            request.app.state.resources.metrics.requests.labels(
                request.method, path, str(response.status_code)
            ).inc()
        if path == "/health":  # polled by the container healthcheck; keep logs quiet
            return response
        log.info(
            "request",
            method=request.method,
            route=path,
            status=response.status_code,
            ms=round((time.perf_counter() - started) * 1000, 1),
        )
        return response

    return app


def _operation_id(route: APIRoute) -> str:
    """Stable, readable operation ids (the route function's name) for generated clients."""
    return route.name

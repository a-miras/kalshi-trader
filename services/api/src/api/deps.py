"""Shared resources and FastAPI dependencies (database session, login check)."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import Depends, HTTPException, Request, WebSocket, status
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from api.auth import COOKIE_NAME, LoginThrottle, SessionSigner
from api.config import ApiSettings
from api.metrics import Metrics
from common.bus import Publisher
from common.config import Settings

__all__ = [
    "Clock",
    "DbSession",
    "Res",
    "Resources",
    "authenticated",
    "get_resources",
    "request_token",
    "require_login",
    "utc_now",
]

Clock = Callable[[], datetime]


def utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass
class Resources:
    """Everything a request handler may use, built once per app."""

    settings: Settings
    api: ApiSettings
    engine: AsyncEngine
    redis: Redis
    publisher: Publisher
    signer: SessionSigner
    metrics: Metrics = field(default_factory=Metrics)
    throttle: LoginThrottle = field(default_factory=LoginThrottle)
    clock: Clock = utc_now
    sessions: async_sessionmaker[AsyncSession] = field(init=False)

    def __post_init__(self) -> None:
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)


def get_resources(request: Request) -> Resources:
    resources: Resources = request.app.state.resources
    return resources


Res = Annotated[Resources, Depends(get_resources)]


async def _session(resources: Res) -> AsyncIterator[AsyncSession]:
    async with resources.sessions() as session:
        yield session


DbSession = Annotated[AsyncSession, Depends(_session)]


def request_token(headers: Any, cookies: Any) -> str | None:
    """The session token from ``Authorization: Bearer`` or the session cookie."""
    header = headers.get("authorization")
    if header:
        scheme, _, value = header.partition(" ")
        if scheme.lower() == "bearer" and value.strip():
            return str(value.strip())
    cookie = cookies.get(COOKIE_NAME)
    return str(cookie) if cookie else None


def authenticated(resources: Resources, conn: Request | WebSocket) -> bool:
    return resources.signer.verify(request_token(conn.headers, conn.cookies), resources.clock())


async def require_login(request: Request, resources: Res) -> None:
    """Dependency for every protected route: 401 unless the session is valid."""
    if not authenticated(resources, request):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="not logged in",
            headers={"WWW-Authenticate": "Bearer"},
        )

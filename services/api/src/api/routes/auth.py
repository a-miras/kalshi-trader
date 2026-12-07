"""Login, logout and session check."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, Response, status

from api.auth import COOKIE_NAME, check_password
from api.deps import Res, authenticated, request_token
from api.schemas import LoginRequest, SessionOut
from common.logs import get_logger

router = APIRouter(prefix="/auth", tags=["auth"])
log = get_logger(__name__)


@router.post("/login", response_model=SessionOut)
async def login(body: LoginRequest, response: Response, resources: Res) -> SessionOut:
    """Check the password and start a session (sets an HttpOnly cookie).

    The token is also returned in the ``X-Session-Token`` header for scripts.
    """
    now = resources.clock()
    if resources.throttle.blocked(now):
        resources.metrics.logins.labels("throttled").inc()
        log.warning("login throttled")
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS, "too many failed logins; try again in a few minutes"
        )
    if not check_password(body.password, resources.api.password.get_secret_value()):
        resources.throttle.record_failure(now)
        resources.metrics.logins.labels("failed").inc()
        log.warning("login failed")
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "wrong password")
    resources.throttle.reset()
    token, expires = resources.signer.issue(now)
    response.set_cookie(
        COOKIE_NAME,
        token,
        max_age=int(resources.signer.lifetime.total_seconds()),
        httponly=True,
        secure=resources.api.cookie_secure,
        samesite="strict",
        path="/",
    )
    response.headers["X-Session-Token"] = token
    resources.metrics.logins.labels("ok").inc()
    log.info("login ok")
    return SessionOut(authenticated=True, expires_at=expires)


@router.post("/logout", response_model=SessionOut)
async def logout(response: Response) -> SessionOut:
    """Clear the session cookie. (Tokens are stateless; they also expire on their own.)"""
    response.delete_cookie(COOKIE_NAME, path="/")
    return SessionOut(authenticated=False)


@router.get("/session", response_model=SessionOut)
async def session(request: Request, resources: Res) -> SessionOut:
    """Whether the caller is logged in. Never fails, so the dashboard can ask before login."""
    if not authenticated(resources, request):
        return SessionOut(authenticated=False)
    token = request_token(request.headers, request.cookies)
    assert token is not None
    return SessionOut(authenticated=True, expires_at=resources.signer.expires_at(token))

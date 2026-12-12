"""Browser login, session lookup, logout, and reusable CSRF dependencies."""

from hmac import compare_digest
from threading import BoundedSemaphore, Lock
from time import monotonic
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.requests import ClientDisconnect

from auth.passwords import MAX_PASSWORD_LENGTH
from auth.sessions import AuthenticatedUser, SESSION_LIFETIME, SessionService

_BODY_LIMIT = 16 * 1024
_LOGIN_LIMIT = 20
_LOGIN_WINDOW = 60
_MAX_TRACKED_CLIENTS = 1024


class LoginInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    identifier: str = Field(min_length=1, max_length=254)
    password: str = Field(
        min_length=1, max_length=MAX_PASSWORD_LENGTH,
        json_schema_extra={"format": "password", "writeOnly": True},
    )


class LoginGuard:
    """Bound Argon2 verification and throttle login attempts per client."""

    def __init__(self):
        self.slots = BoundedSemaphore(2)
        self._lock = Lock()
        self._clients = {}

    def allow(self, client):
        now = monotonic()
        with self._lock:
            self._clients = {
                address: state for address, state in self._clients.items() if state[0] > now
            }
            if client not in self._clients and len(self._clients) >= _MAX_TRACKED_CLIENTS:
                return False
            expiry, count = self._clients.get(client, (now + _LOGIN_WINDOW, 0))
            if count >= _LOGIN_LIMIT:
                return False
            self._clients[client] = (expiry, count + 1)
            return True


def _parse_origin(origin):
    parsed = urlsplit(origin)
    host = parsed.hostname
    secure = parsed.scheme == "https"
    if (
        not host or parsed.username is not None or parsed.password is not None
        or parsed.path not in {"", "/"} or parsed.query or parsed.fragment
        or not (secure or (parsed.scheme == "http" and host in {"localhost", "127.0.0.1", "::1"}))
    ):
        raise ValueError("Authentication requires an HTTPS origin or explicit loopback HTTP")
    port = parsed.port
    if port == 0:
        raise ValueError("Authentication origin has an invalid port")
    authority = f"[{host}]" if ":" in host else host
    if port is not None and port != (443 if secure else 80):
        authority = f"{authority}:{port}"
    return f"{parsed.scheme}://{authority}", secure


def _error(status, code, message, headers=None):
    raise HTTPException(status, {"error": code, "message": message}, headers=headers)


def _require_origin(request):
    if request.headers.getlist("origin") != [request.app.state.auth_origin]:
        _error(403, "INVALID_ORIGIN", "A matching Origin header is required")


def _cookie(request):
    return request.cookies.get(request.app.state.session_cookie)


def require_authenticated_user(request: Request):
    user = request.app.state.auth_sessions.resolve(_cookie(request))
    if user is None:
        _error(401, "AUTHENTICATION_REQUIRED", "Sign in to continue")
    return user


def require_csrf(request: Request):
    _require_origin(request)
    user = require_authenticated_user(request)
    tokens = request.headers.getlist("x-csrf-token")
    if (len(tokens) != 1 or len(tokens[0]) != 64 or not tokens[0].isascii()
            or not compare_digest(tokens[0], user.csrf_token)):
        _error(403, "INVALID_CSRF_TOKEN", "A valid session CSRF token is required")
    return user


async def _read_login(request):
    content_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if content_type != "application/json":
        _error(415, "UNSUPPORTED_MEDIA_TYPE", "Use application/json")
    body = bytearray()
    try:
        async for chunk in request.stream():
            if len(body) + len(chunk) > _BODY_LIMIT:
                _error(413, "REQUEST_TOO_LARGE", "Login request is too large")
            body.extend(chunk)
        return LoginInput.model_validate_json(body)
    except (ValidationError, ClientDisconnect):
        _error(400, "INVALID_REQUEST", "Send an identifier and password")


def mount_auth(product, engine, origin):
    """Mount only on the product facade using its server-selected engine."""
    origin, secure = _parse_origin(origin)
    cookie_name = "__Host-sec450_session" if secure else "sec450_local_session"
    cookie_options = {"httponly": True, "samesite": "lax", "secure": secure, "path": "/"}
    sessions = SessionService(engine)
    guard = LoginGuard()
    app = FastAPI(title="SEC450 Account Authentication", redirect_slashes=False)

    for application in (product, app):
        application.state.auth_origin = origin
        application.state.session_cookie = cookie_name
        application.state.auth_sessions = sessions

    @app.middleware("http")
    async def prevent_caching(request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(HTTPException)
    async def format_error(request, exc):
        return JSONResponse(exc.detail, status_code=exc.status_code, headers=exc.headers)

    @app.post("/login", openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": LoginInput.model_json_schema()}},
        }
    })
    async def login(request: Request, response: Response) -> AuthenticatedUser:
        _require_origin(request)
        credentials = await _read_login(request)
        client = request.client.host if request.client else "unknown"
        if not guard.slots.acquire(blocking=False):
            _error(429, "LOGIN_THROTTLED", "Try signing in again shortly", {"Retry-After": "1"})
        try:
            if not guard.allow(client):
                _error(429, "LOGIN_THROTTLED", "Try signing in again shortly", {"Retry-After": "60"})
            token = await run_in_threadpool(
                sessions.login, credentials.identifier, credentials.password, _cookie(request),
            )
        finally:
            guard.slots.release()
        if token is None:
            _error(401, "INVALID_CREDENTIALS", "Invalid identifier or password")
        user = await run_in_threadpool(sessions.resolve, token)
        if user is None:
            _error(401, "INVALID_CREDENTIALS", "Invalid identifier or password")
        response.set_cookie(cookie_name, token, max_age=int(SESSION_LIFETIME.total_seconds()), **cookie_options)
        return user

    @app.get("/me")
    def me(user: AuthenticatedUser = Depends(require_authenticated_user)) -> AuthenticatedUser:
        return user

    @app.post("/logout", dependencies=[Depends(require_csrf)], status_code=204, openapi_extra={
        "parameters": [{
            "name": "X-CSRF-Token", "in": "header", "required": True,
            "schema": {"type": "string"},
        }],
    })
    def logout(request: Request):
        sessions.logout(_cookie(request))
        response = Response(status_code=204)
        response.delete_cookie(cookie_name, **cookie_options)
        return response

    product.mount("/auth", app)

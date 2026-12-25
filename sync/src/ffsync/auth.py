"""Who may call /sync.

FireflySessions: the caller's own Firefly sign-in (cookies + X-XSRF-TOKEN, or a bearer token) is
forwarded to Firefly, and the request passes only for an allowed user with a live web session.
Firefly checks the XSRF header against the cookie, which also blocks cross-site requests.

CloudflareAccess: the request must carry a Cf-Access-Jwt-Assertion signed by your Access team for
this application, so nothing reaches /sync without passing Cloudflare Access first.
"""

from __future__ import annotations

import hashlib
import logging
import time
from dataclasses import dataclass
from typing import Any, Protocol

import httpx
import jwt
from jwt import PyJWKClient, PyJWKClientConnectionError, PyJWKClientError
from starlette.concurrency import run_in_threadpool
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

log = logging.getLogger("ffsync")

FORWARDED = ("cookie", "x-xsrf-token", "authorization")
ACCESS_HEADER = "cf-access-jwt-assertion"
ACCESS_DOMAIN = ".cloudflareaccess.com"


@dataclass
class Denied:
    status: int
    message: str


class Guard(Protocol):
    async def check(self, request: Request) -> Denied | None: ...


class AllOf:
    def __init__(self, *guards: Guard):
        self.guards = guards

    async def check(self, request: Request) -> Denied | None:
        for guard in self.guards:
            denied = await guard.check(request)
            if denied:
                return denied
        return None


class FireflySessions:
    signed_out = Denied(401, "sign in to Firefly first")
    unknown = Denied(503, "cannot check the Firefly session right now")

    def __init__(self, http: httpx.AsyncClient, allowed: set[str], ttl: float = 30, size: int = 256):
        self.http = http
        self.allowed = {a.strip().lower() for a in allowed if a.strip()}
        if not self.allowed:
            raise ValueError("no Firefly user is allowed to use the sync API")
        self.ttl = ttl
        self.size = size
        self.cache: dict[str, float] = {}

    async def check(self, request: Request) -> Denied | None:
        headers = {k: request.headers[k] for k in FORWARDED if k in request.headers}
        if "cookie" not in headers and "authorization" not in headers:
            return self.signed_out
        key = hashlib.sha256(repr(sorted(headers.items())).encode()).hexdigest()
        if self.cache.get(key, 0) > time.monotonic():
            return None
        denied = await self._user(headers)
        if denied is None and "authorization" not in headers:
            denied = await self._web_session(headers["cookie"])
        if denied is None:
            self._remember(key)
        return denied

    async def _get(self, path: str, headers: dict[str, str]) -> httpx.Response | None:
        try:
            return await self.http.get(
                path, headers={**headers, "Accept": "application/json", "X-Requested-With": "XMLHttpRequest"}
            )
        except httpx.HTTPError as error:
            log.warning("auth: Firefly unreachable: %s", error)
            return None

    async def _user(self, headers: dict[str, str]) -> Denied | None:
        response = await self._get("/api/v1/about/user", headers)
        if response is None:
            return self.unknown
        if response.status_code in (401, 403, 419):
            return self.signed_out
        if response.status_code != 200:
            log.warning("auth: Firefly answered %s", response.status_code)
            return self.unknown
        try:
            user = response.json()["data"]
            ids = {str(user["id"]).lower(), str(user["attributes"]["email"]).lower()}
        except (ValueError, KeyError, TypeError):
            log.warning("auth: unexpected answer from Firefly")
            return self.unknown
        if not ids & self.allowed:
            log.warning("auth: Firefly user %s is not allowed to use sync", user["attributes"].get("email"))
            return self.signed_out
        return None

    async def _web_session(self, cookie: str) -> Denied | None:
        """The API cookie outlives logout; the web session does not, and it also knows about pending MFA."""
        response = await self._get("/json/intro/ffui", {"Cookie": cookie})
        if response is None or response.status_code >= 500:
            return self.unknown
        try:
            live = response.status_code == 200 and isinstance(response.json(), list)
        except ValueError:
            live = False
        return None if live else self.signed_out

    def _remember(self, key: str) -> None:
        at = time.monotonic()
        if len(self.cache) >= self.size:
            self.cache = {k: until for k, until in self.cache.items() if until > at}
            if len(self.cache) >= self.size:
                self.cache.clear()
        self.cache[key] = at + self.ttl


def team_url(team: str) -> str:
    name = team.strip().removeprefix("https://").removeprefix("http://").rstrip("/")
    if not name:
        raise ValueError("Cloudflare Access team is empty")
    return f"https://{name if name.endswith(ACCESS_DOMAIN) else name + ACCESS_DOMAIN}"


class CloudflareAccess:
    missing = Denied(401, "request did not pass Cloudflare Access")
    unknown = Denied(503, "cannot fetch Cloudflare Access keys right now")

    def __init__(self, team: str, aud: str, jwks: Any = None, leeway: int = 30):
        self.issuer = team_url(team)
        self.aud = aud.strip()
        if not self.aud:
            raise ValueError("Cloudflare Access application AUD is empty")
        self.jwks = jwks or PyJWKClient(f"{self.issuer}/cdn-cgi/access/certs", cache_keys=True, lifespan=3600, timeout=10)
        self.leeway = leeway

    async def check(self, request: Request) -> Denied | None:
        token = request.headers.get(ACCESS_HEADER)
        if not token:
            return self.missing
        try:
            key = await run_in_threadpool(self.jwks.get_signing_key_from_jwt, token)
        except PyJWKClientConnectionError as error:
            log.warning("auth: Cloudflare Access keys unreachable: %s", error)
            return self.unknown
        except (PyJWKClientError, jwt.InvalidTokenError):
            return self.missing
        try:
            jwt.decode(
                token,
                key.key,
                algorithms=["RS256"],
                audience=self.aud,
                issuer=self.issuer,
                leeway=self.leeway,
                options={"require": ["exp", "iss", "aud"]},
            )
        except jwt.InvalidTokenError as error:
            log.warning("auth: rejected Cloudflare Access token: %s", error)
            return self.missing
        return None


class RequireAuth(BaseHTTPMiddleware):
    def __init__(self, app, guard: Guard):
        super().__init__(app)
        self.guard = guard

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        denied = await self.guard.check(request)
        if denied:
            return JSONResponse({"error": denied.message}, denied.status)
        return await call_next(request)


def owner(firefly_url: str, token: str) -> str:
    """Firefly user id the core's own token belongs to: the default and only allowed user."""
    response = httpx.get(
        firefly_url.rstrip("/") + "/api/v1/about/user",
        headers={"Accept": "application/json", "Authorization": f"Bearer {token}"},
        timeout=30,
    )
    response.raise_for_status()
    return str(response.json()["data"]["id"])

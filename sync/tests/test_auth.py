# The sync API answers only callers whose own Firefly sign-in belongs to an allowed user. No Firefly needed: uv run --with pytest pytest tests/test_auth.py

import httpx
import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.middleware import Middleware
from starlette.testclient import TestClient

from ffsync.auth import FireflySessions, RequireAuth

USERS = {"owner-session": ("1", "Owner@example.com"), "guest-session": ("2", "guest@example.com")}


class FakeFirefly:
    def __init__(self):
        self.calls = 0
        self.down = False
        self.logged_out: set[str] = set()
        self.mfa_pending: set[str] = set()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        if self.down:
            raise httpx.ConnectError("down")
        session = request.headers.get("cookie", "").removeprefix("laravel_token=")
        if request.url.path == "/json/intro/ffui":
            if session in self.mfa_pending:
                return httpx.Response(200, json={"mfa": True})
            if session in USERS and session not in self.logged_out:
                return httpx.Response(200, json=[])
            return httpx.Response(401, json={"message": "Unauthenticated."})
        assert request.url.path == "/api/v1/about/user"
        if request.headers.get("authorization") == "Bearer owner-token":
            return httpx.Response(200, json={"data": {"id": "1", "attributes": {"email": "owner@example.com"}}})
        if session not in USERS or request.headers.get("x-xsrf-token") != "xsrf":
            return httpx.Response(401, json={"message": "Unauthenticated."})
        uid, email = USERS[session]
        return httpx.Response(200, json={"data": {"id": uid, "attributes": {"email": email}}})


@pytest.fixture
def firefly():
    return FakeFirefly()


def app(firefly: FakeFirefly, allowed: set[str]) -> TestClient:
    guard = FireflySessions(httpx.AsyncClient(transport=httpx.MockTransport(firefly), base_url="http://ff"), allowed)

    async def secret(_):
        return JSONResponse({"ok": True})

    routes = [Route("/sync/plugins", secret), Route("/sync/run", secret, methods=["POST"])]
    return TestClient(Starlette(routes=routes, middleware=[Middleware(RequireAuth, guard=guard)]))


def signed_in(session: str, xsrf: str = "xsrf") -> dict[str, str]:
    return {"Cookie": f"laravel_token={session}", "X-XSRF-TOKEN": xsrf}


def test_no_credentials_is_rejected_without_asking_firefly(firefly):
    client = app(firefly, {"1"})
    assert client.get("/sync/plugins").status_code == 401
    assert client.post("/sync/run").status_code == 401
    assert firefly.calls == 0


def test_owner_passes(firefly):
    client = app(firefly, {"1"})
    assert client.get("/sync/plugins", headers=signed_in("owner-session")).json() == {"ok": True}
    assert client.post("/sync/run", headers=signed_in("owner-session")).status_code == 200


def test_allowed_by_email_case_insensitive(firefly):
    assert app(firefly, {"owner@EXAMPLE.com"}).get("/sync/plugins", headers=signed_in("owner-session")).status_code == 200


def test_other_firefly_user_is_rejected(firefly):
    assert app(firefly, {"1"}).get("/sync/plugins", headers=signed_in("guest-session")).status_code == 401


def test_bad_session_or_missing_xsrf_is_rejected(firefly):
    client = app(firefly, {"1"})
    assert client.get("/sync/plugins", headers=signed_in("forged")).status_code == 401
    assert client.post("/sync/run", headers={"Cookie": "laravel_token=owner-session"}).status_code == 401
    assert client.post("/sync/run", headers=signed_in("owner-session", xsrf="wrong")).status_code == 401


def test_success_is_cached_failures_are_not(firefly):
    client = app(firefly, {"1"})
    for _ in range(3):
        client.get("/sync/plugins", headers=signed_in("owner-session"))
    assert firefly.calls == 2
    for _ in range(3):
        client.get("/sync/plugins", headers=signed_in("forged"))
    assert firefly.calls == 5


def test_api_cookie_after_logout_is_rejected(firefly):
    firefly.logged_out.add("owner-session")
    assert app(firefly, {"1"}).get("/sync/plugins", headers=signed_in("owner-session")).status_code == 401


def test_pending_mfa_is_rejected(firefly):
    firefly.mfa_pending.add("owner-session")
    assert app(firefly, {"1"}).get("/sync/plugins", headers=signed_in("owner-session")).status_code == 401


def test_bearer_token_of_owner_passes(firefly):
    client = app(firefly, {"1"})
    assert client.post("/sync/run", headers={"Authorization": "Bearer owner-token"}).status_code == 200
    assert client.post("/sync/run", headers={"Authorization": "Bearer stolen"}).status_code == 401


def test_firefly_down_fails_closed(firefly):
    firefly.down = True
    assert app(firefly, {"1"}).get("/sync/plugins", headers=signed_in("owner-session")).status_code == 503


def test_empty_allow_list_refuses_to_start(firefly):
    with pytest.raises(ValueError):
        app(firefly, {" "})

# Only requests carrying a Cloudflare Access JWT signed for this application pass. No network: uv run --with pytest pytest tests/test_access.py

import base64
import hashlib
import hmac
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt import PyJWKClient
from jwt.algorithms import RSAAlgorithm
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from ffsync.auth import AllOf, CloudflareAccess, Denied, RequireAuth, team_url

TEAM = "https://myteam.cloudflareaccess.com"
AUD = "a1b2c3d4e5f6aud"
KID = "key-1"


def rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


SIGNING = rsa_key()
OTHER = rsa_key()


def jwks_body(*keys):
    jwks = []
    for kid, key in keys:
        jwk = json.loads(RSAAlgorithm.to_jwk(key.public_key()))
        jwks.append({**jwk, "kid": kid, "alg": "RS256", "use": "sig"})
    return json.dumps({"keys": jwks, "public_cert": {"kid": KID, "cert": "..."}, "public_certs": []}).encode()


@pytest.fixture
def certs():
    state = {"body": jwks_body((KID, SIGNING)), "hits": 0}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            state["hits"] += 1
            assert self.path == "/cdn-cgi/access/certs"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(state["body"])

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state["url"] = f"http://127.0.0.1:{server.server_port}/cdn-cgi/access/certs"
    yield state
    server.shutdown()


def token(key=SIGNING, kid=KID, **claims):
    now = int(time.time())
    body = {"aud": [AUD], "iss": TEAM, "email": "me@example.com", "iat": now, "nbf": now, "exp": now + 600, **claims}
    return jwt.encode({k: v for k, v in body.items() if v is not None}, key, algorithm="RS256", headers={"kid": kid})


def app(guard) -> TestClient:
    async def secret(_):
        return JSONResponse({"ok": True})

    return TestClient(Starlette(routes=[Route("/sync/plugins", secret)], middleware=[Middleware(RequireAuth, guard=guard)]))


def access(certs) -> CloudflareAccess:
    return CloudflareAccess("myteam", AUD, jwks=PyJWKClient(certs["url"], cache_keys=True, lifespan=3600, timeout=5))


def call(client, value):
    headers = {"Cf-Access-Jwt-Assertion": value} if value is not None else {}
    return client.get("/sync/plugins", headers=headers)


def test_valid_token_passes(certs):
    assert call(app(access(certs)), token()).json() == {"ok": True}


def test_keys_are_fetched_once(certs):
    client = app(access(certs))
    for _ in range(3):
        assert call(client, token()).status_code == 200
    assert certs["hits"] == 1


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "not-a-jwt",
        token(aud=["some-other-app"]),
        token(iss="https://attacker.cloudflareaccess.com"),
        token(exp=int(time.time()) - 3600, iat=int(time.time()) - 7200, nbf=int(time.time()) - 7200),
        token(nbf=int(time.time()) + 3600),
        token(exp=None),
        token(aud=None),
        token(key=OTHER),
        token(kid="unknown-key"),
        jwt.encode({"aud": [AUD], "iss": TEAM, "exp": int(time.time()) + 600}, None, algorithm="none"),
    ],
    ids=[
        "missing",
        "empty",
        "garbage",
        "other-application",
        "other-team",
        "expired",
        "not-yet-valid",
        "no-exp",
        "no-aud",
        "forged-signature",
        "unknown-kid",
        "alg-none",
    ],
)
def test_bad_tokens_are_rejected(certs, value):
    response = call(app(access(certs)), value)
    assert response.status_code == 401
    assert response.json() == {"error": "request did not pass Cloudflare Access"}


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def test_hs256_with_public_key_as_secret_is_rejected(certs):
    public = RSAAlgorithm.to_jwk(SIGNING.public_key()).encode()
    head = b64(json.dumps({"alg": "HS256", "kid": KID, "typ": "JWT"}).encode())
    body = b64(json.dumps({"aud": [AUD], "iss": TEAM, "exp": int(time.time()) + 600}).encode())
    mac = hmac.new(public, f"{head}.{body}".encode(), hashlib.sha256).digest()
    assert call(app(access(certs)), f"{head}.{body}.{b64(mac)}").status_code == 401


def test_rotated_key_is_picked_up_after_cooldown(certs):
    jwks = PyJWKClient(certs["url"], cache_keys=True, lifespan=3600, timeout=5, cooldown_duration=0)
    client = app(CloudflareAccess("myteam", AUD, jwks=jwks))
    assert call(client, token()).status_code == 200
    rotated = rsa_key()
    certs["body"] = jwks_body(("key-2", rotated), (KID, SIGNING))
    assert call(client, token(key=rotated, kid="key-2")).status_code == 200


def test_unknown_kids_do_not_hammer_cloudflare(certs):
    client = app(access(certs))
    assert call(client, token()).status_code == 200
    for i in range(20):
        assert call(client, token(kid=f"forged-{i}")).status_code == 401
    assert certs["hits"] == 1


def test_keys_unreachable_fails_closed():
    guard = CloudflareAccess("myteam", AUD, jwks=PyJWKClient("http://127.0.0.1:9/cdn-cgi/access/certs", timeout=2))
    assert call(app(guard), token()).status_code == 503


def test_access_runs_before_firefly(certs):
    class Firefly:
        calls = 0

        async def check(self, request):
            Firefly.calls += 1
            return None

    client = app(AllOf(access(certs), Firefly()))
    assert call(client, None).status_code == 401
    assert Firefly.calls == 0
    assert call(client, token()).status_code == 200
    assert Firefly.calls == 1


def test_firefly_denial_still_applies_after_access(certs):
    class SignedOut:
        async def check(self, request):
            return Denied(401, "sign in to Firefly first")

    response = call(app(AllOf(access(certs), SignedOut())), token())
    assert response.status_code == 401
    assert response.json() == {"error": "sign in to Firefly first"}


@pytest.mark.parametrize("team", ["myteam", "myteam.cloudflareaccess.com", "https://myteam.cloudflareaccess.com/"])
def test_team_forms(team):
    assert team_url(team) == TEAM


def test_empty_config_refuses():
    with pytest.raises(ValueError):
        CloudflareAccess(" ", AUD)
    with pytest.raises(ValueError):
        CloudflareAccess("myteam", " ")


def test_server_refuses_half_config(monkeypatch):
    from ffsync.server import access_guard

    monkeypatch.setenv("FFSYNC_ACCESS_TEAM", "myteam")
    monkeypatch.delenv("FFSYNC_ACCESS_AUD", raising=False)
    with pytest.raises(SystemExit):
        access_guard()
    monkeypatch.delenv("FFSYNC_ACCESS_TEAM")
    monkeypatch.setenv("FFSYNC_REQUIRE_ACCESS", "1")
    with pytest.raises(SystemExit):
        access_guard()
    monkeypatch.delenv("FFSYNC_REQUIRE_ACCESS")
    assert access_guard() == []
    monkeypatch.setenv("FFSYNC_ACCESS_TEAM", "myteam")
    monkeypatch.setenv("FFSYNC_ACCESS_AUD", AUD)
    assert isinstance(access_guard()[0], CloudflareAccess)

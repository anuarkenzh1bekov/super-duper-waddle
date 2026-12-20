"""API checks that do not need a DB: error format, CSRF, OpenAPI."""

import pytest
from fastapi.testclient import TestClient

from af_api.app import create_app
from af_common.settings import Settings
from af_common.tokens import hash_token

ADMIN = "admin-token-for-tests"


@pytest.fixture
def client():
    app = create_app(Settings(admin_token_hash=hash_token(ADMIN), cookie_secure=False))
    return TestClient(app, base_url="http://testserver")


def test_unsafe_request_without_csrf_header_is_rejected(client):
    r = client.post("/v1/auth/login", json={"token": "x"})
    assert r.status_code == 403 and r.json()["code"] == "csrf_failed"
    assert r.headers["content-type"].startswith("application/problem+json")


def test_wrong_token_is_401_with_code_only(client):
    r = client.post("/v1/auth/login", json={"token": "nope"}, headers={"x-af-csrf": "1"})
    assert r.status_code == 401
    body = r.json()
    assert body["code"] == "unauthenticated" and set(body) == {"type", "title", "status", "code", "params"}


def test_validation_error_has_no_localized_text(client):
    r = client.post("/v1/auth/login", json={}, headers={"x-af-csrf": "1"})
    assert r.status_code == 422 and r.json()["code"] == "validation_error"
    assert all(set(e) == {"loc", "type"} for e in r.json()["params"]["errors"])


def test_protected_routes_need_auth(client):
    for path in ("/v1/matches", "/v1/auth/me"):
        assert client.get(path).status_code == 401


def test_security_headers_and_health(client):
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.headers["x-content-type-options"] == "nosniff" and r.headers["cache-control"] == "no-store"


def test_bearer_admin_skips_csrf_header(client):
    r = client.get("/v1/auth/me", headers={"authorization": f"Bearer {ADMIN}"})
    assert r.status_code == 200 and r.json()["kind"] == "admin"
    assert client.get("/v1/auth/me", headers={"authorization": "Bearer wrong"}).status_code == 401


def test_question_endpoints_require_admin(client):
    mid = "11111111-1111-1111-1111-111111111111"
    assert client.post(f"/v1/matches/{mid}/questions", json={"text": "hi"}).status_code in (401, 403)
    assert client.get(f"/v1/hypotheses/{mid}").status_code == 401
    assert client.get(f"/v1/matches/{mid}/hypotheses").status_code == 401
    r = client.post(f"/v1/matches/{mid}/questions", json={"text": "x" * 501},
                    headers={"authorization": f"Bearer {ADMIN}"})
    assert r.status_code == 422  # validated before any database access

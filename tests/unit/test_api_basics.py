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


def test_rate_limiter_sliding_window():
    from af_api.ratelimit import RateLimiter

    now = [0.0]
    rl = RateLimiter(clock=lambda: now[0])
    assert [rl.check("k", 3, 60) for _ in range(3)] == [0.0, 0.0, 0.0]
    wait = rl.check("k", 3, 60)
    assert 0 < wait <= 60
    assert rl.check("other", 3, 60) == 0.0  # keys are independent
    now[0] = 61.0
    assert rl.check("k", 3, 60) == 0.0  # the window has slid past the old hits
    rl.record("f", 600)
    assert rl.peek("f", 1, 600) > 0 and rl.peek("f", 2, 600) == 0.0
    rl.sweep(max_age_s=10)
    assert "k" not in rl._hits or rl._hits["k"]


def test_login_failures_are_throttled_but_successes_are_not(client):
    s = client.app.state.settings
    h = {"x-af-csrf": "1"}
    for _ in range(s.rate_limit_login_failures_per_10min):
        assert client.post("/v1/auth/login", json={"token": "nope"}, headers=h).status_code == 401
    r = client.post("/v1/auth/login", json={"token": "nope"}, headers=h)
    assert r.status_code == 429 and r.json()["code"] == "rate_limited" and int(r.headers["retry-after"]) > 0
    # even the right token is refused from this address until the window passes
    assert client.post("/v1/auth/login", json={"token": ADMIN}, headers=h).status_code == 429


def test_per_ip_limit_and_metrics_endpoint():
    app = create_app(Settings(admin_token_hash=hash_token(ADMIN), cookie_secure=False, rate_limit_ip_per_minute=3))
    c = TestClient(app)
    assert [c.get("/v1/auth/me").status_code for _ in range(3)] == [401, 401, 401]
    r = c.get("/v1/auth/me")
    assert r.status_code == 429 and "retry-after" in r.headers
    assert c.get("/healthz").status_code == 200  # probes are never throttled
    body = c.get("/metrics").text
    assert 'af_api_requests_total{method="GET",route="/v1/auth/me",status="401"} 3.0' in body
    assert "af_api_request_seconds_bucket" in body
    assert "/v1/auth/me?" not in body  # labels use route templates, never raw URLs


def test_security_headers_are_added_to_every_response(client):
    r = client.get("/v1/auth/me")
    assert r.headers["x-content-type-options"] == "nosniff" and r.headers["cache-control"] == "no-store"
    assert r.headers["x-frame-options"] == "DENY" and r.headers["referrer-policy"] == "no-referrer"


def test_ip_rate_limit_returns_429_with_retry_after():
    app = create_app(Settings(admin_token_hash=hash_token(ADMIN), rate_limit_ip_per_minute=2))
    c = TestClient(app)
    assert [c.get("/v1/auth/me").status_code for _ in range(2)] == [401, 401]
    r = c.get("/v1/auth/me")
    assert r.status_code == 429 and r.json()["code"] == "rate_limited" and int(r.headers["retry-after"]) >= 1


def test_guard_sweeps_idle_limiter_keys(monkeypatch):
    import af_api.app as appmod
    monkeypatch.setattr(appmod._Guard, "SWEEP_EVERY_S", -1)  # sweep on every request
    app = create_app(Settings(admin_token_hash=hash_token(ADMIN)))
    app.state.limiter.check("ip:old", 10, 60)
    app.state.limiter._hits["ip:old"].clear()  # an idle key, as left behind by a one-time visitor
    TestClient(app).get("/v1/auth/me")
    assert "ip:old" not in app.state.limiter._hits


def test_scope_of_one_match_is_its_own_id_for_the_admin_and_the_link_for_a_guest():
    import uuid

    from af_api.security import Principal

    own, foreign = uuid.uuid4(), uuid.uuid4()
    guest = Principal("share", own, uuid.uuid4())
    # the path id is never the scope of a guest: a foreign path reads the own match, which the access check then refuses
    assert guest.scope_for(foreign) == str(own)
    assert Principal("admin").scope_for(foreign) == str(foreign)

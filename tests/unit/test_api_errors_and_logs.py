"""Errors, limits, request logs and metrics of the api without a database."""

import json
import logging
import threading
import uuid
from contextlib import contextmanager

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient

from af_api.agent_client import AgentBusy, HttpAgentClient
from af_api.app import create_app
from af_api.errors import STATUS, problem
from af_api.ratelimit import TrustedProxy, client_ip
from af_common.jsonlog import JsonFormatter, log_context
from af_common.settings import Settings
from af_common.tokens import hash_token
from af_contracts.errors import ErrorCode

ADMIN = "admin-token-for-tests"
AUTH = {"authorization": f"Bearer {ADMIN}"}
ORIGIN = "http://front.test"


class BrokenDb:
    def __init__(self, exc):
        self.exc = exc

    @contextmanager
    def tx(self, scope=None):
        raise self.exc
        yield

    def check(self):
        raise self.exc


def client(exc=None, **kw):
    app = create_app(Settings(admin_token_hash=hash_token(ADMIN), cookie_secure=False, cors_origins=[ORIGIN], **kw))
    app.state.db = BrokenDb(exc or RuntimeError("boom in the database layer"))
    return TestClient(app, raise_server_exceptions=False)


def records(caplog, logger="af.api"):
    return [json.loads(JsonFormatter().format(r)) for r in caplog.records if r.name == logger]


@pytest.fixture(autouse=True)
def _level(caplog):
    caplog.set_level(logging.INFO)


def assert_common_headers(r):
    assert r.headers["x-content-type-options"] == "nosniff" and r.headers["x-frame-options"] == "DENY"
    assert r.headers["access-control-allow-origin"] == ORIGIN and r.headers["x-request-id"]


def test_unexpected_error_is_answered_logged_and_counted(caplog):
    c = client()
    r = c.get("/v1/matches", headers={**AUTH, "origin": ORIGIN})
    assert r.status_code == 500 and r.json()["code"] == "internal_error" and "boom" not in r.text
    assert_common_headers(r)
    failure = next(x for x in records(caplog) if "error" in x)
    assert failure["error"]["message"] == "boom in the database layer"
    assert failure["request_id"] == r.headers["x-request-id"] and "/v1/matches" in failure["msg"]
    assert any("in list_matches" in line for line in failure["error"]["trace"])
    assert 'af_api_requests_total{method="GET",route="/v1/matches",status="500"} 1.0' in c.get("/metrics").text


@pytest.mark.parametrize("exc", [psycopg.OperationalError("connection refused"),
                                 psycopg.errors.QueryCanceled("statement timeout")])
def test_unavailable_database_is_503_and_not_an_internal_error(caplog, exc):
    r = client(exc).get("/v1/matches", headers=AUTH)
    assert r.status_code == 503 and r.json()["code"] == "service_unavailable" and "retry-after" in r.headers
    assert any("hint" in x.get("error", {}) for x in records(caplog))


def test_readiness_says_why(caplog):
    assert client(psycopg.OperationalError("connection refused")).get("/readyz").status_code == 503
    assert any(x.get("error", {}).get("message") == "connection refused" for x in records(caplog))


def test_request_log_has_the_reason_and_no_token(caplog):
    c = client()
    c.get("/v1/shared/very-secret-token", headers={"x-request-id": "front-12345678"})
    c.post("/v1/auth/login", json={}, headers={"x-af-csrf": "1"})
    c.post("/v1/auth/login", json={"token": "x"})
    recs = records(caplog, "af.access")
    assert not [r for r in caplog.records if r.name.startswith("af.") and "very-secret-token" in r.getMessage()]
    assert "very-secret-token" not in json.dumps(recs + records(caplog))
    assert recs[0]["request_id"] == "front-12345678" and recs[0]["status"] == 500
    assert recs[1]["error_code"] == "validation_error" and recs[1]["problems"] == ["body.token: missing"]
    assert recs[2]["error_code"] == "csrf_failed" and {"method", "path", "ms", "client"} <= set(recs[2])


def test_probes_are_not_logged_when_fine(caplog):
    c = client()
    c.get("/healthz")
    c.get("/metrics")
    assert records(caplog, "af.access") == []


def test_unsafe_request_id_is_replaced():
    r = client().get("/healthz", headers={"x-request-id": "a b\tc<script>"})
    assert "script" not in r.headers["x-request-id"] and len(r.headers["x-request-id"]) >= 16


def test_refused_by_the_limit_is_counted_and_has_all_headers():
    c = client(rate_limit_ip_per_minute=1)
    c.get("/v1/auth/me", headers=AUTH)
    r = c.get("/v1/auth/me", headers={**AUTH, "origin": ORIGIN})
    assert r.status_code == 429 and int(r.headers["retry-after"]) > 0
    assert_common_headers(r)
    assert 'route="(refused)",status="429"} 1.0' in c.get("/metrics").text


def test_unknown_methods_and_paths_do_not_create_new_metric_labels():
    c = client()
    for i in range(3):
        c.request(f"X{i}", f"/nope/{i}", headers={"x-af-csrf": "1"})
    body = c.get("/metrics").text
    assert 'method="other",route="(unmatched)"' in body and "nope" not in body and 'method="X' not in body


# ------------------------------------------------------------------ addresses behind the proxy
def test_the_address_added_by_the_proxy_is_used():
    class Req:
        def __init__(self, xff, proxy):
            self.headers = {"x-forwarded-for": xff} if xff else {}
            self.client = type("C", (), {"host": "10.0.0.1"})()
            st = type("S", (), {"proxy": TrustedProxy(proxy)})()
            self.app = type("A", (), {"state": st})()

    assert client_ip(Req("6.6.6.6, 203.0.113.7", "10.0.0.1")) == "203.0.113.7"  # the first one is sent by the client
    assert client_ip(Req("203.0.113.7", "10.0.0.1")) == "203.0.113.7"
    assert client_ip(Req("203.0.113.7", "")) == "10.0.0.1"
    assert client_ip(Req("203.0.113.7", "10.0.0.2")) == "10.0.0.1"  # another container of the network
    assert client_ip(Req("", "10.0.0.1")) == "10.0.0.1"


def test_the_address_of_the_proxy_is_looked_up_again_and_nobody_waits_for_it(monkeypatch):
    """The container of the proxy starts after the api, and has a new address after a restart."""
    from af_api import ratelimit

    answers, asked = [OSError("unknown name"), ["10.0.0.7"], ["10.0.0.9"], OSError("away")], threading.Semaphore(0)

    def getaddrinfo(name, port):
        assert name == "caddy"
        try:
            a = answers.pop(0)
            if isinstance(a, OSError):
                raise a
            return [(0, 0, 0, "", (ip, 0)) for ip in a]
        finally:
            asked.release()

    monkeypatch.setattr(ratelimit.socket, "getaddrinfo", getaddrinfo)
    proxy = TrustedProxy("caddy")

    def ask(address):
        for t in [t for t in threading.enumerate() if t.name == "proxy-address"]:
            t.join(5)
        return address in proxy

    assert "10.0.0.7" not in proxy and asked.acquire(timeout=5)  # the name is not known yet
    assert not ask("10.0.0.7") and len(answers) == 3  # asked a moment ago: not again at once
    monkeypatch.setattr(TrustedProxy, "UNKNOWN_S", 0.0)
    assert not ask("10.0.0.7") and ask("10.0.0.7")
    assert not ask("10.0.0.9") and ask("10.0.0.9") and not ask("10.0.0.7")
    assert ask("10.0.0.9")  # the name cannot be looked up at the moment: the last answer stays
    assert "10.0.0.1" not in TrustedProxy("") and "" not in TrustedProxy("")


def test_a_wrong_method_is_not_an_invalid_value():
    r = client().patch("/v1/auth/login", json={}, headers={"x-af-csrf": "1"})
    assert (r.status_code, r.json()["code"], r.headers["allow"]) == (405, "method_not_allowed", "POST")


def test_an_https_site_with_an_open_cookie_is_reported_at_the_start(caplog):
    for frontend, secure, expected in (("https://x.test", False, 1), ("https://x.test", True, 0), ("http://x.test", False, 0)):
        caplog.clear()
        app = create_app(Settings(frontend_url=frontend, cookie_secure=secure), db=BrokenDb(RuntimeError()),
                         s3=type("S3", (), {"ensure_bucket": lambda self: None})(), tasks=object(), agent=object())
        with TestClient(app):
            pass
        caplog.set_level(logging.INFO)
        assert len([r for r in caplog.records if "AF_COOKIE_SECURE" in r.getMessage()]) == expected, frontend


def test_bad_logins_of_one_address_do_not_block_another():
    c = client(trusted_proxy="testclient")
    h = {"x-af-csrf": "1"}
    codes = [c.post("/v1/auth/login", json={"token": "bad"}, headers={**h, "x-forwarded-for": "198.51.100.1"}).status_code
             for _ in range(11)]
    assert codes[-1] == 429
    r = c.post("/v1/auth/login", json={"token": "bad"}, headers={**h, "x-forwarded-for": "198.51.100.2"})
    assert r.status_code == 401


def test_video_ranges_have_their_own_limit():
    c = client(rate_limit_ip_per_minute=2, rate_limit_media_per_minute=5)
    assert [c.get("/internal/media-auth").status_code for _ in range(6)] == [401] * 5 + [429]
    assert c.get("/v1/auth/me").status_code == 401  # the ordinary limit was not used up


# ------------------------------------------------------------------ contract
def test_the_documentation_of_the_api_can_be_switched_off():
    pages = ("/v1/docs", "/v1/openapi.json", "/redoc", "/docs", "/openapi.json")
    assert [client(api_docs=True).get(p).status_code for p in pages] == [200, 200, 404, 404, 404]
    assert [client(api_docs=False).get(p).status_code for p in pages] == [404] * 5


def test_every_operation_declares_its_response():
    spec = client().get("/v1/openapi.json").json()
    untyped = []
    for path, ops in spec["paths"].items():
        for method, op in ops.items():
            if not path.startswith("/v1") or path in ("/v1/shared/{token}", "/v1/runs/{run_id}/events"):
                continue  # a redirect and an event stream
            ok = next(v for k, v in op["responses"].items() if k.startswith("2"))
            schema = ok.get("content", {}).get("application/json", {}).get("schema") or {}
            if "$ref" not in schema:
                untyped.append(f"{method} {path}")
    assert untyped == []


def test_the_request_id_is_passed_on_to_the_agent(monkeypatch):
    seen = {}

    def post(url, **kw):
        seen.update(kw["headers"])
        return httpx.Response(202, json={"hypothesis_id": "h"}, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", post)
    with log_context(request_id="req-7"):
        assert HttpAgentClient(Settings()).ask(uuid.uuid4(), "q") == "h"
    assert seen["x-request-id"] == "req-7"


def test_a_busy_agent_is_told_apart_from_a_missing_one(monkeypatch):
    monkeypatch.setattr(httpx, "post", lambda url, **kw: httpx.Response(429, request=httpx.Request("POST", url)))
    with pytest.raises(AgentBusy):
        HttpAgentClient(Settings()).ask(uuid.uuid4(), "q")
    r = problem(ErrorCode.AGENT_BUSY, STATUS[ErrorCode.AGENT_BUSY])
    assert r.status_code == 503 and int(r.headers["retry-after"]) > 0


@pytest.mark.parametrize("raw,logged", [
    ("203.0.113.7", "203.0.113.0/24"),
    ("2001:db8:abcd:12:34::1", "2001:db8:abcd::/48"),
    ("::ffff:198.51.100.9", "198.51.100.0/24"),  # an IPv4 address written as IPv6
    ("testclient", "unknown"),  # not an address: nothing of it is logged
])
def test_the_access_log_keeps_the_network_of_a_visitor_and_not_the_address(raw, logged):
    from af_api.observe import mask_ip

    assert mask_ip(raw) == logged


def test_the_rate_limiter_forgets_idle_keys_and_keeps_recent_ones():
    from af_api.ratelimit import RateLimiter

    now = [0.0]
    limiter = RateLimiter(clock=lambda: now[0])
    assert limiter.check("idle", 1, 60) == 0
    now[0] = 99_000.0
    assert limiter.check("recent", 1, 60) == 0
    limiter.sweep()  # idle for more than a day: gone; hit a short while ago: kept
    assert "idle" not in limiter._hits and "recent" in limiter._hits
    assert limiter.check("recent", 1, 60) > 0  # the kept key still counts its hits

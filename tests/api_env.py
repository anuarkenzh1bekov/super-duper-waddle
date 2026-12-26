"""Shared environment of the API tests: real DB (api_rw role), S3 (moto) and the pipeline engine."""

import socket

import httpx
import pytest
from fastapi.testclient import TestClient

from af_api.app import create_app
from af_common.db import Database
from af_common.s3 import S3Client
from af_common.settings import Settings
from af_common.tokens import hash_token
from tests.helpers import drive, make_engine, new_run, seed_match

ADMIN = "admin-token-for-tests"
CSRF = {"x-af-csrf": "1"}


class Tasks:
    def __init__(self):
        self.validated, self.fail = [], False

    def validate_video(self, asset_id):
        if self.fail:
            raise RuntimeError("broker down")
        self.validated.append(asset_id)


@pytest.fixture(scope="module")
def s3_url():
    moto = pytest.importorskip("moto.server")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = moto.ThreadedMotoServer(ip_address="127.0.0.1", port=port, verbose=False)
    srv.start()
    yield f"http://127.0.0.1:{port}"
    srv.stop()


@pytest.fixture
def env(pg, s3_url, tmp_path):
    settings = Settings(database_url=pg("api_rw"), admin_token_hash=hash_token(ADMIN), cookie_secure=False,
                        s3_endpoint_url=s3_url, s3_access_key="test", s3_secret_key="testtest",
                        s3_bucket="af-test", frontend_url="http://front.test", max_upload_bytes=100_000)
    S3Client(settings).ensure_bucket()
    db = Database(settings.database_url, min_size=1, max_size=6)
    db.open()
    tasks = Tasks()
    app = create_app(settings, db=db, s3=S3Client(settings), tasks=tasks)
    eng = make_engine(pg, tmp_path)
    with TestClient(app, base_url="http://testserver") as client:
        client.headers.update(CSRF)
        r = client.post("/v1/auth/login", json={"token": ADMIN})
        assert r.status_code == 200 and "httponly" in r.headers["set-cookie"].lower()
        yield type("Env", (), {"client": client, "app": app, "tasks": tasks, "eng": eng, "pg": pg,
                               "settings": settings, "new_match_id": lambda self=None: str(seed_match(pg))})
    eng.close()
    db.close()


def anon(env) -> TestClient:
    c = TestClient(env.app, base_url="http://testserver")
    c.headers.update(CSRF)
    return c


def consent(scope=("filming", "processing")):
    return {"terms_version": "v1", "scope": list(scope), "accepted_by": "Coach", "guardian_consent": True}


def new_match(env, title="Final"):
    r = env.client.post("/v1/matches", json={"title": title, "sport": "football", "consent": consent(),
                        "teams": [{"side": "A", "name": "Home", "is_ours": True, "kit_color": "red"},
                                  {"side": "B", "name": "Away"}]})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def upload_video(env, mid, size=2000):
    c = env.client
    u = c.post(f"/v1/matches/{mid}/uploads", json={"filename": "m.mp4", "size_bytes": size}).json()
    urls = c.post(f"/v1/uploads/{u['upload_id']}/parts", json={"part_numbers": [1]}).json()["urls"]
    put = httpx.put(urls["1"], content=b"x" * size)
    assert put.status_code == 200, put.text
    r = c.post(f"/v1/uploads/{u['upload_id']}/complete",
               json={"parts": [{"part_number": 1, "etag": put.headers["etag"]}]})
    assert r.status_code == 200, r.text
    return u["upload_id"], r.json()["asset_id"]


def ready_match(env, **overrides):
    """A match with a finished, active run. Returns (match id, run id)."""
    mid = str(seed_match(env.pg))
    rid = str(new_run(env.eng, mid, **overrides))
    assert drive(env.eng, rid) == "succeeded"
    return mid, rid


def events_of(env, mid):
    r = env.client.get(f"/v1/matches/{mid}/events", params={"limit": 500})
    assert r.status_code == 200, r.text
    return r.json()["items"]


def add_correction(env, mid, **body):
    r = env.client.post(f"/v1/matches/{mid}/corrections", json=body)
    assert r.status_code == 201, r.text
    return r.json()["id"]

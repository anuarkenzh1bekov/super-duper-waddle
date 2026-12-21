"""API tests on a real DB (api_rw role) and S3 (moto): end-to-end flows, IDOR, share links, uploads."""

import socket

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient

from af_api.app import create_app
from af_common.db import Database
from af_common.s3 import S3Client
from af_common.settings import Settings
from af_common.tokens import hash_token
from af_pipeline.validate import MockProber, validate_asset
from tests.helpers import drive, make_engine, seed_match

pytestmark = pytest.mark.db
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
                               "settings": settings})
    eng.db.close()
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


def test_full_flow_upload_validate_process_report(env):
    c = env.client
    assert c.post("/v1/matches", json={"title": "x", "sport": "football",
                                       "consent": consent(("processing",))}).json()["code"] == "consent_required"
    mid = new_match(env)
    assert c.get(f"/v1/matches/{mid}").json()["status"] == "draft"
    upload_id, asset_id = upload_video(env, mid)
    assert env.tasks.validated == [asset_id]
    # a repeated complete call is idempotent
    assert c.post(f"/v1/uploads/{upload_id}/complete",
                  json={"parts": [{"part_number": 1, "etag": "x"}]}).json()["asset_id"] == asset_id
    assert c.get(f"/v1/matches/{mid}").json()["status"] == "validating"
    assert c.post(f"/v1/matches/{mid}/uploads", json={"filename": "b.mp4", "size_bytes": 10}).json()["code"] == "conflict"
    # the worker checks the file and starts the first run
    assert validate_asset(env.eng.db, env.eng.settings, MockProber(), asset_id) == "ready"
    m = c.get(f"/v1/matches/{mid}").json()
    assert m["status"] == "processing" and m["latest_run_id"]
    rid = m["latest_run_id"]
    assert drive(env.eng, rid) == "succeeded"
    m = c.get(f"/v1/matches/{mid}").json()
    assert m["status"] == "ready" and m["active_run_id"] == rid
    run = c.get(f"/v1/runs/{rid}").json()
    assert run["status"] == "succeeded" and [s["stage"] for s in run["stages"]][0] == "probe"

    s = c.get(f"/v1/matches/{mid}/summary").json()
    assert s["status"] == "ready" and s["confidence"] and s["match"]["teams"][0]["kit_color"] == "red"
    assert "title" not in s["match"]  # titles are not exposed through the read contract
    p1 = c.get(f"/v1/matches/{mid}/events", params={"limit": 5}).json()
    assert len(p1["items"]) == 5 and p1["next"]
    p2 = c.get(f"/v1/matches/{mid}/events", params={"limit": 5, **p1["next"]}).json()
    assert {e["event_ref"] for e in p1["items"]}.isdisjoint({e["event_ref"] for e in p2["items"]})
    assert c.get(f"/v1/matches/{mid}/metrics", params={"name": "pass_accuracy"}).json()["items"]
    assert c.get(f"/v1/matches/{mid}/clips").json()["items"]
    assert len(c.get(f"/v1/matches/{mid}/tracks").json()["items"]) == 23
    assert c.get(f"/v1/matches/{mid}/timeline").json()["periods"]
    media = c.get(f"/v1/matches/{mid}/media").json()
    assert media["video"].startswith(f"/media/runs/{rid}/proxy/") and media["video"].endswith("proxy.mp4")

    # edits: remove, restore, add
    ev = p1["items"][0]
    eid = int(ev["event_ref"].split(":")[1])
    cid = c.post(f"/v1/matches/{mid}/corrections", json={"action": "delete", "target_id": eid}).json()["id"]
    refs = {e["event_ref"] for e in c.get(f"/v1/matches/{mid}/events", params={"limit": 500}).json()["items"]}
    assert ev["event_ref"] not in refs
    assert c.delete(f"/v1/corrections/{cid}").status_code == 200
    assert c.delete(f"/v1/corrections/{cid}").status_code == 404
    refs = {e["event_ref"] for e in c.get(f"/v1/matches/{mid}/events", params={"limit": 500}).json()["items"]}
    assert ev["event_ref"] in refs
    assert c.post(f"/v1/matches/{mid}/corrections", json={"action": "add", "payload": {"type_code": "nope", "t_ms": 1}}
                  ).status_code == 422
    assert c.post(f"/v1/matches/{mid}/corrections", json={"action": "edit", "target_id": 10**9,
                  "payload": {"t_ms": 1}}).status_code == 404
    assert c.get(f"/v1/matches/{mid}/corrections").json()["items"]

    # SSE of a finished run: snapshot and end of stream
    with c.stream("GET", f"/v1/runs/{rid}/events") as r:
        text = "".join(r.iter_text())
    assert "event: run.snapshot" in text and '"status": "succeeded"' in text
    with c.stream("GET", f"/v1/runs/{rid}/events", headers={"last-event-id": "0"}) as r:
        text = "".join(r.iter_text())
    assert "event: run.created" in text and "event: run.finished" in text and "run.snapshot" not in text


def test_upload_limits_and_broker_outage(env):
    c = env.client
    mid = new_match(env)
    assert c.post(f"/v1/matches/{mid}/uploads", json={"filename": "a", "size_bytes": 10**9}).status_code == 413
    env.tasks.fail = True  # broker is down: upload is still accepted, file stays validating
    _, asset_id = upload_video(env, mid)
    assert c.get(f"/v1/matches/{mid}").json()["videos"][0]["status"] == "validating"
    assert asset_id


def test_abort_upload_then_new_upload_allowed(env):
    c = env.client
    mid = new_match(env)
    u = c.post(f"/v1/matches/{mid}/uploads", json={"filename": "m.mp4", "size_bytes": 1000}).json()
    assert c.post(f"/v1/uploads/{u['upload_id']}/abort").status_code == 200
    assert c.post(f"/v1/uploads/{u['upload_id']}/parts", json={"part_numbers": [1]}).json()["code"] == "upload_state_invalid"
    assert c.post(f"/v1/matches/{mid}/uploads", json={"filename": "m.mp4", "size_bytes": 1000}).status_code == 201


def test_idempotency_key(env):
    c = env.client
    body = {"title": "Idem", "sport": "volleyball", "consent": consent()}
    a = c.post("/v1/matches", json=body, headers={"idempotency-key": "k1"})
    b = c.post("/v1/matches", json=body, headers={"idempotency-key": "k1"})
    assert a.status_code == b.status_code == 201 and a.json() == b.json()
    other = c.post("/v1/matches", json={**body, "title": "Different"}, headers={"idempotency-key": "k1"})
    assert other.status_code == 422 and other.json()["code"] == "idempotency_key_reused"


def test_calibration_flow_through_api(env):
    c = env.client
    mid = str(seed_match(env.pg))
    assert c.post(f"/v1/matches/{mid}/calibration", json={"t_ms": 1, "points": [
        {"image": [0, 0], "pitch": [0, 0]}] * 4}).json()["code"] == "no_input_expected"
    assert c.post(f"/v1/matches/{mid}/runs", json={"overrides": {"bogus": 1}}).status_code == 422
    rid = c.post(f"/v1/matches/{mid}/runs", json={"overrides": {"mock": {"calibration": "needs_input"}}},
                 headers={"idempotency-key": "r1"}).json()["run_id"]
    assert c.post(f"/v1/matches/{mid}/runs", json={"overrides": {"mock": {"calibration": "needs_input"}}},
                  headers={"idempotency-key": "r1"}).json()["run_id"] == rid
    assert drive(env.eng, rid) == "waiting_for_input"
    run = c.get(f"/v1/runs/{rid}").json()
    assert run["status"] == "waiting_for_input"
    assert next(s for s in run["stages"] if s["stage"] == "calibrate")["needs_input"]["kind"] == "calibration"
    assert c.post(f"/v1/matches/{mid}/calibration", json={"t_ms": 1, "points": [
        {"image": [0, 0], "pitch": [0, 0]}] * 3}).status_code == 422  # fewer than 4 points
    pts = [{"image": [i, i], "pitch": [i * 100, i * 50]} for i in range(4)]
    assert c.post(f"/v1/matches/{mid}/calibration", json={"t_ms": 1000, "points": pts}).json()["resumed_runs"] == [rid]
    assert drive(env.eng, rid) == "succeeded"
    assert c.post(f"/v1/runs/{rid}/cancel").json()["code"] == "conflict"
    r2 = c.post(f"/v1/matches/{mid}/runs", json={}).json()["run_id"]
    assert c.post(f"/v1/runs/{r2}/activate").json()["code"] == "run_not_activatable"  # not finished yet
    assert c.post(f"/v1/runs/{r2}/cancel").status_code == 200
    drive(env.eng, rid)
    assert c.get(f"/v1/matches/{mid}").json()["active_run_id"] == rid


def test_share_link_lifecycle_and_idor_matrix(env):
    admin = env.client
    m1, m2 = str(seed_match(env.pg)), str(seed_match(env.pg))
    for m in (m1, m2):
        rid = admin.post(f"/v1/matches/{m}/runs", json={}).json()["run_id"]
        assert drive(env.eng, rid) == "succeeded"
    link = admin.post(f"/v1/matches/{m1}/share-links", json={"days": 7}).json()
    token = link["token"]
    assert hash_token(token) not in str(admin.get(f"/v1/matches/{m1}/share-links").json())
    assert "token" not in admin.get(f"/v1/matches/{m1}/share-links").json()["items"][0]

    guest = anon(env)
    assert guest.get(f"/v1/matches/{m1}").status_code == 401
    assert guest.get("/v1/shared/not-a-token", follow_redirects=False).json()["code"] == "share_link_invalid"
    r = guest.get(f"/v1/shared/{token}", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"http://front.test/matches/{m1}"
    assert token not in r.headers["location"] and "httponly" in r.headers["set-cookie"].lower()

    # own match is readable, someone else's looks the same as a missing one
    for path in ("", "/summary", "/events", "/metrics", "/clips", "/tracks", "/timeline", "/media"):
        assert guest.get(f"/v1/matches/{m1}{path}").status_code == 200, path
        assert guest.get(f"/v1/matches/{m2}{path}").status_code == 404, path
    other = guest.get(f"/v1/matches/{m2}").json()
    missing = guest.get("/v1/matches/00000000-0000-0000-0000-000000000000").json()
    assert other == missing
    assert [x["id"] for x in guest.get("/v1/matches").json()["items"]] == [m1]
    run1 = guest.get(f"/v1/matches/{m1}/runs").json()["items"][0]["id"]
    assert guest.get(f"/v1/runs/{run1}").status_code == 200
    run2 = admin.get(f"/v1/matches/{m2}/runs").json()["items"][0]["id"]
    assert guest.get(f"/v1/runs/{run2}").status_code == 404
    assert guest.get(f"/v1/runs/{run2}/events").status_code == 404

    # read only
    assert guest.post(f"/v1/matches/{m1}/runs", json={}).status_code == 403
    assert guest.post(f"/v1/matches/{m1}/corrections", json={"action": "delete", "target_id": 1}).status_code == 403
    assert guest.post(f"/v1/matches/{m1}/share-links", json={}).status_code == 403
    assert guest.get(f"/v1/matches/{m1}/share-links").status_code == 403
    assert guest.delete(f"/v1/matches/{m1}").status_code == 403
    assert guest.post(f"/v1/runs/{run1}/cancel").status_code == 403
    assert guest.post("/v1/matches", json={"title": "x", "sport": "football", "consent": consent()}).status_code == 403

    # media access check for Caddy
    fwd = lambda m: {"x-forwarded-uri": f"/media/matches/{m}/video/x.bin"}  # noqa: E731
    ok = guest.get("/internal/media-auth", headers=fwd(m1))
    assert ok.status_code == 200 and "X-Amz-Signature=" in ok.headers["x-af-signed-query"]
    enc = {"x-forwarded-uri": f"/media/matches/{m1}/%2e%2e/{m2}/x"}
    assert guest.get("/internal/media-auth", headers=enc).status_code == 403
    assert guest.get("/internal/media-auth", headers=fwd(m2)).status_code == 403
    assert guest.get("/internal/media-auth", headers={"x-forwarded-uri": f"/media/runs/{run2}/proxy/a/proxy.mp4"}).status_code == 403
    assert guest.get("/internal/media-auth", headers={"x-forwarded-uri": f"/media/runs/{run1}/proxy/a/proxy.mp4"}).status_code == 200
    assert guest.get("/internal/media-auth", headers={"x-forwarded-uri": f"/media/matches/{m1}/../{m2}/x"}).status_code == 403
    assert anon(env).get("/internal/media-auth", headers=fwd(m1)).status_code == 401
    assert admin.get("/internal/media-auth", headers=fwd(m2)).status_code == 200

    # revoking a link closes access immediately and deletes sessions
    assert admin.delete(f"/v1/share-links/{link['id']}").status_code == 200
    assert guest.get(f"/v1/matches/{m1}").status_code == 401
    assert anon(env).get(f"/v1/shared/{token}", follow_redirects=False).json()["code"] == "share_link_invalid"


def test_expired_link_and_logout(env, pg):
    admin = env.client
    m = str(seed_match(pg))
    link = admin.post(f"/v1/matches/{m}/share-links", json={}).json()
    guest = anon(env)
    assert guest.get(f"/v1/shared/{link['token']}", follow_redirects=False).status_code == 303
    with psycopg.connect(pg("api_rw"), autocommit=True) as c:
        c.execute("update core.share_link set expires_at = now() - interval '1 day' where id=%s", [link["id"]])
    assert guest.get(f"/v1/matches/{m}").status_code == 401  # an existing session is closed too
    assert anon(env).get(f"/v1/shared/{link['token']}", follow_redirects=False).status_code == 404
    assert admin.post("/v1/auth/logout").status_code == 200
    assert admin.get("/v1/auth/me").status_code == 401


def test_delete_match_via_api_queues_file_cleanup(env, pg):
    admin = env.client
    m = str(seed_match(pg))
    rid = admin.post(f"/v1/matches/{m}/runs", json={}).json()["run_id"]
    drive(env.eng, rid)
    assert admin.delete(f"/v1/matches/{m}").status_code == 202
    assert admin.get(f"/v1/matches/{m}").status_code == 404
    assert admin.delete(f"/v1/matches/{m}").status_code == 404
    with psycopg.connect(pg(None), autocommit=True) as c:
        prefixes = c.execute("select s3_prefixes from core.deletion_outbox where match_id=%s", [m]).fetchone()[0]
    assert f"matches/{m}/" in prefixes and f"runs/{rid}/" in prefixes
    with psycopg.connect(pg(None), autocommit=True) as c:
        assert c.execute("select count(*) from core.audit_log where match_id=%s and action='match.delete'",
                         [m]).fetchone()[0] == 1


class FakeAgent:
    def __init__(self):
        self.asked, self.down = [], False

    def ask(self, match_id, question):
        from af_api.agent_client import AgentUnavailable
        if self.down:
            raise AgentUnavailable("down")
        self.asked.append((str(match_id), question))
        return "00000000-0000-0000-0000-0000000000aa"


def test_questions_flow_and_access_rules(env, pg):
    c = env.client
    agent = FakeAgent()
    env.app.state.agent = agent
    ready = str(seed_match(pg))
    not_ready = str(seed_match(pg))
    rid = c.post(f"/v1/matches/{ready}/runs", json={}).json()["run_id"]
    drive(env.eng, rid)
    assert c.post(f"/v1/matches/{not_ready}/questions", json={"text": "hi"}).json()["code"] == "match_not_ready"
    r = c.post(f"/v1/matches/{ready}/questions", json={"text": "Do we concede shots?"})
    assert r.status_code == 202 and agent.asked == [(ready, "Do we concede shots?")]
    agent.down = True
    assert c.post(f"/v1/matches/{ready}/questions", json={"text": "again"}).status_code == 503
    # the agent service writes the row; the api only reads it
    hid = "00000000-0000-0000-0000-0000000000aa"
    with psycopg.connect(pg("agent_ro"), autocommit=True) as a:
        a.execute("insert into agent.hypothesis (id, match_id, question, status, verdict) values (%s,%s,'q','done','confirmed')",
                  [hid, ready])
    got = c.get(f"/v1/hypotheses/{hid}").json()
    assert got["verdict"] == "confirmed" and got["match_id"] == ready
    assert [x["id"] for x in c.get(f"/v1/matches/{ready}/hypotheses").json()["items"]] == [hid]
    assert c.get("/v1/hypotheses/00000000-0000-0000-0000-0000000000bb").status_code == 404
    # share-link viewers can neither ask nor read answers
    token = c.post(f"/v1/matches/{ready}/share-links", json={}).json()["token"]
    guest = anon(env)
    guest.get(f"/v1/shared/{token}", follow_redirects=False)
    assert guest.post(f"/v1/matches/{ready}/questions", json={"text": "hi"}).status_code == 403
    assert guest.get(f"/v1/hypotheses/{hid}").status_code == 403
    assert guest.get(f"/v1/matches/{ready}/hypotheses").status_code == 403
    # deleting the match removes its answers
    assert c.delete(f"/v1/matches/{ready}").status_code == 202
    with psycopg.connect(pg(None), autocommit=True) as a:
        assert a.execute("select count(*) from agent.hypothesis where match_id=%s", [ready]).fetchone()[0] == 0

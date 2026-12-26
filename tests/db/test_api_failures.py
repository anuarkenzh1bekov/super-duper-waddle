"""API on a real database and S3: races, broken uploads, reconnects, revoked access, consent."""

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import psycopg
import pytest

from af_api.routes import runs as runs_module
from tests.api_env import anon, consent, new_match, ready_match
from tests.helpers import drive, new_run, seed_match

pytestmark = pytest.mark.db
CORNERS = [{"image": [100, 100], "pitch": [0, 0]}, {"image": [1800, 120], "pitch": [10500, 0]},
           {"image": [1850, 1000], "pitch": [10500, 6800]}, {"image": [60, 980], "pitch": [0, 6800]}]


def open_upload(env, mid, size=1000):
    r = env.client.post(f"/v1/matches/{mid}/uploads", json={"filename": "m.mp4", "size_bytes": size})
    assert r.status_code == 201, r.text
    return r.json()["upload_id"]


def put_part(env, uid, data, n=1):
    url = env.client.post(f"/v1/uploads/{uid}/parts", json={"part_numbers": [n]}).json()["urls"][str(n)]
    return {"part_number": n, "etag": httpx.put(url, content=data).headers["etag"]}


def session_row(pg, uid):
    with psycopg.connect(pg(None)) as c:
        return c.execute("select status, s3_key from core.upload_session where id=%s", [uid]).fetchone()


# ------------------------------------------------------------------ uploads
def test_interrupted_upload_can_be_resumed(env):
    uid = open_upload(env, new_match(env))
    part = put_part(env, uid, b"x" * 1000)
    st = env.client.get(f"/v1/uploads/{uid}")
    assert st.status_code == 200, st.text
    assert st.json()["parts"] == [{"part_number": 1, "etag": part["etag"], "size": 1000}]
    assert env.client.post(f"/v1/uploads/{uid}/complete", json={"parts": [part]}).status_code == 200


def test_only_one_of_two_parallel_uploads_is_accepted(env):
    mid = new_match(env)
    with ThreadPoolExecutor(4) as ex:
        codes = list(ex.map(lambda _: env.client.post(f"/v1/matches/{mid}/uploads", json={
            "filename": "m.mp4", "size_bytes": 1000}).status_code, range(4)))
    assert sorted(codes) == [201, 409, 409, 409]


def test_file_of_a_wrong_size_is_removed_and_the_upload_can_start_again(env, pg):
    mid = new_match(env)
    uid = open_upload(env, mid, size=1000)
    part = put_part(env, uid, b"x" * 400)
    r = env.client.post(f"/v1/uploads/{uid}/complete", json={"parts": [part]})
    assert r.status_code == 409 and r.json()["params"]["reason"] == "size_mismatch"
    status, key = session_row(pg, uid)
    assert status == "aborted" and env.app.state.s3.head(key) is None
    open_upload(env, mid)


def test_wrong_parts_leave_the_upload_open(env, pg):
    uid = open_upload(env, new_match(env))
    part = put_part(env, uid, b"x" * 1000)
    r = env.client.post(f"/v1/uploads/{uid}/complete", json={"parts": [{"part_number": 2, "etag": "bad"}]})
    assert r.status_code == 409 and session_row(pg, uid)[0] == "open"
    assert env.client.post(f"/v1/uploads/{uid}/complete", json={"parts": [part]}).status_code == 200


def test_expired_upload_cannot_be_completed(env, pg):
    uid = open_upload(env, new_match(env))
    part = put_part(env, uid, b"x" * 1000)
    with psycopg.connect(pg(None), autocommit=True) as c:
        c.execute("update core.upload_session set expires_at=now()-interval '1 minute' where id=%s", [uid])
    r = env.client.post(f"/v1/uploads/{uid}/complete", json={"parts": [part]})
    assert r.status_code == 409 and r.json()["code"] == "upload_state_invalid"


def test_database_is_not_locked_while_the_storage_joins_the_parts(env, pg, monkeypatch):
    uid = open_upload(env, new_match(env))
    part = put_part(env, uid, b"x" * 1000)
    s3, seen = env.app.state.s3, []
    original = s3.complete_multipart

    def slow(*a):
        with psycopg.connect(pg(None)) as c:
            seen.append(c.execute("select 1 from core.upload_session where id=%s for update skip locked", [uid]).fetchone())
        # the same button pressed twice
        seen.append(env.client.post(f"/v1/uploads/{uid}/complete", json={"parts": [part]}).json()["params"])
        return original(*a)

    monkeypatch.setattr(s3, "complete_multipart", slow)
    assert env.client.post(f"/v1/uploads/{uid}/complete", json={"parts": [part]}).status_code == 200
    assert seen == [(1,), {"reason": "completing"}]


def test_match_deleted_during_the_upload_leaves_no_file(env, pg, monkeypatch):
    mid = new_match(env)
    uid = open_upload(env, mid)
    part = put_part(env, uid, b"x" * 1000)
    key = session_row(pg, uid)[1]
    s3 = env.app.state.s3
    original = s3.complete_multipart

    def then_deleted(*a):
        original(*a)
        assert env.client.delete(f"/v1/matches/{mid}").status_code == 202

    monkeypatch.setattr(s3, "complete_multipart", then_deleted)
    assert env.client.post(f"/v1/uploads/{uid}/complete", json={"parts": [part]}).status_code == 404
    assert s3.head(key) is None


# ------------------------------------------------------------------ input
@pytest.mark.parametrize("overrides", [{"mock": 1}, {"chunk_ms": 0}, {"mock": {"fail": {"stage": "probe"}}}])
def test_bad_or_forbidden_overrides_are_refused(env, overrides):
    mid = str(seed_match(env.pg))
    r = env.client.post(f"/v1/matches/{mid}/runs", json={"overrides": overrides})
    assert r.status_code == 422 and env.client.get(f"/v1/matches/{mid}/runs").json()["items"] == []


@pytest.mark.parametrize("points", [
    [CORNERS[0]] * 4,
    [{"image": [i * 10, i * 10], "pitch": [i * 100, i * 50]} for i in range(4)],
    [*CORNERS[:3], {"image": [60, 980], "pitch": [0, 10**7]}],
])
def test_calibration_points_must_define_the_field(env, points):
    r = env.client.post(f"/v1/matches/{seed_match(env.pg)}/calibration", json={"t_ms": 1, "points": points})
    assert r.status_code == 422, r.text


def test_text_with_a_zero_byte_is_a_bad_request(env):
    r = env.client.post("/v1/matches", json={"title": "a\u0000b", "sport": "football", "consent": consent()})
    assert r.status_code == 422 and r.json()["code"] == "validation_error"


# ------------------------------------------------------------------ consent
def test_minors_need_the_consent_of_a_guardian(env):
    c = {**consent(), "has_minors": True, "guardian_consent": False}
    r = env.client.post("/v1/matches", json={"title": "U12", "sport": "football", "consent": c})
    assert r.json()["code"] == "consent_required" and r.json()["params"] == {"scope": "guardian"}
    c["guardian_consent"] = True
    assert env.client.post("/v1/matches", json={"title": "U12", "sport": "football", "consent": c}).status_code == 201


def test_processing_starts_only_after_its_consent(env, pg):
    mid = str(seed_match(pg, consent=False))
    assert env.client.post(f"/v1/matches/{mid}/runs", json={}).json()["code"] == "consent_required"
    assert env.client.post(f"/v1/matches/{mid}/consent", json=consent(("processing",))).status_code == 201
    assert env.client.post(f"/v1/matches/{mid}/runs", json={}).status_code == 202


# ------------------------------------------------------------------ event stream
def stream(client, rid, last=None):
    with client.stream("GET", f"/v1/runs/{rid}/events", headers={"last-event-id": str(last)} if last is not None else {}) as r:
        return r.status_code, "".join(r.iter_text())


def test_reconnect_after_the_end_closes_the_stream(env):
    _, rid = ready_match(env)
    with env.eng.db.tx() as conn:
        last = conn.execute("select max(id) m from perception.run_event where run_id=%s", [rid]).fetchone()["m"]
    t = time.monotonic()
    assert stream(env.client, rid, last)[0] == 200
    assert time.monotonic() - t < 3
    assert stream(env.client, rid, "9" * 40)[0] == 200


def test_revoked_link_and_deleted_match_end_the_stream(env, monkeypatch):
    monkeypatch.setattr(runs_module, "SSE_WAIT_S", 0.1)
    monkeypatch.setattr(runs_module, "SSE_RECHECK_S", 0.1)
    mid = str(seed_match(env.pg))
    rid = str(new_run(env.eng, mid))
    link = env.client.post(f"/v1/matches/{mid}/share-links", json={}).json()
    guest = anon(env)
    guest.get(f"/v1/shared/{link['token']}", follow_redirects=False)
    for stop, who in ((lambda: env.client.delete(f"/v1/share-links/{link['id']}"), guest),
                      (lambda: env.client.delete(f"/v1/matches/{mid}"), env.client)):
        timer = threading.Timer(0.4, stop)
        timer.start()
        t = time.monotonic()
        code, text = stream(who, rid)
        assert code == 200 and "run.snapshot" in text and time.monotonic() - t < 4
        timer.join()


# ------------------------------------------------------------------ media and links
def test_media_is_signed_with_headers_for_the_proxy(env):
    mid, rid = ready_match(env)
    path = env.client.get(f"/v1/matches/{mid}/media").json()["video"]
    r = env.client.get("/internal/media-auth", headers={"x-forwarded-uri": path, "x-forwarded-method": "GET"})
    assert r.status_code == 200 and r.headers["x-af-authorization"].startswith("AWS4-HMAC-SHA256 ")
    assert r.headers["x-af-date"] and r.headers["x-af-content-sha256"]
    for method in ("POST", "DELETE", "PUT"):
        h = {"x-forwarded-uri": path, "x-forwarded-method": method}
        assert env.client.get("/internal/media-auth", headers=h).status_code == 403


def test_opening_a_link_again_reuses_the_session(env, pg):
    mid = str(seed_match(pg))
    link = env.client.post(f"/v1/matches/{mid}/share-links", json={}).json()
    guest = anon(env)
    for _ in range(3):
        assert guest.get(f"/v1/shared/{link['token']}", follow_redirects=False).status_code == 303
    with psycopg.connect(pg(None)) as c:
        assert c.execute("select count(*) from core.session where share_link_id=%s", [link["id"]]).fetchone()[0] == 1


def test_processing_stage_errors_show_a_reason(env):
    mid = str(seed_match(env.pg))
    rid = str(new_run(env.eng, mid, mock={"fail": {"stage": "proxy", "times": 99}}))
    assert drive(env.eng, rid) == "failed"
    st = next(s for s in env.client.get(f"/v1/runs/{rid}").json()["stages"] if s["stage"] == "proxy")
    assert st["error_code"] == "RuntimeError" and st["failures"] == 3

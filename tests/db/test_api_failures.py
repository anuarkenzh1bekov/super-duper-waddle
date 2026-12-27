"""API on a real database and S3: races, broken uploads, reconnects, revoked access, consent."""

import json
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient

from af_api.repo import consent as consent_repo
from af_api.routes import runs as runs_module
from af_api.routes import uploads as uploads_module
from af_common.runs import create_run
from af_sports import plugin_version
from tests.api_env import ADMIN, anon, consent, new_match, ready_match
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
    r = env.client.post(f"/v1/matches/{mid}/consent", json=consent(("processing",)))  # a video nobody may film
    assert r.status_code == 422 and r.json()["params"] == {"scope": "filming"}
    assert env.client.post(f"/v1/matches/{mid}/consent", json=consent()).json() == {"scope": ["filming", "processing"]}
    assert env.client.post(f"/v1/matches/{mid}/runs", json={}).status_code == 202


def test_processing_does_not_come_back_without_filming(env):
    mid = env.new_match_id()
    url = f"/v1/matches/{mid}/consent"
    withdrawn = env.client.post(f"{url}/withdraw", json={"scope": ["filming"], "requested_by": "Parent"})
    assert withdrawn.status_code == 200 and withdrawn.json()["scope"] == []
    r = env.client.post(url, json=consent(("processing",)))
    assert r.json()["code"] == "consent_required" and r.json()["params"] == {"scope": "filming"}
    with psycopg.connect(env.pg("api_rw"), autocommit=True) as c:  # even if such a record gets into the database
        c.execute("insert into core.consent_record (match_id, terms_version, scope, accepted_by) values (%s,'v1','{processing}','x')", [mid])
        assert c.execute("select core.consent_scope(%s)", [mid]).fetchone()[0] == []
    assert env.client.post(f"/v1/matches/{mid}/runs", json={}).json()["code"] == "consent_required"


def test_what_was_said_about_minors_is_not_forgotten_by_a_later_consent(env):
    mid = env.client.post("/v1/matches", json={"title": "U12", "sport": "football", "consent": {
        **consent(("filming",)), "has_minors": True}}).json()["id"]
    later = {**consent(("processing",)), "guardian_consent": False}  # says nothing about minors
    r = env.client.post(f"/v1/matches/{mid}/consent", json=later)
    assert r.json()["code"] == "consent_required" and r.json()["params"] == {"scope": "guardian"}
    assert env.client.post(f"/v1/matches/{mid}/consent", json={**later, "guardian_consent": True}).status_code == 201


def test_a_repeated_consent_is_recorded_once(env):
    mid = env.new_match_id()
    first, second = (env.client.post(f"/v1/matches/{mid}/consent", json=consent(("training",)), headers={"idempotency-key": "c-1"})
                     for _ in range(2))
    assert (first.status_code, first.json()) == (second.status_code, second.json()) == (201, {"scope": ["filming", "processing", "training"]})
    with psycopg.connect(env.pg(), autocommit=True) as c:
        assert c.execute("select count(*) from core.consent_record where match_id=%s", [mid]).fetchone()[0] == 2  # one of the seed


# ------------------------------------------------------------------ event stream
def stream(client, rid, last=None):
    with client.stream("GET", f"/v1/runs/{rid}/events", headers={"last-event-id": str(last)} if last is not None else {}) as r:
        return r.status_code, "".join(r.iter_text())


def test_a_guest_sees_that_a_stage_failed_but_not_the_text_of_the_error(env):
    mid = str(seed_match(env.pg))
    rid = str(new_run(env.eng, mid, mock={"fail": {"stage": "teams", "times": 100}}))
    assert drive(env.eng, rid) == "failed"
    guest = anon(env)
    guest.get(env.client.post(f"/v1/matches/{mid}/share-links", json={}).json()["path"], follow_redirects=False)
    for client in (guest, env.client):
        code, text = stream(client, rid, 0)
        assert code == 200 and "event: run.failed" in text
        assert "injected" not in text and "injected" not in client.get(f"/v1/runs/{rid}").text
        assert "injected" not in stream(client, rid)[1]  # the snapshot
    # the admin gets the type of the error; a guest gets neither the type nor the text (only status and progress)
    assert '"error": {"type": "RuntimeError"}' in stream(env.client, rid, 0)[1]
    # a guest does not see how often a stage was tried
    assert "event: stage.retry" in stream(env.client, rid, 0)[1]
    assert "event: stage.retry" not in stream(guest, rid, 0)[1] and "event: stage.started" in stream(guest, rid, 0)[1]
    guest_events = [json.loads(line[5:]) for line in stream(guest, rid, 0)[1].splitlines() if line.startswith("data:")]
    assert guest_events and all("error" not in e["payload"] for e in guest_events)
    assert "RuntimeError" not in stream(guest, rid, 0)[1]
    with env.eng.db.tx() as conn:  # the operator still finds the reason
        kept = conn.execute("select payload from perception.run_event where run_id=%s and kind='run.failed'", [rid]).fetchone()
    assert "injected failure" in kept["payload"]["error"]["message"]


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


def media_auth(client, key):
    return client.get("/internal/media-auth", headers={"x-forwarded-uri": f"/media/{key}"}).status_code


def test_a_guest_gets_the_files_of_the_report_and_no_others(env):
    mid, first = ready_match(env)
    # the second run takes everything from the cache, so its files lie under the first one
    second = str(new_run(env.eng, mid))
    assert drive(env.eng, second) == "succeeded"
    assert env.client.post(f"/v1/runs/{second}/activate").status_code == 200
    guest = anon(env)
    guest.get(env.client.post(f"/v1/matches/{mid}/share-links", json={}).json()["path"], follow_redirects=False)
    media = guest.get(f"/v1/matches/{mid}/media").json()
    assert media["run_id"] == second and f"/runs/{first}/" in media["video"]
    for path in (media["video"], media["viewer_index"], media["viewer_chunk_template"].replace("{n:04d}", "0003")):
        assert media_auth(guest, path.removeprefix("/media/")) == 200, path
    for key in (f"runs/{first}/events/a1/events.json", f"runs/{first}/detect/a1/chunk_0000.parquet",
                f"runs/{first}/proxy/a1/manifest.json", f"runs/{first}/proxy/work/abc/proxy.mp4",
                f"runs/{first}/proxy/a1/../../events/a1/events.json", f"runs/{first}/proxy/a1/%2e%2e/proxy.mp4",
                f"runs/{first}/viewer_chunks/a1/viewer/x.json%0a", f"matches/{mid}/video/x.bin"):
        assert media_auth(guest, key) == 403, key
    assert media_auth(env.client, f"runs/{first}/events/a1/events.json") == 200  # the admin may look at everything
    for key in (f"matches/{mid}/%2e%2e/{uuid.uuid4()}/x", f"runs/{first}/%2e%2e/%2e%2e/backups/x", f"runs/{first}/proxy%2f..%2fx"):
        assert media_auth(env.client, key) == 403, key  # nor does an encoded path lead the admin out of the folder it names


def test_the_admin_stays_the_admin_after_opening_a_share_link(env, pg):
    mid, other = str(seed_match(pg)), str(seed_match(pg))
    link = env.client.post(f"/v1/matches/{mid}/share-links", json={}).json()
    for _ in range(2):
        assert env.client.get(link["path"], follow_redirects=False).status_code == 303
    assert env.client.get("/v1/auth/me").json()["kind"] == "admin"
    assert env.client.get(f"/v1/matches/{other}").status_code == 200
    with psycopg.connect(pg(), autocommit=True) as c:
        assert c.execute("select count(*) from core.session where share_link_id=%s", [link["id"]]).fetchone()[0] == 1
        c.execute("update core.session set expires_at = now() - interval '1 second' where kind='admin'")
    # the session of the admin is over, the one of the link is not
    assert env.client.get("/v1/auth/me").json() == {"kind": "share", "match_id": mid}
    assert env.client.get(f"/v1/matches/{other}").status_code == 404
    assert env.client.post("/v1/auth/logout").status_code == 200
    assert env.client.get("/v1/auth/me").status_code == 401
    with psycopg.connect(pg(), autocommit=True) as c:
        assert c.execute("select count(*) from core.session where share_link_id=%s", [link["id"]]).fetchone()[0] == 0


def test_a_client_cannot_choose_any_type_for_its_file(env, pg):
    for asked, stored in (("video/quicktime", "video/quicktime"), ("application/x-mpegurl", "application/octet-stream"),
                          ("text/html", "application/octet-stream")):
        mid = new_match(env)
        r = env.client.post(f"/v1/matches/{mid}/uploads", json={"filename": "a", "size_bytes": 10, "content_type": asked})
        assert r.status_code == 201
        with psycopg.connect(pg(), autocommit=True) as c:
            assert c.execute("select content_type from core.upload_session where match_id=%s", [mid]).fetchone()[0] == stored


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


# ------------------------------------------------------------------ consent and uploads (items 1 and 5)
def test_starting_an_upload_needs_the_consent_for_filming(env, pg):
    mid = str(seed_match(pg))
    with psycopg.connect(pg(), autocommit=True) as c:  # processing only, no filming
        c.execute("update core.consent_record set scope='{processing}' where match_id=%s", [mid])
        c.execute("update core.video_asset set status='rejected' where match_id=%s", [mid])
    calls = []
    s3 = env.app.state.s3
    real = s3.create_multipart
    s3.create_multipart = lambda *a, **k: calls.append(a) or real(*a, **k)
    r = env.client.post(f"/v1/matches/{mid}/uploads", json={"filename": "m.mp4", "size_bytes": 10})
    assert r.status_code == 422 and r.json()["params"] == {"scope": "filming"}
    assert calls == []  # refused before any storage call


def test_completing_after_a_withdrawal_aborts_the_upload_and_leaves_no_video(env, monkeypatch):
    mid = str(new_match(env))
    uid = open_upload(env, mid)
    part = put_part(env, uid, b"x" * 1000)
    joined = []
    monkeypatch.setattr(uploads_module, "_join_parts", lambda *a: joined.append(a))  # no join may start
    assert env.client.post(f"/v1/matches/{mid}/consent/withdraw",
                           json={"scope": ["filming"], "requested_by": "Parent"}).status_code == 200
    r = env.client.post(f"/v1/uploads/{uid}/complete", json={"parts": [part]})
    assert r.status_code == 422 and r.json()["params"] == {"scope": "filming"}
    assert env.client.get(f"/v1/uploads/{uid}").json()["status"] == "aborted"
    assert joined == []
    assert env.client.get(f"/v1/matches/{mid}").json()["videos"] == []


def test_a_withdrawal_while_the_parts_are_joined_leaves_no_video_and_no_file(env, pg, monkeypatch):
    """Consent is checked again under the lock before the video is registered: the joined file is removed."""
    mid = str(new_match(env))
    uid = open_upload(env, mid)
    part = put_part(env, uid, b"y" * 1000)
    with env.app.state.db.tx() as conn:
        key = conn.execute("select s3_key from core.upload_session where id=%s", [uid]).fetchone()["s3_key"]
    real_join = uploads_module._join_parts

    def join_then_withdraw(s3, u, body):
        real_join(s3, u, body)  # the file is joined ...
        with env.app.state.db.tx() as conn:  # ... and meanwhile the coach takes the consent back
            consent_repo.withdraw(conn, mid, scope=["filming"], requested_by="Parent", note=None, actor="admin")

    monkeypatch.setattr(uploads_module, "_join_parts", join_then_withdraw)
    r = env.client.post(f"/v1/uploads/{uid}/complete", json={"parts": [part]})
    assert r.status_code == 422 and r.json()["params"] == {"scope": "filming"}
    assert env.app.state.s3.head(key) is None
    assert env.client.get(f"/v1/matches/{mid}").json()["videos"] == []


def test_a_repeated_upload_key_gets_the_first_answer_and_no_second_multipart(env):
    mid = str(new_match(env))
    s3 = env.app.state.s3
    created, aborted = [], []
    real_create, real_abort = s3.create_multipart, s3.abort_multipart
    s3.create_multipart = lambda *a, **k: created.append(a) or real_create(*a, **k)
    s3.abort_multipart = lambda *a, **k: aborted.append(a) or real_abort(*a, **k)
    body = {"filename": "m.mp4", "size_bytes": 1000}
    first = env.client.post(f"/v1/matches/{mid}/uploads", json=body, headers={"idempotency-key": "up-1"})
    again = env.client.post(f"/v1/matches/{mid}/uploads", json=body, headers={"idempotency-key": "up-1"})
    assert first.status_code == again.status_code == 201 and first.json() == again.json()
    assert len(created) == 1 and aborted == []


def test_a_repeated_key_gets_the_first_answer_also_when_the_first_request_ends_during_the_checks(env, monkeypatch):
    """The first request commits its upload while the repeated one is between two of its statements."""
    mid = new_match(env)
    body, key = {"filename": "m.mp4", "size_bytes": 1000}, {"Idempotency-Key": "same-key-1"}
    real, first = uploads_module.uploads.match_has_video, []

    def has_video(conn, match_id):
        if not first:
            first.append(None)
            first[0] = env.client.post(f"/v1/matches/{mid}/uploads", json=body, headers=key)
        return real(conn, match_id)  # sees the video of the first request

    monkeypatch.setattr(uploads_module.uploads, "match_has_video", has_video)
    again = env.client.post(f"/v1/matches/{mid}/uploads", json=body, headers=key)
    assert first[0].status_code == again.status_code == 201, again.text
    assert first[0].json() == again.json()


def test_a_withdrawal_during_the_storage_call_starts_no_upload(env, pg, monkeypatch):
    mid = new_match(env)
    s3 = env.app.state.s3
    create, abort, aborted = s3.create_multipart, s3.abort_multipart, []

    def withdraw_first(key, content_type):
        r = env.client.post(f"/v1/matches/{mid}/consent/withdraw", json={"scope": ["filming"], "requested_by": "Coach"})
        assert r.status_code == 200, r.text
        return create(key, content_type)

    monkeypatch.setattr(s3, "create_multipart", withdraw_first)
    monkeypatch.setattr(s3, "abort_multipart", lambda *a: (aborted.append(a), abort(*a)))
    r = env.client.post(f"/v1/matches/{mid}/uploads", json={"filename": "m.mp4", "size_bytes": 1000})
    assert r.status_code == 422 and r.json()["code"] == "consent_required"
    with psycopg.connect(pg(None)) as c:
        assert c.execute("select count(*) from core.upload_session where match_id=%s", [mid]).fetchone() == (0,)
    assert len(aborted) == 1


def test_parallel_uploads_with_one_key_keep_one_multipart(env, monkeypatch):
    """Both requests store nothing yet when they start their storage calls; the one that loses the lock aborts its own."""
    mid = str(new_match(env))
    s3 = env.app.state.s3
    barrier = threading.Barrier(2, timeout=10)
    created, aborted = [], []
    real_create, real_abort = s3.create_multipart, s3.abort_multipart

    def create(*a, **k):
        created.append(a)
        barrier.wait()  # both requests have passed the first check before either one writes
        return real_create(*a, **k)

    s3.create_multipart = create
    s3.abort_multipart = lambda key, uid: aborted.append(uid) or real_abort(key, uid)
    body = {"filename": "m.mp4", "size_bytes": 1000}
    headers = {"idempotency-key": "race-1", "authorization": f"Bearer {ADMIN}"}
    with ThreadPoolExecutor(2) as ex:
        futures = [ex.submit(lambda: anon(env).post(f"/v1/matches/{mid}/uploads", json=body, headers=headers))
                   for _ in range(2)]
        answers = [f.result() for f in futures]
    assert [a.status_code for a in answers] == [201, 201]
    assert answers[0].json() == answers[1].json()
    assert len(created) == 2 and len(aborted) == 1
    assert aborted[0] != answers[0].json()["upload_id"]  # the loser aborted its own multipart, not the winner's
    with env.app.state.db.tx() as conn:
        assert conn.execute("select count(*) as n from core.upload_session where match_id=%s", [mid]).fetchone()["n"] == 1


def test_questions_need_the_consent_for_processing(env, pg):
    mid = str(seed_match(pg))
    with psycopg.connect(pg(), autocommit=True) as c:
        c.execute("update core.consent_record set scope='{filming}' where match_id=%s", [mid])
    r = env.client.post(f"/v1/matches/{mid}/questions", json={"text": "how many passes?"})
    assert r.status_code == 422 and r.json()["params"] == {"scope": "processing"}


def test_the_consent_of_a_match_is_for_the_admin_and_lists_the_withdrawals(env):
    mid = str(new_match(env))
    assert env.client.post(f"/v1/matches/{mid}/consent/withdraw",
                           json={"scope": ["training"], "requested_by": "Parent"}).status_code == 200
    body = env.client.get(f"/v1/matches/{mid}/consent").json()
    assert set(body["scope"]) == {"filming", "processing"}
    assert len(body["records"]) == 1 and body["records"][0]["accepted_by"] == "Coach"
    assert body["withdrawals"][0]["scope"] == ["training"] and body["withdrawals"][0]["requested_by"] == "Parent"
    admin_link = env.client.post(f"/v1/matches/{mid}/share-links", json={}).json()
    guest = anon(env)
    guest.get(admin_link["path"], follow_redirects=False)
    assert guest.get(f"/v1/matches/{mid}/consent").status_code == 403


def test_a_repeated_withdrawal_with_a_key_is_recorded_once(env):
    mid = str(new_match(env))
    headers = {"idempotency-key": "w-1"}
    body = {"scope": ["training"], "requested_by": "Parent"}
    first = env.client.post(f"/v1/matches/{mid}/consent/withdraw", json=body, headers=headers)
    again = env.client.post(f"/v1/matches/{mid}/consent/withdraw", json=body, headers=headers)
    assert first.status_code == again.status_code == 200 and first.json() == again.json()
    assert len(env.client.get(f"/v1/matches/{mid}/consent").json()["withdrawals"]) == 1


def test_the_cleanup_releases_a_claim_as_late_as_the_upload_waits(env):
    """Both use 15 minutes: a claim is released by the cleanup exactly when the api stops waiting for it."""
    from af_api.routes.uploads import COMPLETING
    from af_common.s3 import JOIN_SECONDS

    with env.app.state.db.tx() as conn:
        body = conn.execute("select prosrc from pg_proc where proname = 'cleanup_expired'").fetchone()["prosrc"]
    assert "interval '15 minutes'" in body
    assert COMPLETING == timedelta(minutes=15) and COMPLETING > timedelta(seconds=JOIN_SECONDS)


# ------------------------------------------------------------------ time limits and guests (items 6, 8)
def test_a_lock_or_statement_timeout_answers_503_with_retry_after(env, pg):
    """Behind a held lock an upload waits for the match lock: the lock timeout (or the statement timeout) ends the wait
    with 503, not 500. The storage call made before the wait is aborted."""
    mid = str(new_match(env))
    from af_api.app import create_app
    from af_common.db import Database

    for kw in ({"lock_timeout_s": 0.5}, {"statement_timeout_s": 0.3}):
        db = Database(env.settings.database_url, min_size=1, max_size=3, **kw)
        db.open()
        app = create_app(env.settings, db=db, s3=env.app.state.s3, tasks=env.tasks)
        holder = psycopg.connect(pg())
        try:
            holder.execute("select 1 from core.match where id=%s for update", [mid])  # held until rollback
            with TestClient(app, base_url="http://testserver") as c:
                c.headers.update({"authorization": f"Bearer {ADMIN}"})
                r = c.post(f"/v1/matches/{mid}/uploads", json={"filename": "m.mp4", "size_bytes": 1000})
            assert r.status_code == 503 and r.json()["code"] == "service_unavailable", (kw, r.text)
            assert r.headers["retry-after"] == "5"
        finally:
            holder.rollback()
            holder.close()
            db.close()


def test_a_guest_gets_status_and_progress_of_a_run_and_nothing_about_how_it_is_made(env):
    mid = str(seed_match(env.pg))
    with env.eng.db.tx() as conn:
        rid = str(create_run(conn, match_id=mid, label="secret label", plugin_version=plugin_version(),
                             pipeline_version="test"))
    assert drive(env.eng, rid) == "succeeded"
    guest = anon(env)
    guest.get(env.client.post(f"/v1/matches/{mid}/share-links", json={}).json()["path"], follow_redirects=False)
    run = guest.get(f"/v1/runs/{rid}").json()
    assert run["label"] is None and run["purpose"] is None and run["warnings"] is None
    assert run["synthetic"] is True  # made-up data is shown to everybody
    stage = run["stages"][0]
    assert set(stage) >= {"stage", "status", "progress"}
    assert stage["queue"] is None and stage["attempt"] is None and stage["failures"] is None
    assert stage["error_code"] is None
    assert "secret label" not in guest.get(f"/v1/matches/{mid}/runs").text
    admin = env.client.get(f"/v1/runs/{rid}").json()
    assert admin["label"] == "secret label" and admin["stages"][0]["queue"] is not None


def test_a_repeated_key_on_match_creation_makes_one_match_when_the_requests_overlap(env, monkeypatch):
    """Two requests with one key at the same time: the second waits for the first, then gets the same answer. Without the
    lock both would insert a match (the match lock of uploads would hide that, so this path has none)."""
    from af_api.repo import matches as matches_repo

    real_add = matches_repo.add
    calls, gate = [], threading.Event()

    def slow_first(conn, *a, **k):
        calls.append(1)
        if len(calls) == 1:
            gate.wait(10)  # the first request holds the key until the test lets it go
        return real_add(conn, *a, **k)

    monkeypatch.setattr(matches_repo, "add", slow_first)
    title = f"overlap {uuid.uuid4().hex[:8]}"
    body = {"title": title, "sport": "football", "consent": consent(), "teams": []}
    headers = {"idempotency-key": "same-key-1", "authorization": f"Bearer {ADMIN}"}
    with ThreadPoolExecutor(2) as ex:
        first = ex.submit(lambda: env.client.post("/v1/matches", json=body, headers={"idempotency-key": "same-key-1"}))
        for _ in range(100):
            if calls:
                break
            time.sleep(0.02)
        second = ex.submit(lambda: anon(env).post("/v1/matches", json=body, headers=headers))
        for _ in range(40):  # without the lock the second request reaches the insert at once
            if len(calls) >= 2:
                break
            time.sleep(0.05)
        gate.set()
        r1, r2 = first.result(), second.result()
    assert r1.status_code == r2.status_code == 201
    assert r1.json() == r2.json()
    with env.app.state.db.tx() as conn:
        n = conn.execute("select count(*) as n from core.match where title=%s", [title]).fetchone()["n"]
    assert n == 1

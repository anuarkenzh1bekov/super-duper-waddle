"""API tests on a real DB (api_rw role) and S3 (moto): end-to-end flows, IDOR, share links, uploads."""

import json
import uuid

import psycopg
import pytest

from af_agent.pg_backend import PgBackend
from af_agent.planner import Agent
from af_agent.store import PgStore
from af_common.db import Database
from af_common.tokens import hash_token
from af_pipeline.validate import MockProber, validate_asset
from tests.api_env import anon, consent, new_match, ready_match, upload_video
from tests.helpers import drive, new_run, seed_match
from tests.unit.test_agent_planner import FakeLLM

pytestmark = pytest.mark.db
CORNERS = [{"image": [100, 100], "pitch": [0, 0]}, {"image": [1800, 120], "pitch": [10500, 0]},
           {"image": [1850, 1000], "pitch": [10500, 6800]}, {"image": [60, 980], "pitch": [0, 6800]}]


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
    assert c.get(f"/v1/matches/{mid}/events", params={"limit": 5, "cursor": p1["next_cursor"]}).json() == p2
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
    assert c.post(f"/v1/matches/{mid}/calibration", json={"t_ms": 1, "points": CORNERS}
                  ).json()["code"] == "no_input_expected"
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
    assert c.post(f"/v1/matches/{mid}/calibration", json={"t_ms": 1000, "points": CORNERS}).json()["resumed_runs"] == [rid]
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
    ok = admin.get("/internal/media-auth", headers=fwd(m1))
    assert ok.status_code == 200 and "Signature=" in ok.headers["x-af-authorization"]
    assert guest.get("/internal/media-auth", headers=fwd(m1)).status_code == 403  # the original upload is not a report
    enc = {"x-forwarded-uri": f"/media/matches/{m1}/%2e%2e/{m2}/x"}
    assert guest.get("/internal/media-auth", headers=enc).status_code == 403
    assert guest.get("/internal/media-auth", headers=fwd(m2)).status_code == 403
    assert guest.get("/internal/media-auth", headers={"x-forwarded-uri": f"/media/runs/{run2}/proxy/a1/proxy.mp4"}).status_code == 403
    assert guest.get("/internal/media-auth", headers={"x-forwarded-uri": f"/media/runs/{run1}/proxy/a1/proxy.mp4"}).status_code == 200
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

    def ask(self, match_id, question, hypothesis_id=None):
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
    with psycopg.connect(pg(None), autocommit=True) as a:
        a.execute("insert into agent.hypothesis (id, match_id, question, status, verdict) values (%s,%s,'q','done','confirmed')",
                  [hid, ready])
    got = c.get(f"/v1/hypotheses/{hid}").json()
    assert got["verdict"] == "confirmed" and got["match_id"] == ready
    assert [x["id"] for x in c.get(f"/v1/matches/{ready}/hypotheses").json()["items"]] == [hid]
    assert c.get("/v1/hypotheses/00000000-0000-0000-0000-0000000000bb").status_code == 404
    # an answer with a failed extra step, computed and stored by the code of the agent itself
    agent_db = Database(pg("agent_ro"), min_size=1, max_size=1)
    agent_db.open()
    try:
        plan = {"kind": "descriptive", "steps": [{"tool": "aggregate", "flt": {}}, {"tool": "get_metric", "name": "nope"}]}
        ans = Agent(FakeLLM(json.dumps(plan), "Done.")).ask("q", PgBackend(agent_db, ready))
        store = PgStore(agent_db)
        warned = store.create(ready, "q", None)
        store.finish(ready, warned, ans)
    finally:
        agent_db.close()
    expected = [{"code": "step_failed", "tool": "get_metric", "error": "unknown_metric", "comparisons": None},
                {"code": "synthetic_data", "tool": None, "error": None, "comparisons": None}]
    assert c.get(f"/v1/hypotheses/{warned}").json()["warnings"] == expected
    listed = {x["id"]: x["warnings"] for x in c.get(f"/v1/matches/{ready}/hypotheses").json()["items"]}
    assert listed == {hid: [], warned: expected}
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


def test_scope_of_one_match_hides_foreign_rows_from_a_guest(env):
    """The read views are filtered by the scope of the transaction: a guest of match 1 who asks about match 2 gets no row,
    and the admin's scope for match 2 shows match 2 only."""
    from af_api.security import Principal

    admin = env.client
    m1, m2 = str(seed_match(env.pg)), str(seed_match(env.pg))
    link = admin.post(f"/v1/matches/{m1}/share-links", json={"days": 7}).json()
    guest = Principal("share", uuid.UUID(m1), uuid.UUID(link["id"]))

    def visible(scope, match_id):
        with env.app.state.db.tx(scope) as conn:
            return conn.execute("select count(*) as n from read.match_context where match_id=%s",
                                [match_id]).fetchone()["n"]

    assert visible(guest.scope_for(m2), m2) == 0
    assert visible(guest.scope_for(m2), m1) == 1
    assert visible(Principal("admin").scope_for(m2), m1) == 0
    assert visible(Principal("admin").scope_for(m2), m2) == 1


def pages(env, path, limit):
    out, params = [], {"limit": limit}
    while True:
        r = env.client.get(path, params=params)
        assert r.status_code == 200, r.text
        assert len(r.json()["items"]) <= limit
        out += r.json()["items"]
        if r.json()["next_cursor"] is None:
            return out
        params["cursor"] = r.json()["next_cursor"]


def test_the_pages_of_events_and_clips_make_the_whole_list(env):
    """The clips had no second page and no fixed order among those of the same priority."""
    mid, rid = ready_match(env)
    with psycopg.connect(env.pg(), autocommit=True) as c:  # many equal ones, and a number a float of python writes differently
        c.execute("update perception.clip set priority = case when id %% 3 = 0 then 0.1 else 0.7 end where run_id=%s", [rid])
    for what, key in (("events", "event_ref"), ("clips", "clip_id")):
        path = f"/v1/matches/{mid}/{what}"
        whole = env.client.get(path, params={"limit": 500}).json()
        assert whole["next_cursor"] is None and len(whole["items"]) > 10
        assert pages(env, path, 3) == whole["items"] and len({x[key] for x in whole["items"]}) == len(whole["items"])
        assert env.client.get(path, params={"cursor": "%%%"}).json()["code"] == "validation_error"
    order = [(-x["priority"], x["clip_id"]) for x in whole["items"]]
    assert order == sorted(order) and len({p for p, _ in order}) == 2


def test_a_video_that_fails_in_processing_is_replaced_by_another_one(env, monkeypatch):
    """The whole way: the first video passes the check, no attempt can convert it, the coach uploads another one."""
    from af_contracts import RejectCode
    from af_pipeline.stages.base import UnusableVideo

    def cut_off(ctx):
        raise UnusableVideo("the video ends at 3000 ms instead of 600000 ms", RejectCode.INCOMPLETE, 3000)

    c, mid = env.client, new_match(env)
    _, asset = upload_video(env, mid)
    assert validate_asset(env.eng.db, env.eng.settings, MockProber(), asset) == "ready"
    first = c.get(f"/v1/matches/{mid}").json()["latest_run_id"]
    with monkeypatch.context() as m:
        m.setattr(env.eng.runner.impls["proxy"], "execute", cut_off)
        assert drive(env.eng, first) == "failed"
    match = c.get(f"/v1/matches/{mid}").json()
    assert match["status"] == "rejected" and [v["reject_code"] for v in match["videos"]] == ["incomplete_file"]
    _, asset = upload_video(env, mid, size=2001)
    assert c.get(f"/v1/matches/{mid}").json()["status"] == "validating"
    assert validate_asset(env.eng.db, env.eng.settings, MockProber(), asset) == "ready"
    match = c.get(f"/v1/matches/{mid}").json()  # the new video starts by itself, although the match has a run already
    assert match["status"] == "processing" and match["latest_run_id"] != first
    assert drive(env.eng, match["latest_run_id"]) == "succeeded"
    assert c.get(f"/v1/matches/{mid}").json()["status"] == "ready"


def test_a_failed_run_of_a_rejected_video_says_nothing_about_the_next_one(env):
    mid = str(seed_match(env.pg))
    assert drive(env.eng, new_run(env.eng, mid, mock={"fail": {"stage": "proxy", "times": 100}})) == "failed"
    assert env.client.get(f"/v1/matches/{mid}").json()["status"] == "failed"
    with psycopg.connect(env.pg(), autocommit=True) as c:
        c.execute("update core.video_asset set status='rejected', reject_code='incomplete_file' where match_id=%s", [mid])
        c.execute("insert into core.video_asset (id, match_id, seq_no, s3_key, size_bytes, status) values (gen_random_uuid(),%s,2,'n',1,'ready')", [mid])
    assert env.client.get(f"/v1/matches/{mid}").json()["status"] == "ready_to_process"

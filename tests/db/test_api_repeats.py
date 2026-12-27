"""API: requests that are sent again, lists in parts, two requests for one thing, and event streams."""

import asyncio
import threading
import time
import uuid

import psycopg
import pytest
from pydantic import SecretStr

from af_api.agent_client import AgentBusy, AgentUnavailable
from af_api.repo import matches as matches_repo
from af_api.repo import runs as runs_repo
from af_api.routes import runs as runs_module
from af_common.db import Database
from tests.api_env import ADMIN, anon, events_of, new_match, ready_match, upload_video
from tests.helpers import drive, new_run, seed_match

pytestmark = pytest.mark.db
KEY = {"idempotency-key": "the-same-key"}
CORNERS = [{"image": [100, 100], "pitch": [0, 0]}, {"image": [1800, 120], "pitch": [10500, 0]},
           {"image": [1850, 1000], "pitch": [10500, 6800]}, {"image": [60, 980], "pitch": [0, 6800]}]


def sql(env, text, *args):
    with psycopg.connect(env.pg(), autocommit=True) as c:
        cur = c.execute(text, args)
        return cur.fetchall() if cur.description else cur.rowcount


# ------------------------------------------------------------------ Idempotency-Key
def test_a_repeated_correction_is_made_once(env):
    mid, _ = ready_match(env)
    before = len(events_of(env, mid))
    body = {"action": "add", "payload": {"type_code": "pass", "t_ms": 5000, "team_side": "A"}}
    url = f"/v1/matches/{mid}/corrections"
    first, second = (env.client.post(url, json=body, headers=KEY) for _ in range(2))
    assert (first.status_code, second.status_code) == (201, 201) and first.json() == second.json()
    assert len(events_of(env, mid)) == before + 1
    other = {**body, "payload": {**body["payload"], "t_ms": 6000}}
    assert env.client.post(url, json=other, headers=KEY).json()["code"] == "idempotency_key_reused"
    assert env.client.post(url, json=body).json()["id"] != first.json()["id"]  # without the key it is a new one


def test_a_repeated_share_link_has_the_same_token_which_is_stored_nowhere(env):
    env.settings.share_link_secret = SecretStr("a-secret-for-tests")
    mid = str(seed_match(env.pg))
    url = f"/v1/matches/{mid}/share-links"
    first, second = (env.client.post(url, json={"days": 3}, headers=KEY) for _ in range(2))
    assert (first.status_code, second.status_code) == (201, 201) and first.json() == second.json()
    assert len(env.client.get(url).json()["items"]) == 1
    assert anon(env).get(second.json()["path"], follow_redirects=False).status_code == 303
    token = first.json()["token"]
    assert len(token) == 43 and env.client.post(url, json={}).json()["token"] != token
    stored = sql(env, "select response::text from core.idempotency_key where endpoint like %s", f"%{mid}/share-links")
    assert stored and all(token not in r[0] for r in stored)
    # a revoked link stays revoked, although its token can be computed again
    assert env.client.delete(f"/v1/share-links/{first.json()['id']}").status_code == 200
    again = env.client.post(url, json={"days": 3}, headers=KEY).json()
    assert anon(env).get(again["path"], follow_redirects=False).json()["code"] == "share_link_invalid"


@pytest.mark.parametrize("later", ["", "another-secret"])
def test_a_link_whose_token_cannot_be_computed_again_is_not_repeated_with_a_wrong_one(env, later):
    env.settings.share_link_secret = SecretStr("" if later else "a-secret-for-tests")
    url = f"/v1/matches/{seed_match(env.pg)}/share-links"
    first = env.client.post(url, json={}, headers=KEY).json()
    env.settings.share_link_secret = SecretStr(later)
    r = env.client.post(url, json={}, headers=KEY)
    assert r.status_code == 409
    assert r.json()["params"] == {"reason": "token_cannot_be_shown_again", "link_id": first["id"]}
    assert anon(env).get(first["path"], follow_redirects=False).status_code == 303  # the link itself works


class KeepingAgent:
    """Stores the question like the real agent, and can lose its answer after that."""

    def __init__(self, env):
        self.env, self.calls, self.fail_before, self.fail_after = env, 0, None, None

    def ask(self, match_id, question, hypothesis_id=None):
        self.calls += 1
        if self.fail_before:
            raise self.fail_before
        hid = str(hypothesis_id or uuid.uuid4())
        sql(self.env, "insert into agent.hypothesis (id, match_id, question) values (%s,%s,%s) on conflict (id) do nothing",
            hid, match_id, question)
        if self.fail_after:
            raise self.fail_after
        return hid


def test_a_repeated_question_is_asked_once_also_when_the_answer_was_lost(env):
    agent = env.app.state.agent = KeepingAgent(env)
    mid, _ = ready_match(env)
    url = f"/v1/matches/{mid}/questions"
    agent.fail_before = AgentBusy("busy")
    assert env.client.post(url, json={"text": "Why?"}, headers=KEY).json()["code"] == "agent_busy"
    agent.fail_before, agent.fail_after = None, AgentUnavailable("no answer in time")
    assert env.client.post(url, json={"text": "Why?"}, headers=KEY).json()["code"] == "agent_unavailable"  # but it was stored
    agent.fail_before = AgentUnavailable("down")
    got = env.client.post(url, json={"text": "Why?"}, headers=KEY)
    assert got.status_code == 202 and agent.calls == 2
    assert [h["id"] for h in env.client.get(f"/v1/matches/{mid}/hypotheses").json()["items"]] == [got.json()["hypothesis_id"]]
    assert env.client.post(url, json={"text": "Who?"}, headers=KEY).json()["code"] == "idempotency_key_reused"
    # the same key for another match is another question, and without a key every request is a new one
    agent.fail_before = agent.fail_after = None
    other, _ = ready_match(env)
    assert env.client.post(f"/v1/matches/{other}/questions", json={"text": "Why?"}, headers=KEY).json() != got.json()
    a, b = (env.client.post(url, json={"text": "Why?"}).json()["hypothesis_id"] for _ in range(2))
    assert a != b


def test_two_questions_at_once_with_one_key_are_told_apart(env):
    mid, _ = ready_match(env)

    class Slower(KeepingAgent):
        def ask(self, match_id, question, hypothesis_id=None):  # the other request was faster by a moment
            super().ask(match_id, "Who?", hypothesis_id)
            return super().ask(match_id, question, hypothesis_id)

    env.app.state.agent = Slower(env)
    r = env.client.post(f"/v1/matches/{mid}/questions", json={"text": "Why?"}, headers=KEY)
    assert r.json()["code"] == "idempotency_key_reused"


def test_a_repeated_completion_tells_the_real_state_of_the_video(env):
    mid = new_match(env)
    uid, aid = upload_video(env, mid)
    url = f"/v1/uploads/{uid}/complete"
    body = {"parts": [{"part_number": 1, "etag": "x"}]}
    assert env.client.post(url, json=body).json() == {"asset_id": aid, "status": "validating"}
    sql(env, "update core.video_asset set status='rejected', reject_code='too_short' where id=%s", aid)
    assert env.client.post(url, json=body).json() == {"asset_id": aid, "status": "rejected"}


# ------------------------------------------------------------------ transactions that meet
@pytest.mark.parametrize("error", [psycopg.errors.DeadlockDetected, psycopg.errors.SerializationFailure])
def test_a_request_stopped_in_favour_of_another_one_is_repeated(env, monkeypatch, error):
    mid = str(seed_match(env.pg))
    rid = str(new_run(env.eng, mid))
    real, calls = runs_repo.cancel, []

    def cancel(conn, run_id):
        out = real(conn, run_id)  # what was done before the error is rolled back with it
        calls.append(out)
        if len(calls) < 3:
            raise error("the database chose this one")
        return out

    monkeypatch.setattr(runs_repo, "cancel", cancel)
    assert env.client.post(f"/v1/runs/{rid}/cancel").status_code == 200 and calls == [True, True, True]
    calls.clear()
    monkeypatch.setattr(runs_repo, "cancel", lambda conn, run_id: calls.append(1) or (_ for _ in ()).throw(error("again")))
    r = env.client.post(f"/v1/runs/{rid}/cancel")
    assert r.status_code == 503 and len(calls) == 3 and r.headers["retry-after"]


def test_two_calibrations_at_once_do_not_both_claim_the_run(env, monkeypatch):
    mid = str(seed_match(env.pg))
    rid = str(new_run(env.eng, mid, mock={"calibration": "needs_input"}))
    assert drive(env.eng, rid) == "waiting_for_input"
    real, both = runs_repo.waiting_for_calibration, threading.Barrier(2, timeout=10)

    def waiting(conn, match_id):
        out = real(conn, match_id)
        both.wait()  # both requests have read the list before one of them goes on
        return out

    monkeypatch.setattr(runs_repo, "waiting_for_calibration", waiting)
    answers = []

    def send():
        answers.append(anon(env).post(f"/v1/matches/{mid}/calibration", json={"t_ms": 1000, "points": CORNERS},
                                      headers={"authorization": f"Bearer {ADMIN}"}))

    threads = [threading.Thread(target=send) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    by_code = {r.status_code: r.json() for r in answers}
    assert sorted(by_code) == [202, 409], [r.text for r in answers]
    assert by_code[202] == {"resumed_runs": [rid]} and by_code[409]["code"] == "no_input_expected"
    assert sql(env, "select count(*) from core.manual_calibration where match_id=%s", mid) == [(1,)]


# ------------------------------------------------------------------ lists
def pages(client, url, limit):
    seen, cursor = [], None
    for _ in range(100):
        r = client.get(url, params={"limit": limit, **({"cursor": cursor} if cursor else {})})
        assert r.status_code == 200, r.text
        body = r.json()
        assert len(body["items"]) <= limit
        seen += body["items"]
        cursor = body["next_cursor"]
        if cursor is None:
            return seen
        assert len(body["items"]) == limit
    raise AssertionError("the list does not end")


def test_every_growing_list_comes_in_parts(env):
    mid, rid = ready_match(env)
    base = f"/v1/matches/{mid}"
    events = [int(e["event_ref"][2:]) for e in events_of(env, mid)][:5]
    for e in events:
        assert env.client.post(f"{base}/corrections", json={"action": "delete", "target_id": e}).status_code == 201
    same_moment = "2026-01-01T10:00:00+00"
    for _ in range(4):
        sql(env, "insert into perception.run (id, match_id, status, config_hash, created_at)"
                 " values (gen_random_uuid(),%s,'failed','h',%s)", mid, same_moment)
        sql(env, "insert into agent.hypothesis (id, match_id, question, created_at) values (gen_random_uuid(),%s,'q',%s)",
            mid, same_moment)
    for path, key, n in (("runs", "id", 5), ("corrections", "id", 5), ("hypotheses", "id", 4), ("tracks", "track_id", 23)):
        whole = [x[key] for x in env.client.get(f"{base}/{path}").json()["items"]]
        assert len(whole) == len(set(whole)) == n, path
        for limit in (1, 2, n - 1, n, n + 1):
            assert [x[key] for x in pages(env.client, f"{base}/{path}", limit)] == whole, (path, limit)
        assert env.client.get(f"{base}/{path}", params={"limit": n}).json()["next_cursor"] is None
        for bad in ("x", "%00", "w7w=", "fHx8", "LTE=", "OTk5OTk5OTk5OTk5OTk5OTk5OTk5OTk="):
            r = env.client.get(f"{base}/{path}", params={"cursor": bad})
            assert (r.status_code, r.json()["params"]) == (422, {"field": "cursor"}), (path, bad)
    assert next(r for r in pages(env.client, f"{base}/runs", 2) if r["is_active"])["id"] == rid


# ------------------------------------------------------------------ event streams
def test_the_stream_of_an_admin_ends_with_the_session_also_when_a_link_is_left(env, monkeypatch):
    """The browser of an admin who opened a share link has two sessions. After the logout only the one of the guest is left,
    and a guest must not see the details that the open stream shows."""
    monkeypatch.setattr(runs_module, "SSE_WAIT_S", 0.1)
    monkeypatch.setattr(runs_module, "SSE_RECHECK_S", 0.1)
    monkeypatch.setattr(runs_module, "SSE_MAX_S", 6)
    mid = str(seed_match(env.pg))
    rid = str(new_run(env.eng, mid))
    env.client.get(env.client.post(f"/v1/matches/{mid}/share-links", json={}).json()["path"], follow_redirects=False)
    timer = threading.Timer(0.5, lambda: sql(env, "delete from core.session where kind='admin'"))
    timer.start()
    start = time.monotonic()
    with env.client.stream("GET", f"/v1/runs/{rid}/events") as r:
        "".join(r.iter_text())
    assert time.monotonic() - start < 4
    timer.join()
    assert env.client.get("/v1/auth/me").json()["kind"] == "share"


def test_one_visitor_cannot_open_streams_without_end(env, monkeypatch):
    monkeypatch.setattr(runs_module, "SSE_WAIT_S", 0.05)
    monkeypatch.setattr(runs_module, "SSE_MAX_S", 1.5)
    monkeypatch.setattr(runs_module, "SSE_PER_VISITOR", 2)
    mid = str(seed_match(env.pg))
    rid = str(new_run(env.eng, mid))
    guest = anon(env)
    guest.get(env.client.post(f"/v1/matches/{mid}/share-links", json={}).json()["path"], follow_redirects=False)
    codes = []

    def watch(client):
        with client.stream("GET", f"/v1/runs/{rid}/events") as r:
            codes.append(r.status_code)
            r.read()

    threads = [threading.Thread(target=watch, args=(env.client,)) for _ in range(2)]
    for t in threads:
        t.start()
    hub = None
    for _ in range(100):
        hub = getattr(env.app.state, "run_hub", None)
        if hub and hub.open.total() == 2:
            break
        time.sleep(0.02)
    r = env.client.get(f"/v1/runs/{rid}/events")
    assert (r.status_code, r.json()["code"]) == (429, "rate_limited") and r.headers["retry-after"]
    watch(guest)  # another visitor is not affected
    for t in threads:
        t.join(10)
    assert codes == [200] * 3 and not hub.open
    watch(env.client)  # the places are free again
    assert codes[-1] == 200


def test_streams_that_are_opened_together_see_each_other(env, monkeypatch):
    monkeypatch.setattr(runs_module, "SSE_PER_VISITOR", 2)
    monkeypatch.setattr(runs_module, "SSE_WAIT_S", 0.05)
    monkeypatch.setattr(runs_module, "SSE_MAX_S", 1)
    real, together, codes = runs_repo.one_snapshot, threading.Barrier(6), []

    def slow(conn):  # all requests are there before the first of them has started its stream
        time.sleep(0.4)
        real(conn)

    monkeypatch.setattr(runs_repo, "one_snapshot", slow)
    url = f"/v1/runs/{new_run(env.eng, seed_match(env.pg))}/events"

    def watch():
        together.wait(5)
        with env.client.stream("GET", url) as r:
            codes.append(r.status_code)
            r.read()

    threads = [threading.Thread(target=watch) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert sorted(codes) == [200, 200, 429, 429, 429, 429]
    for _ in range(3):  # a run that does not exist gives its place back
        assert env.client.get(f"/v1/runs/{uuid.uuid4()}/events").status_code == 404
    assert not env.app.state.run_hub.open


def test_a_client_that_leaves_before_the_first_line_gives_its_place_back():
    hub = runs_module.RunEventHub(None)
    leave = hub.enter("somebody")
    assert hub.open == {"somebody": 1}

    async def lines():
        yield "never"

    async def gone(*a):
        raise OSError("the client is gone")

    with pytest.raises(BaseException):  # noqa: B017 - which one is up to the framework
        asyncio.run(runs_module._Stream(lines(), leave)({"type": "http", "asgi": {"spec_version": "2.4"}}, gone, gone))
    assert not hub.open
    leave()
    assert not hub.open


def test_a_request_that_is_repeated_counts_once(env, monkeypatch):
    env.settings.rate_limit_enabled, env.settings.rate_limit_uploads_per_hour = True, 1
    mid = new_match(env)
    real, calls = matches_repo.lock_for_write, []

    def lock(*a, **kw):
        calls.append(1)
        if len(calls) == 1:
            raise psycopg.errors.DeadlockDetected("the database chose this one")
        return real(*a, **kw)

    monkeypatch.setattr(matches_repo, "lock_for_write", lock)
    body = {"filename": "a.mp4", "size_bytes": 1000}
    assert env.client.post(f"/v1/matches/{mid}/uploads", json=body).status_code == 201 and len(calls) == 2
    assert env.client.post(f"/v1/matches/{mid}/uploads", json=body).status_code == 429


def test_the_answers_of_the_list_of_streams_do_not_hold_a_connection(env):
    """The limit is there because a stream asks the database again and again; between the questions it holds nothing."""
    small = Database(env.settings.database_url, min_size=1, max_size=1)
    small.open()
    env.app.state.db, old = small, env.app.state.db
    try:
        rid = str(new_run(env.eng, seed_match(env.pg)))
        t = threading.Thread(target=lambda: env.client.get(f"/v1/runs/{rid}/events"))
        t.start()
        time.sleep(0.5)
        assert env.client.get("/v1/matches").status_code == 200
        env.client.post(f"/v1/runs/{rid}/cancel")
        t.join(15)
        assert not t.is_alive()
    finally:
        env.app.state.db = old
        small.close()

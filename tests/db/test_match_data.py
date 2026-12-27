"""What the coach or the operator changes around a finished match: clips after corrections, periods, consent, audit."""

import json
import uuid

import psycopg
import pytest

from af_agent.model import EventFilter
from af_agent.pg_backend import PgBackend
from af_agent.toolbox import ToolBox
from af_api.repo import matches as matches_repo
from af_common.db import Database
from tests.api_env import add_correction, anon, consent, events_of, ready_match
from tests.helpers import new_run, run_status, seed_match, stage_statuses

pytestmark = pytest.mark.db


def clips_of(env, mid, client=None):
    r = (client or env.client).get(f"/v1/matches/{mid}/clips", params={"limit": 500})
    assert r.status_code == 200, r.text
    return r.json()["items"]


def audit_of(env, mid):
    with psycopg.connect(env.pg(), autocommit=True) as c:
        return c.execute("select action, actor, details from core.audit_log where match_id=%s order by id", [mid]).fetchall()


# ------------------------------------------------------------------ clips
def test_clips_follow_the_corrections_of_their_event(env):
    mid, _ = ready_match(env)
    before = [c for c in clips_of(env, mid) if c["kind"] == "event"]
    events = {int(e["event_ref"][2:]): e for e in events_of(env, mid)}
    # an event is moved by five seconds, so it must not be one that would leave its period
    periods = env.client.get(f"/v1/matches/{mid}/periods").json()["items"]
    middle = [c for c in before if 60_000 < c["t_start_ms"] < 500_000 and any(
        p["t_start_ms"] <= events[c["event_id"]]["t_ms"] and events[c["event_id"]]["t_ms"] + 5000 < p["t_end_ms"]
        for p in periods)]
    gone, moved, retyped = (c["event_id"] for c in middle[:3])
    new_type = "shot" if events[retyped]["type_code"] != "shot" else "pass"
    undo = add_correction(env, mid, action="delete", target_id=gone)
    add_correction(env, mid, action="edit", target_id=moved, payload={"t_ms": events[moved]["t_ms"] + 5000})
    add_correction(env, mid, action="edit", target_id=retyped, payload={"type_code": new_type, "attrs": {}})

    was = {c["event_id"]: c for c in before}
    now = {c["event_id"]: c for c in clips_of(env, mid) if c["kind"] == "event"}
    assert gone not in now and len(now) == len(was) - 1
    assert gone not in {c["event_id"] for c in clips_of(env, mid)}  # review moments of the event are gone as well
    assert (now[moved]["t_start_ms"], now[moved]["t_end_ms"]) == (was[moved]["t_start_ms"] + 5000,
                                                                  was[moved]["t_end_ms"] + 5000)
    assert now[retyped]["reason_code"] == f"event_{new_type}"
    untouched = set(was) - {gone, moved, retyped}
    assert all(now[i] == was[i] for i in untouched)

    assert env.client.delete(f"/v1/corrections/{undo}").status_code == 200
    assert gone in {c["event_id"] for c in clips_of(env, mid)}


def test_a_moved_event_stays_inside_the_video_and_its_period(env):
    """Moves out of the video or out of the period of the event are refused (422), a move inside both is kept."""
    mid, _ = ready_match(env)
    before = {c["event_id"]: c for c in clips_of(env, mid) if c["kind"] == "event"}
    target = next(e for e in events_of(env, mid) if e["period_no"] is not None)
    eid = int(target["event_ref"][2:])
    period = next(p for p in env.client.get(f"/v1/matches/{mid}/timeline").json()["periods"]
                  if p["period_no"] == target["period_no"])

    def move(t_ms):
        return env.client.post(f"/v1/matches/{mid}/corrections",
                               json={"action": "edit", "target_id": eid, "payload": {"t_ms": t_ms}})

    r = move(24 * 3600_000)  # after the end of the video
    assert r.status_code == 422 and r.json()["params"]["field"] == "payload.t_ms"
    r = move(period["t_end_ms"] + 1)  # into the next half
    assert r.status_code == 422 and r.json()["params"]["reason"] == "outside_period"
    assert move(period["t_start_ms"] + 1000).status_code == 201
    now = {x["event_id"]: x for x in clips_of(env, mid) if x["kind"] == "event"}
    assert eid in now and set(now) == set(before)


def test_an_event_may_end_with_its_period_and_keeps_its_length_when_it_is_moved(env):
    mid, _ = ready_match(env)
    period = env.client.get(f"/v1/matches/{mid}/timeline").json()["periods"][0]
    end = period["t_end_ms"]
    add_correction(env, mid, action="add", payload={"type_code": "shot", "team_side": "A", "t_ms": end - 1000, "t_end_ms": end,
                                                    "period_no": period["period_no"]})
    with psycopg.connect(env.pg(None)) as c:  # the placeholder events have no end
        event, t_ms = c.execute("update perception.event e set t_end_ms = t_ms + 700 from perception.active_run a where"
                                " a.run_id = e.run_id and a.match_id = %s and e.period_no = 1 returning e.id, e.t_ms", [mid]).fetchone()
    new_time = t_ms - 500 if t_ms > 1000 else t_ms + 1500
    add_correction(env, mid, action="edit", target_id=event, payload={"t_ms": new_time})
    moved = next(e for e in events_of(env, mid) if e["event_ref"] == f"e:{event}")
    assert (moved["t_ms"], moved["t_end_ms"]) == (new_time, new_time + 700)


def test_a_checked_event_is_no_longer_a_low_confidence_moment(env):
    mid, _ = ready_match(env)
    low = next(c for c in clips_of(env, mid) if c["reason_code"] == "low_confidence_event")
    add_correction(env, mid, action="edit", target_id=low["event_id"], payload={"outcome": "success"})
    assert low["clip_id"] not in {c["clip_id"] for c in clips_of(env, mid)}


def test_clips_of_another_match_stay_invisible(env):
    mid, _ = ready_match(env)
    other, _ = ready_match(env)
    with psycopg.connect(env.pg("agent_ro")) as c:
        c.execute("select set_config('app.match_ids', %s, true)", [other])
        assert c.execute("select distinct match_id::text from read.clips").fetchall() == [(other,)]
        c.execute("select set_config('app.match_ids', '', true)")
        assert c.execute("select count(*) from read.clips").fetchone() == (0,)


# ------------------------------------------------------------------ periods
PERIODS = [{"period_no": 1, "kind": "half", "t_start_ms": 0, "t_end_ms": 200_000, "side_a_attacks": "-x"},
           {"period_no": 2, "kind": "half", "t_start_ms": 250_000, "t_end_ms": 600_000, "side_a_attacks": "+x"}]


def test_the_coach_sets_periods_and_everything_follows(env, pg):
    mid, _ = ready_match(env)
    url = f"/v1/matches/{mid}/periods"
    before, auto = events_of(env, mid), env.client.get(f"/v1/matches/{mid}/timeline").json()["periods"]
    assert {p["source"] for p in auto} == {"auto"}
    agent_db = Database(pg("agent_ro"), min_size=1, max_size=1)
    agent_db.open()
    try:
        version = PgBackend(agent_db, mid).correction_version()
        r = env.client.put(url, json={"periods": PERIODS})
        assert r.status_code == 200, r.text
        assert r.json()["items"] == [{**p, "source": "manual"} for p in PERIODS]
        assert env.client.get(f"/v1/matches/{mid}/timeline").json()["periods"] == r.json()["items"]

        for old, new in zip(before, events_of(env, mid), strict=True):
            t = new["t_ms"]
            assert new["period_no"] == (1 if t < 200_000 else 2 if t >= 250_000 else None)
            if new["period_no"] is None:  # nobody knows which way the team attacks between the periods
                assert new["x_att_cm"] is None and new["y_att_cm"] is None
            else:
                right = (new["team_side"] == "A") == (new["period_no"] == 2)
                assert new["x_att_cm"] == (new["x_cm"] if right else 10_500 - new["x_cm"])
            assert (new["event_ref"], new["x_cm"]) == (old["event_ref"], old["x_cm"])
        agent = PgBackend(agent_db, mid)
        assert agent.correction_version() != version  # answers for the old periods get other result ids
        assert ToolBox(agent).aggregate(EventFilter(), group_by="period_no").data["rows"]["1"] == sum(
            e["t_ms"] < 200_000 for e in before)
    finally:
        agent_db.close()

    # one manual period hides the detected ones too: two lists cannot be mixed without overlaps
    assert [p["period_no"] for p in env.client.put(url, json={"periods": PERIODS[:1]}).json()["items"]] == [1]
    assert env.client.delete(url).json()["items"] == auto
    assert events_of(env, mid) == before
    assert [a[0] for a in audit_of(env, mid)] == ["periods.set", "periods.set", "periods.reset"]


@pytest.mark.parametrize("periods", [
    [], [PERIODS[1], PERIODS[0]], [PERIODS[0], {**PERIODS[1], "t_start_ms": 199_999}],
    [PERIODS[0], {**PERIODS[1], "period_no": 1}], [{**PERIODS[0], "t_end_ms": 0}], [{**PERIODS[0], "side_a_attacks": "left"}],
    [{**PERIODS[0], "t_end_ms": 600_001}], [{**PERIODS[0], "period_no": "1"}], [{**PERIODS[0], "x": 1}],
])
def test_periods_that_make_no_sense_are_refused(env, periods):
    mid, _ = ready_match(env)
    r = env.client.put(f"/v1/matches/{mid}/periods", json={"periods": periods})
    assert r.status_code == 422 and r.json()["code"] == "validation_error", r.text
    assert {p["source"] for p in env.client.get(f"/v1/matches/{mid}/timeline").json()["periods"]} == {"auto"}


def test_a_guest_cannot_change_periods_or_consent(env):
    mid, _ = ready_match(env)
    guest = anon(env)
    guest.get(env.client.post(f"/v1/matches/{mid}/share-links", json={}).json()["path"], follow_redirects=False)
    assert guest.get(f"/v1/matches/{mid}/timeline").status_code == 200
    assert guest.put(f"/v1/matches/{mid}/periods", json={"periods": PERIODS}).status_code == 403
    assert guest.delete(f"/v1/matches/{mid}/periods").status_code == 403
    assert guest.post(f"/v1/matches/{mid}/consent/withdraw",
                      json={"scope": ["processing"], "requested_by": "x"}).status_code == 403


# ------------------------------------------------------------------ consent
def withdraw(env, mid, *scope):
    r = env.client.post(f"/v1/matches/{mid}/consent/withdraw", json={"scope": list(scope), "requested_by": "Parent"})
    assert r.status_code == 200, r.text
    return r.json()


def test_a_withdrawn_consent_stops_processing_and_closes_links(env):
    mid, done = ready_match(env)
    active = [new_run(env.eng, mid) for _ in range(2)]
    link = env.client.post(f"/v1/matches/{mid}/share-links", json={}).json()["path"]
    guest = anon(env)
    guest.get(link, follow_redirects=False)
    assert guest.get(f"/v1/matches/{mid}").status_code == 200

    assert withdraw(env, mid, "processing") == {"scope": ["filming"], "canceled_runs": 2, "revoked_links": 1}
    assert {run_status(env.eng, r) for r in active} == {"canceled"}
    assert set(stage_statuses(env.eng, active[0]).values()) == {"canceled"}
    assert run_status(env.eng, done) == "succeeded"  # the report stays until the match is deleted
    assert env.client.get(f"/v1/matches/{mid}/summary").status_code == 200
    assert guest.get(f"/v1/matches/{mid}").status_code == 401
    assert anon(env).get(link, follow_redirects=False).status_code != 303
    for path in ("runs", "share-links"):
        r = env.client.post(f"/v1/matches/{mid}/{path}", json={})
        assert r.json()["code"] == "consent_required", path
    with pytest.raises(psycopg.Error) as e:  # the automatic start of the pipeline is refused as well
        new_run(env.eng, mid)
    assert e.value.sqlstate == "AF006"

    # a consent given later counts again; the history of both stays
    r = env.client.post(f"/v1/matches/{mid}/consent", json=consent(("processing",)))
    assert r.json() == {"scope": ["filming", "processing"]}
    assert env.client.post(f"/v1/matches/{mid}/runs", json={}).status_code == 202
    assert {"consent.withdraw", "consent.add", "run.start"} <= {a[0] for a in audit_of(env, mid)}


def test_scopes_are_withdrawn_one_by_one_but_filming_takes_processing_with_it(env):
    mid = str(seed_match(env.pg))
    env.client.post(f"/v1/matches/{mid}/consent", json=consent(("training",)))
    run = new_run(env.eng, mid)
    assert withdraw(env, mid, "training") == {"scope": ["filming", "processing"], "canceled_runs": 0, "revoked_links": 0}
    assert run_status(env.eng, run) == "pending"
    assert withdraw(env, mid, "filming") == {"scope": [], "canceled_runs": 1, "revoked_links": 0}


def test_the_application_cannot_forge_a_withdrawal(pg):
    mid = seed_match(pg)
    with psycopg.connect(pg("api_rw"), autocommit=True) as c, pytest.raises(psycopg.errors.InsufficientPrivilege):
        c.execute("insert into core.consent_withdrawal (match_id, scope, last_consent_id, requested_by, author)"
                  " values (%s,'{processing}',0,'x','x')", [mid])
    with psycopg.connect(pg("pipeline_rw"), autocommit=True) as c, pytest.raises(psycopg.errors.InsufficientPrivilege):
        c.execute("select core.withdraw_consent(%s,'{processing}','x',null,'x')", [mid])


# ------------------------------------------------------------------ audit
def test_changes_of_a_match_are_in_the_audit_log(env):
    mid, _ = ready_match(env, )
    ev = int(events_of(env, mid)[0]["event_ref"][2:])
    cid = add_correction(env, mid, action="delete", target_id=ev)
    env.client.delete(f"/v1/corrections/{cid}")
    rid = env.client.post(f"/v1/matches/{mid}/runs", json={}).json()["run_id"]
    env.client.post(f"/v1/runs/{rid}/cancel")
    env.client.post(f"/v1/runs/{rid}/cancel")  # refused: nothing happened, so nothing is recorded
    log = audit_of(env, mid)
    assert [a[0] for a in log] == ["correction.add", "correction.revert", "run.start", "run.cancel"]
    assert {a[1] for a in log} == {"admin"}
    assert log[0][2]["correction_id"] == cid and log[0][2]["target_id"] == ev and log[3][2] == {"run_id": rid}
    with psycopg.connect(env.pg(), autocommit=True) as c:
        assert c.execute("select reverted_by from core.correction where id=%s", [cid]).fetchone() == ("admin",)


def test_a_repeated_request_with_a_key_is_recorded_once(env):
    mid = str(seed_match(env.pg))
    for _ in range(2):
        r = env.client.post(f"/v1/matches/{mid}/runs", json={}, headers={"idempotency-key": "k"})
        assert r.status_code == 202
    assert [a[0] for a in audit_of(env, mid)] == ["run.start"]


def test_the_audit_log_has_no_names_and_no_free_text(env):
    mid = env.client.post("/v1/matches", json={"title": "Secret title", "sport": "football", "consent": consent()}).json()["id"]
    withdraw(env, mid, "training")
    text = json.dumps([a[2] for a in audit_of(env, mid)])
    assert "Coach" not in text and "Parent" not in text and "Secret" not in text


def test_made_up_data_is_marked_in_the_match_the_timeline_and_the_summary(env):
    mid, _ = ready_match(env)
    assert env.client.get(f"/v1/matches/{mid}").json()["synthetic"] is True
    assert env.client.get(f"/v1/matches/{mid}/timeline").json()["synthetic"] is True
    assert env.client.get(f"/v1/matches/{mid}/summary").json()["match"]["synthetic"] is True


def test_events_outside_the_periods_are_counted_on_every_change_of_periods(env):
    mid, _ = ready_match(env)
    events = events_of(env, mid)
    put = env.client.put(f"/v1/matches/{mid}/periods", json={"periods": [
        {"period_no": 1, "kind": "half", "t_start_ms": 0, "t_end_ms": 1000, "side_a_attacks": "+x"}]})
    assert put.status_code == 200, put.text
    assert put.json()["events_outside"] == sum(e["t_ms"] >= 1000 for e in events) > 0
    assert env.client.get(f"/v1/matches/{mid}/periods").json()["events_outside"] == put.json()["events_outside"]


def test_the_delete_of_a_match_gets_a_longer_statement_limit_than_the_others(env):
    """Deleting follows every foreign key of the match in one statement: it is allowed more time than the pool's 30 s."""
    mid = uuid.UUID(str(seed_match(env.pg)))
    with env.app.state.db.tx() as conn:
        matches_repo.delete(conn, mid, "admin")
        assert conn.execute("show statement_timeout").fetchone()["statement_timeout"] == "5min"

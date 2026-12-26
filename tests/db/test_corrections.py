"""Corrections: typed values, merged edits, bad stored rows, recomputed metrics, carry-over between runs."""

import json

import psycopg
import pytest
from psycopg.rows import dict_row

from af_agent.pg_backend import PgBackend
from af_pipeline.derived import refresh_metrics
from tests.api_env import add_correction, events_of, ready_match
from tests.helpers import drive, new_run

pytestmark = pytest.mark.db


def corr(env, mid, **body):
    return env.client.post(f"/v1/matches/{mid}/corrections", json=body)


def eid(ev):
    return int(ev["event_ref"].split(":")[1])


@pytest.mark.parametrize("payload", [
    {"x_cm": 12.5}, {"x_cm": "7"}, {"x_cm": None}, {"x_cm": 10**9}, {"team_side": "Z"}, {"type_code": "banana"},
    {"outcome": "maybe"}, {"t_ms": -1}, {"t_ms": True}, {"t_ms": 10**12}, {"nope": 1}, {},
])
def test_edit_with_a_bad_value_is_refused(env, payload):
    mid, _ = ready_match(env)
    ev = events_of(env, mid)[0]
    r = corr(env, mid, action="edit", target_id=eid(ev), payload=payload)
    assert r.status_code == 422, r.text
    assert events_of(env, mid)[0] == ev


def test_added_event_is_checked_and_gets_its_period_from_the_time(env):
    mid, _ = ready_match(env)
    assert corr(env, mid, action="add", payload={"type_code": "shot", "t_ms": 5, "attrs": {"on_target": "yes"}}
                ).status_code == 422
    assert corr(env, mid, action="add", payload={"type_code": "shot", "t_ms": 50, "t_end_ms": 10}).status_code == 422
    r = corr(env, mid, action="add", payload={"type_code": "shot", "t_ms": 400_000, "team_side": "A",
                                             "attrs": {"on_target": True}})
    assert r.status_code == 201, r.text
    added = next(e for e in events_of(env, mid) if e["event_ref"] == f"c:{r.json()['id']}")
    assert added["period_no"] == 2  # the second half starts at 300000 ms


def test_second_edit_keeps_the_first_and_revert_undoes_only_its_own_fields(env):
    mid, _ = ready_match(env)
    ev = events_of(env, mid)[0]
    other = "B" if ev["team_side"] == "A" else "A"
    assert corr(env, mid, action="edit", target_id=eid(ev), payload={"team_side": other}).status_code == 201
    second = corr(env, mid, action="edit", target_id=eid(ev), payload={"x_cm": 777}).json()["id"]

    def now():
        return next(e for e in events_of(env, mid) if e["event_ref"] == ev["event_ref"])

    assert (now()["team_side"], now()["x_cm"]) == (other, 777)
    assert env.client.delete(f"/v1/corrections/{second}").status_code == 200
    assert (now()["team_side"], now()["x_cm"]) == (other, ev["x_cm"])


def test_bad_rows_already_in_the_database_do_not_break_reading(env):
    mid, rid = ready_match(env)
    evs = events_of(env, mid)
    with psycopg.connect(env.pg("api_rw"), autocommit=True) as c:
        for payload in ({"x_cm": 12.5}, {"x_cm": "abc", "team_side": "Z", "type_code": "banana", "outcome": "maybe"},
                        {"t_ms": 1e30}):
            c.execute("insert into core.correction (match_id, run_id, target_kind, target_id, action, payload)"
                      " values (%s,%s,'event',%s,'edit',%s)", [mid, rid, eid(evs[0]), json.dumps(payload)])
        c.execute("insert into core.correction (match_id, run_id, target_kind, action, payload)"
                  " values (%s,%s,'event','add','{\"type_code\":\"banana\",\"t_ms\":\"x\"}')", [mid, rid])
    after = events_of(env, mid)
    assert len(after) == len(evs)
    got = next(e for e in after if e["event_ref"] == evs[0]["event_ref"])
    assert (got["type_code"], got["team_side"], got["t_ms"]) == (evs[0]["type_code"], evs[0]["team_side"], evs[0]["t_ms"])
    assert len(PgBackend(env.eng.db_agent(), mid).events()) == len(evs)


def pass_accuracy(env, mid, side):
    r = env.client.get(f"/v1/matches/{mid}/metrics", params={"name": "pass_accuracy"}).json()
    return next(m for m in r["items"] if m["team_side"] == side), r["pending_recalculation"]


def test_metrics_follow_the_corrections(env):
    mid, _ = ready_match(env)
    # the generated match may have no passes of this team: make one that failed and one that did not
    for e, outcome in zip(events_of(env, mid), ("fail", "success"), strict=False):
        r = corr(env, mid, action="edit", target_id=eid(e),
                 payload={"type_code": "pass", "team_side": "A", "outcome": outcome})
        assert r.status_code == 201
    passes = [e for e in events_of(env, mid) if e["type_code"] == "pass" and e["team_side"] == "A"]
    refresh_metrics(env.eng.db, limit=1000)  # what earlier tests left in this database
    before, pending = pass_accuracy(env, mid, "A")
    assert before["n_samples"] == len(passes) and not pending
    failed = [e for e in passes if e["outcome"] == "fail"]
    ids = [corr(env, mid, action="delete", target_id=eid(e)).json()["id"] for e in failed]
    assert pass_accuracy(env, mid, "A")[1] is True  # old numbers are marked as being recalculated
    assert refresh_metrics(env.eng.db) == 1
    after, pending = pass_accuracy(env, mid, "A")
    assert (after["value"], after["n_samples"], pending) == (100.0, len(passes) - len(failed), False)
    assert refresh_metrics(env.eng.db) == 0
    for i in ids:
        env.client.delete(f"/v1/corrections/{i}")
    refresh_metrics(env.eng.db)
    assert pass_accuracy(env, mid, "A")[0]["value"] == before["value"]


def test_corrections_move_to_the_newly_activated_run(env):
    mid, r1 = ready_match(env)
    evs = events_of(env, mid)
    n = len(evs)
    add_correction(env, mid, action="delete", target_id=eid(evs[0]))
    add_correction(env, mid, action="edit", target_id=eid(evs[1]), payload={"x_cm": 111})
    add_correction(env, mid, action="edit", target_id=eid(evs[1]), payload={"y_cm": 222})
    add_correction(env, mid, action="add", payload={"type_code": "shot", "t_ms": 3, "team_side": "A"})
    r2 = str(new_run(env.eng, mid))
    assert drive(env.eng, r2) == "succeeded"
    body = env.client.post(f"/v1/runs/{r2}/activate").json()
    assert body["corrections"] == {"applied": 4, "unmatched": 0}
    after = events_of(env, mid)
    assert len(after) == n  # one removed, one added
    moved = next(e for e in after if e["t_ms"] == evs[1]["t_ms"])
    assert (moved["x_cm"], moved["y_cm"], moved["is_corrected"]) == (111, 222, True)
    items = env.client.get(f"/v1/matches/{mid}/corrections").json()["items"]
    assert len(items) == 4 and {i["run_id"] for i in items} == {r2}
    # going back: a correction reverted in the second run is reverted in the first one too
    env.client.delete(f"/v1/corrections/{next(i['id'] for i in items if i['action'] == 'delete')}")
    env.client.post(f"/v1/runs/{r1}/activate")
    assert len(events_of(env, mid)) == n + 1
    assert len(env.client.get(f"/v1/matches/{mid}/corrections", params={"status": "applied"}).json()["items"]) == 3


def test_corrections_without_a_pair_are_reported_not_lost(env):
    mid, _ = ready_match(env)
    evs = events_of(env, mid)
    add_correction(env, mid, action="delete", target_id=eid(evs[0]))
    r2 = str(new_run(env.eng, mid, mock={"seed": 99}))  # another "model": other events
    drive(env.eng, r2)
    with psycopg.connect(env.pg("pipeline_rw"), autocommit=True) as c:
        c.execute("delete from perception.event where run_id=%s and type_code=%s", [r2, evs[0]["type_code"]])
    assert env.client.post(f"/v1/runs/{r2}/activate").json()["corrections"] == {"applied": 0, "unmatched": 1}
    item = env.client.get(f"/v1/matches/{mid}/corrections", params={"status": "unmatched"}).json()["items"][0]
    assert item["match_reason"] == "no_matching_event" and item["anchor"]["t_ms"] == evs[0]["t_ms"]


def test_parallel_run_creation_respects_the_limit(pg, env):
    from concurrent.futures import ThreadPoolExecutor

    from af_common.runs import create_run
    from tests.helpers import seed_match

    mid = seed_match(pg)

    def start(_):
        try:
            with env.eng.db.tx() as conn:
                return create_run(conn, match_id=mid, max_active=1)
        except psycopg.Error as e:
            return e.sqlstate

    with ThreadPoolExecutor(6) as ex:
        out = list(ex.map(start, range(6)))
    assert out.count("AF003") == 5


def test_expired_rows_are_cleaned_and_fresh_ones_stay(pg, env):
    mid = env.new_match_id()
    with psycopg.connect(pg(None), autocommit=True, row_factory=dict_row) as c:
        c.execute("insert into core.session (id_hash, kind, expires_at) values ('old','admin',now()-interval '3 days'),"
                  " ('fresh','admin',now()+interval '1 day')")
        c.execute("insert into core.idempotency_key (principal,key,endpoint,request_hash,status_code,response,created_at)"
                  " values ('admin','old','e','h',200,'{}',now()-interval '30 days'),('admin','fresh','e','h',200,'{}',now())")
        c.execute("insert into core.upload_session (id, match_id, s3_key, s3_upload_id, filename, size_bytes,"
                  " part_size_bytes, expires_at) values (gen_random_uuid(),%s,'k','u','f',1,1,now()-interval '1 hour')", [mid])
    with env.eng.db.tx() as conn:
        out = conn.execute("select core.cleanup_expired() as r").fetchone()["r"]
    assert out["sessions"] >= 1 and out["idempotency_keys"] >= 1 and out["upload_sessions"] >= 1
    with psycopg.connect(pg(None)) as c:
        assert {r[0] for r in c.execute("select id_hash from core.session where id_hash in ('old','fresh')")} == {"fresh"}
        assert {r[0] for r in c.execute("select key from core.idempotency_key where key in ('old','fresh')")} == {"fresh"}
        assert c.execute("select status from core.upload_session where match_id=%s", [mid]).fetchone()[0] == "aborted"


def test_agent_role_cannot_read_questions(pg, env):
    with psycopg.connect(pg("agent_ro"), autocommit=True) as c:
        for col in ("question", "answer_text", "*"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                c.execute(f"select {col} from agent.hypothesis")


def test_run_needs_recorded_consent_for_processing(pg, env):
    from af_common.runs import create_run
    from tests.helpers import seed_match

    mid = seed_match(pg, consent=False)
    with pytest.raises(psycopg.Error) as e:
        with env.eng.db.tx() as conn:
            create_run(conn, match_id=mid)
    assert e.value.sqlstate == "AF006"
    assert env.client.post(f"/v1/matches/{mid}/runs", json={}).json()["code"] == "consent_required"

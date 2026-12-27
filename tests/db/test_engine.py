"""Pipeline engine on a real DB and mock stages (no Celery, no S3)."""

import dataclasses

import psycopg
import pytest

from af_common.runs import create_run
from af_contracts import STAGES
from af_pipeline.outbox import process_outbox
from af_pipeline.stages.base import Fenced, StageResult
from af_pipeline.watchdog import sweep
from af_sports import get_sport
from af_sports import registry as sports
from tests.helpers import drive, make_engine, new_run, run_status, seed_match, stage_run_id, stage_statuses

pytestmark = pytest.mark.db


@pytest.fixture
def eng(pg, tmp_path):
    e = make_engine(pg, tmp_path)
    yield e
    e.db.close()


def q1(eng, sql, args=()):
    with eng.db.tx() as conn:
        return conn.execute(sql, list(args)).fetchone()


def qa(eng, sql, args=()):
    with eng.db.tx() as conn:
        return conn.execute(sql, list(args)).fetchall()


def test_mock_run_succeeds_and_activates(pg, eng):
    mid = seed_match(pg)
    rid = new_run(eng, mid)
    assert drive(eng, rid) == "succeeded"
    assert set(stage_statuses(eng, rid).values()) == {"succeeded"}
    assert q1(eng, "select run_id from perception.active_run where match_id=%s", [mid])["run_id"] == rid
    n_events = q1(eng, "select count(*) n from perception.event where run_id=%s", [rid])["n"]
    assert n_events >= 10
    assert q1(eng, "select count(*) n from perception.team_state where run_id=%s", [rid])["n"] == 2 * 600
    assert q1(eng, "select count(*) n from perception.track where run_id=%s", [rid])["n"] == 23
    # the event references an existing track (composite FK) and participants are recorded
    assert q1(eng, "select count(*) n from perception.event_participant p join perception.event e on e.id=p.event_id"
                   " where e.run_id=%s", [rid])["n"] > 0
    kinds = {r["kind"] for r in qa(eng, "select distinct kind from perception.run_event where run_id=%s", [rid])}
    assert {"run.created", "run.started", "stage.queued", "stage.started", "stage.finished",
            "run.finished", "run.activated"} <= kinds


def test_views_see_active_run_and_apply_corrections(pg, eng):
    mid = seed_match(pg)
    rid = new_run(eng, mid)
    drive(eng, rid)
    with psycopg.connect(pg("api_rw")) as c:
        c.execute("select set_config('app.match_ids', %s, true)", [str(mid)])
        base = c.execute("select count(*) from read.events_effective").fetchone()[0]
        ev = c.execute("select event_id, type_code, t_ms from read.events_effective order by t_ms limit 2").fetchall()
        assert base == q1(eng, "select count(*) n from perception.event where run_id=%s", [rid])["n"]
        # delete, edit, add
        c.execute("insert into core.correction (match_id, run_id, target_kind, target_id, action, payload)"
                  " values (%s,%s,'event',%s,'delete','{}')", [mid, rid, ev[0][0]])
        c.execute("insert into core.correction (match_id, run_id, target_kind, target_id, action, payload)"
                  " values (%s,%s,'event',%s,'edit','{\"t_ms\": 4242}')", [mid, rid, ev[1][0]])
        c.execute("insert into core.correction (match_id, run_id, target_kind, action, payload)"
                  " values (%s,%s,'event','add','{\"type_code\":\"shot\",\"t_ms\":5,\"team_side\":\"A\",\"x_cm\":100,\"y_cm\":100}')",
                  [mid, rid])
        assert c.execute("select count(*) from read.events_effective").fetchone()[0] == base  # -1 +1
        assert c.execute("select count(*) from read.events_effective where event_id=%s", [ev[0][0]]).fetchone()[0] == 0
        edited = c.execute("select t_ms, confidence, source, is_corrected from read.events_effective"
                           " where event_id=%s", [ev[1][0]]).fetchone()
        assert edited == (4242, 1.0, "manual", True)
        added = c.execute("select event_ref, source, confidence from read.events_effective where t_ms=5").fetchone()
        assert added[0].startswith("c:") and added[1:] == ("manual", 1.0)
        # reverting an edit restores the original event
        c.execute("update core.correction set reverted_at=now() where target_id=%s and action='delete'", [ev[0][0]])
        assert c.execute("select count(*) from read.events_effective where event_id=%s", [ev[0][0]]).fetchone()[0] == 1
        # an unmatched edit is not applied
        c.execute("update core.correction set match_status='unmatched' where action='add'")
        assert c.execute("select count(*) from read.events_effective where t_ms=5").fetchone()[0] == 0


def test_attack_direction_normalization(pg, eng):
    mid = seed_match(pg)
    rid = new_run(eng, mid)
    drive(eng, rid)
    with psycopg.connect(pg("api_rw")) as c:
        c.execute("select set_config('app.match_ids', %s, true)", [str(mid)])
        rows = c.execute("select team_side, period_no, x_cm, x_att_cm from read.events_effective"
                         " where x_cm is not null limit 200").fetchall()
        periods = {r[0]: r[1] for r in c.execute("select period_no, side_a_attacks from read.periods_effective")}
        for side, period, x, xa in rows:
            a_right = periods[period] == "+x"
            same = (side == "A") == a_right
            assert xa == (x if same else 10500 - x)


def test_second_run_is_served_from_cache_and_not_activated(pg, eng):
    mid = seed_match(pg)
    r1 = new_run(eng, mid)
    drive(eng, r1)
    r2 = new_run(eng, mid)
    assert drive(eng, r2) == "succeeded"
    with eng.db.tx() as conn:
        rows = conn.execute("select stage, reused_from is not null as cached, output_hash from perception.stage_run"
                            " where run_id=%s", [r2]).fetchall()
        h1 = {r["stage"]: r["output_hash"] for r in conn.execute(
            "select stage, output_hash from perception.stage_run where run_id=%s", [r1])}
    assert all(r["cached"] for r in rows) and all(r["output_hash"] == h1[r["stage"]] for r in rows)
    # DB records are rebuilt from artifacts
    n1 = q1(eng, "select count(*) n from perception.event where run_id=%s", [r1])["n"]
    assert q1(eng, "select count(*) n from perception.event where run_id=%s", [r2])["n"] == n1
    assert q1(eng, "select count(*) n from perception.stage_chunk c join perception.stage_run s on s.id=c.stage_run_id"
                   " where s.run_id=%s", [r2])["n"] > 0
    # the first run stays active; the second one is activated manually
    assert q1(eng, "select run_id from perception.active_run where match_id=%s", [mid])["run_id"] == r1
    with psycopg.connect(pg("api_rw"), autocommit=True) as c:
        c.execute("select perception.activate_run(%s,%s,'manual')", [mid, r2])
    assert q1(eng, "select run_id from perception.active_run where match_id=%s", [mid])["run_id"] == r2


def test_changing_relevant_config_recomputes_only_affected_stages(pg, eng):
    mid = seed_match(pg)
    r1 = new_run(eng, mid)
    drive(eng, r1)
    r2 = new_run(eng, mid, chunk_ms=60_000)
    assert drive(eng, r2) == "succeeded"
    cached = {r["stage"]: r["c"] for r in qa(
        eng, "select stage, reused_from is not null as c from perception.stage_run where run_id=%s", [r2])}
    assert cached["probe"] and cached["proxy"] and cached["calibrate"]
    assert not cached["detect"]  # chunk_ms changed
    assert not cached["track"]  # new detect hash, recompute downstream


def test_calibration_waits_while_detect_proceeds_then_resumes(pg, eng):
    mid = seed_match(pg)
    rid = new_run(eng, mid, mock={"calibration": "needs_input"})
    assert drive(eng, rid) == "waiting_for_input"
    st = stage_statuses(eng, rid)
    assert st["calibrate"] == "waiting_for_input"
    assert st["detect"] == st["track"] == st["teams"] == st["proxy"] == "succeeded"
    assert st["game_state"] == "pending"
    assert q1(eng, "select kind from perception.run_event where run_id=%s and kind='run.needs_input'", [rid])
    with psycopg.connect(pg("api_rw"), autocommit=True) as c:
        c.execute("insert into core.manual_calibration (match_id, t_ms, points) values (%s,1000,'[]')", [mid])
        assert c.execute("select perception.provide_input(%s,'calibrate')", [rid]).fetchone()[0] is True
        assert c.execute("select perception.provide_input(%s,'calibrate')", [rid]).fetchone()[0] is False
    assert drive(eng, rid) == "succeeded"
    assert q1(eng, "select source from perception.calibration_segment where run_id=%s", [rid])["source"] == "manual"
    assert q1(eng, "select jsonb_array_length(warnings) n from perception.run where id=%s", [rid])["n"] == 1


def test_retry_then_success_counts_failure(pg, eng):
    mid = seed_match(pg)
    rid = new_run(eng, mid, mock={"fail": {"stage": "proxy", "times": 1}})
    assert drive(eng, rid) == "succeeded"
    r = q1(eng, "select attempt, failures from perception.stage_run where run_id=%s and stage='proxy'", [rid])
    assert (r["attempt"], r["failures"]) == (2, 1)
    assert q1(eng, "select count(*) n from perception.run_event where run_id=%s and kind='stage.retry'", [rid])["n"] == 1


def test_permanent_failure_after_max_attempts_fails_run_and_cancels_rest(pg, eng):
    mid = seed_match(pg)
    rid = new_run(eng, mid, mock={"fail": {"stage": "proxy", "times": 99}})
    assert drive(eng, rid) == "failed"
    st = stage_statuses(eng, rid)
    assert st["proxy"] == "failed" and st["finalize"] == "canceled"
    assert q1(eng, "select failures from perception.stage_run where run_id=%s and stage='proxy'", [rid])["failures"] == 3
    assert q1(eng, "select 1 as x from perception.active_run where match_id=%s", [mid]) is None


def test_killed_worker_is_requeued_and_zombie_cannot_commit(pg, eng):
    mid = seed_match(pg)
    rid = new_run(eng, mid)
    eng.disp.tick()
    sr_id = stage_run_id(eng, rid, "probe")
    claimed = eng.runner._claim(str(sr_id))
    sr, attempt = claimed
    assert attempt == 1 and stage_statuses(eng, rid)["probe"] == "running"
    # the worker "died": its heartbeat is stale
    with eng.db.tx() as conn:
        conn.execute("update perception.stage_run set heartbeat_at = now() - interval '1 hour' where id=%s", [sr_id])
    assert sweep(eng.db, eng.settings)["requeued_running"] == 1
    assert stage_statuses(eng, rid)["probe"] == "pending"
    assert drive(eng, rid) == "succeeded"  # the new worker finished the job
    assert q1(eng, "select attempt from perception.stage_run where id=%s", [sr_id])["attempt"] == 2
    # the zombie wakes up and tries to commit the result of its stale attempt
    from types import SimpleNamespace
    ctx = SimpleNamespace(run={"id": rid}, match={})
    with pytest.raises(Fenced):
        eng.runner._finish(sr, 1, eng.runner.impls["probe"], ctx, StageResult(files={"probe.json": b"{}"}))
    assert q1(eng, "select count(*) n from perception.run_event where run_id=%s and kind='stage.finished'"
                   " and stage='probe'", [rid])["n"] == 1  # no double success


def test_a_new_plugin_version_repeats_only_the_stages_that_use_the_plugin(pg, eng, monkeypatch):
    football, volleyball = seed_match(pg), seed_match(pg, sport="volleyball")
    for mid in (football, volleyball):
        assert drive(eng, new_run(eng, mid)) == "succeeded"
    monkeypatch.setitem(sports._SPORTS, "football", dataclasses.replace(get_sport("football"), version="next"))

    def computed(mid):
        rid = new_run(eng, mid)
        assert drive(eng, rid) == "succeeded"
        with eng.db.tx() as conn:
            return {r["stage"] for r in conn.execute(
                "select stage from perception.stage_run where run_id=%s and reused_from is null", [rid])}

    assert computed(football) == {"game_state", "events", "metrics"}  # the same output, so later stages stay cached
    assert computed(volleyball) == set()  # another sport did not change


def test_lost_queue_message_is_recovered(pg, eng):
    mid = seed_match(pg)
    rid = new_run(eng, mid)
    eng.disp.tick()  # stage is queued, message is "lost"
    assert stage_statuses(eng, rid)["probe"] == "queued"
    with eng.db.tx() as conn:
        conn.execute("update perception.stage_run set queued_at = now() - interval '1 hour' where run_id=%s", [rid])
    assert sweep(eng.db, eng.settings)["requeued_queued"] >= 1
    assert drive(eng, rid) == "succeeded"


def test_duplicate_message_is_harmless(pg, eng):
    mid = seed_match(pg)
    rid = new_run(eng, mid)
    eng.disp.tick()
    sr_id = stage_run_id(eng, rid, "probe")
    assert eng.runner.run_stage(sr_id) == "succeeded"
    assert eng.runner.run_stage(sr_id) == "skipped"


def test_cancel_run_fences_running_stage(pg, eng):
    mid = seed_match(pg)
    rid = new_run(eng, mid)
    eng.disp.tick()
    sr_id = stage_run_id(eng, rid, "probe")
    sr, attempt = eng.runner._claim(sr_id)
    with psycopg.connect(pg("api_rw"), autocommit=True) as c:
        assert c.execute("select perception.cancel_run(%s)", [rid]).fetchone()[0] is True
    from types import SimpleNamespace
    with pytest.raises(Fenced):
        eng.runner._finish(sr, attempt, eng.runner.impls["probe"], SimpleNamespace(run={"id": rid}, match={}),
                           StageResult(files={"probe.json": b"{}"}))
    assert run_status(eng, rid) == "canceled"


def test_create_run_gate_errors(pg, eng):
    no_video = seed_match(pg, ready_video=False)
    with pytest.raises(psycopg.Error) as e:
        with eng.db.tx() as conn:
            create_run(conn, match_id=no_video)
    assert e.value.sqlstate == "AF002"
    mid = seed_match(pg)
    for _ in range(3):
        new_run(eng, mid)
    with pytest.raises(psycopg.Error) as e:
        new_run(eng, mid)
    assert e.value.sqlstate == "AF003"


def test_delete_match_cascades_and_files_are_cleaned_via_outbox(pg, eng):
    mid = seed_match(pg)
    rid = new_run(eng, mid)
    drive(eng, rid)
    assert eng.store.list(f"runs/{rid}/")
    with psycopg.connect(pg("api_rw"), autocommit=True) as c:
        c.execute("select core.delete_match(%s,'test')", [mid])
    for t, col in (("core.match", "id"), ("perception.run", "match_id"), ("perception.event", "match_id"),
                   ("core.video_asset", "match_id"), ("perception.stage_run", "run_id")):
        val = rid if col == "run_id" else mid
        assert q1(eng, f"select count(*) n from {t} where {col}=%s", [val])["n"] == 0, t
    assert process_outbox(eng.db, [eng.store]) >= 1
    assert eng.store.list(f"runs/{rid}/") == []
    assert q1(eng, "select status from core.deletion_outbox where match_id=%s", [mid])["status"] == "done"


def test_run_status_view(pg, eng):
    mid = seed_match(pg)
    with psycopg.connect(pg("api_rw")) as c:
        c.execute("select set_config('app.match_ids','*',true)")
        assert c.execute("select status from read.match_status where match_id=%s", [mid]).fetchone()[0] == "ready_to_process"
    rid = new_run(eng, mid)
    with psycopg.connect(pg("api_rw")) as c:
        c.execute("select set_config('app.match_ids','*',true)")
        assert c.execute("select status from read.match_status where match_id=%s", [mid]).fetchone()[0] == "processing"
    drive(eng, rid)
    with psycopg.connect(pg("api_rw")) as c:
        c.execute("select set_config('app.match_ids','*',true)")
        assert c.execute("select status from read.match_status where match_id=%s", [mid]).fetchone()[0] == "ready"
    assert len(STAGES) == 12


def test_scheduler_gauges_reflect_database_state(pg, eng):
    from af_pipeline import metrics

    mid = seed_match(pg)
    rid = new_run(eng, mid)
    drive(eng, rid)
    metrics.refresh_gauges(eng.db)
    from prometheus_client import REGISTRY

    assert REGISTRY.get_sample_value("af_stage_runs", {"stage": "finalize", "status": "succeeded"}) >= 1
    assert REGISTRY.get_sample_value("af_runs", {"status": "succeeded"}) >= 1

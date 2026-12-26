"""What the engine does when something goes wrong: retries, timeouts, lost messages, dead siblings, bad rows."""

import json
import threading
import time

import psycopg
import pytest
from botocore.exceptions import EndpointConnectionError

from af_pipeline import scheduler
from af_pipeline.outbox import process_outbox
from af_pipeline.stages.base import StageResult
from af_pipeline.validate import MockProber, ProbeUnavailable, validate_asset
from af_pipeline.watchdog import sweep
from tests.helpers import drive, make_engine, new_run, run_status, seed_match, stage_run_id, stage_statuses

pytestmark = pytest.mark.db


@pytest.fixture
def make(pg, tmp_path):
    engines = []

    with psycopg.connect(pg(None), autocommit=True) as c:  # active runs of earlier tests share the queues
        c.execute("select perception.cancel_run(id) from perception.run"
                  " where status in ('pending','running','waiting_for_input')")
        c.execute("update perception.stage_run set queued_at=queued_at - interval '1 day',"
                  " attempt_started_at=attempt_started_at - interval '1 day'")

    def _make(**kw):
        engines.append(make_engine(pg, tmp_path, **kw))
        return engines[-1]

    yield _make
    for e in engines:
        e.close()


def rows(eng, sql, *args):
    with eng.db.tx() as conn:
        cur = conn.execute(sql, list(args))
        return cur.fetchall() if cur.description else []


def kinds(eng, rid):
    return [r["kind"] for r in rows(eng, "select kind from perception.run_event where run_id=%s order by id", rid)]


def advance_to(eng, rid, *stages):
    """Finish everything the listed stages depend on and leave them queued."""
    for _ in range(30):
        eng.queued.clear()
        eng.disp.tick()
        st = stage_statuses(eng, rid)
        if all(st[s] == "queued" for s in stages):
            return
        for s, v in st.items():
            if v == "queued" and s not in stages:
                eng.runner.run_stage(stage_run_id(eng, rid, s))
    raise AssertionError(stage_statuses(eng, rid))


# ------------------------------------------------------------------ retries
def test_retry_waits_longer_after_every_failure(pg, make):
    eng = make(stage_retry_base_seconds=30)
    rid = new_run(eng, seed_match(pg), mock={"fail": {"stage": "probe", "times": 2}})
    sr = stage_run_id(eng, rid, "probe")
    delays = []
    for _ in range(2):
        eng.disp.tick()
        assert eng.runner.run_stage(sr) == "retry"
        delays.append(rows(eng, "select extract(epoch from retry_at - now()) as s from perception.stage_run"
                                " where id=%s", sr)[0]["s"])
        eng.disp.tick()
        assert stage_statuses(eng, rid)["probe"] == "pending"  # not scheduled before its time
        rows(eng, "update perception.stage_run set retry_at=now() where id=%s returning id", sr)
    assert 25 < delays[0] <= 30 and 100 < delays[1] <= 120
    assert drive(eng, rid) == "succeeded"


def test_failure_is_logged_with_place_and_reason(pg, make, caplog):
    eng = make()
    rid = new_run(eng, seed_match(pg), mock={"fail": {"stage": "probe", "times": 1}})
    eng.disp.tick()
    eng.runner.run_stage(stage_run_id(eng, rid, "probe"))
    rec = next(r for r in caplog.records if r.name == "af.runner" and r.exc_info)
    assert "will be retried" in rec.getMessage() and rec.attempt == 1
    err = rows(eng, "select error from perception.stage_run where run_id=%s and stage='probe'", rid)[0]["error"]
    assert err["type"] == "RuntimeError" and "injected failure" in err["message"] and "in maybe_fail" in err["where"]


# ------------------------------------------------------------------ failed run stops its other branches
def test_running_sibling_is_stopped_when_the_run_fails(pg, make):
    eng = make()
    rid = new_run(eng, seed_match(pg), mock={"fail": {"stage": "proxy", "times": 99}})
    advance_to(eng, rid, "detect", "proxy")
    entered, seen = threading.Event(), []

    def slow(ctx):
        entered.set()
        for _ in range(100):
            time.sleep(0.05)
            ctx.check_cancelled()
        return StageResult(files={"chunk_0000.json": b"{}"})

    detect = eng.runner.impls["detect"]
    detect.execute = slow
    t = threading.Thread(target=lambda: seen.append(eng.runner.run_stage(stage_run_id(eng, rid, "detect"))))
    t.start()
    assert entered.wait(5)
    for _ in range(3):
        eng.runner.run_stage(stage_run_id(eng, rid, "proxy"))
        eng.disp.tick()
    assert run_status(eng, rid) == "failed"
    t.join(timeout=5)
    assert seen == ["fenced"]
    assert stage_statuses(eng, rid)["detect"] == "canceled"
    rows(eng, "update perception.stage_run set heartbeat_at=now()-interval '1 hour' where run_id=%s returning id", rid)
    sweep(eng.db, eng.settings)
    assert "pending" not in stage_statuses(eng, rid).values()


# ------------------------------------------------------------------ timeouts
def test_stage_over_its_time_limit_is_stopped_and_retried(pg, make):
    eng = make(stage_timeout_seconds=0.5)
    rid = new_run(eng, seed_match(pg))
    eng.disp.tick()

    def endless(ctx):
        while True:
            time.sleep(0.05)
            ctx.check_cancelled()

    probe = eng.runner.impls["probe"]
    probe.execute = endless
    assert eng.runner.run_stage(stage_run_id(eng, rid, "probe")) == "retry"
    err = rows(eng, "select error from perception.stage_run where run_id=%s and stage='probe'", rid)[0]["error"]
    assert err["type"] == "StageTimeout"
    del probe.execute
    assert drive(eng, rid) == "succeeded"


def test_watchdog_takes_a_hung_stage_even_if_its_heartbeat_is_alive(pg, make):
    eng = make(stage_timeout_seconds=10)
    rid = new_run(eng, seed_match(pg))
    eng.disp.tick()
    sr = stage_run_id(eng, rid, "probe")
    eng.runner._claim(sr)
    rows(eng, "update perception.stage_run set heartbeat_at=now(), attempt_started_at=now()-interval '1 hour'"
              " where id=%s returning id", sr)
    assert sweep(eng.db, eng.settings)["requeued_running"] == 1
    assert rows(eng, "select error from perception.stage_run where id=%s", sr)[0]["error"]["type"] == "StageTimeout"


# ------------------------------------------------------------------ queue messages
def age_queue(eng, sr, seconds):
    rows(eng, "update perception.stage_run set queued_at = now() - make_interval(secs => %s) where id=%s returning id",
         seconds, sr)


def test_stage_waiting_behind_a_busy_worker_is_not_requeued(pg, make):
    eng = make()
    r1, r2 = new_run(eng, seed_match(pg)), new_run(eng, seed_match(pg))
    eng.disp.tick()
    eng.runner._claim(stage_run_id(eng, r1, "probe"))  # the only cpu worker is busy with another match
    age_queue(eng, stage_run_id(eng, r1, "probe"), 120)
    age_queue(eng, stage_run_id(eng, r2, "probe"), 60)
    sweep(eng.db, eng.settings)
    assert stage_statuses(eng, r2)["probe"] == "queued"


def test_overtaken_message_is_lost_and_sent_again(pg, make):
    eng = make()
    r1, r2 = new_run(eng, seed_match(pg)), new_run(eng, seed_match(pg))
    eng.disp.tick()
    lost = stage_run_id(eng, r2, "probe")
    age_queue(eng, lost, 60)
    eng.runner._claim(stage_run_id(eng, r1, "probe"))  # queued later, but already taken: the older message is gone
    assert sweep(eng.db, eng.settings)["requeued_queued"] == 1
    assert stage_statuses(eng, r2)["probe"] == "pending"


def test_messages_do_not_pile_up_while_no_worker_is_alive(pg, make):
    eng = make()
    rid = new_run(eng, seed_match(pg))
    sr = stage_run_id(eng, rid, "probe")
    sent = 0
    for _ in range(6):
        eng.queued.clear()
        eng.disp.tick()
        sent += sum(str(i) == sr for i, _ in eng.queued)
        age_queue(eng, sr, 3)  # a bit more than two timeouts between the passes
        sweep(eng.db, eng.settings)
    assert sent == 3  # after 1 s, 2 s; the next one only after 4 s


def test_broker_failure_returns_the_stage_and_is_logged_once(pg, make, caplog):
    eng = make()
    rid = new_run(eng, seed_match(pg))
    new_run(eng, seed_match(pg))

    def down(*_):
        raise ConnectionError("broker is down")

    eng.disp.enqueue = down
    eng.disp.tick()
    assert stage_statuses(eng, rid)["probe"] == "pending"
    assert sum("broker" in r.getMessage() for r in caplog.records if r.name == "af.dispatcher") == 1


# ------------------------------------------------------------------ one bad run or job does not stop the others
def test_run_with_a_broken_config_fails_alone(pg, make):
    eng = make()
    bad, good = new_run(eng, seed_match(pg)), new_run(eng, seed_match(pg))
    rows(eng, "update perception.run set config='{\"mock\": 1}' where id=%s returning id", bad)
    eng.disp.tick()
    assert stage_statuses(eng, good)["probe"] == "queued"
    for _ in range(6):
        eng.disp.tick()
    assert run_status(eng, bad) == "failed"
    ev = rows(eng, "select payload from perception.run_event where run_id=%s and kind='run.failed'", bad)[0]
    assert ev["payload"]["error"]["type"] and ev["payload"]["error"]["message"]


def test_scheduler_jobs_are_independent_and_back_off(caplog):
    now, ran = [0.0], []

    def broken():
        ran.append("broken")
        raise RuntimeError("no luck")

    loop = scheduler.Loop([scheduler.Job("broken", 1, broken), scheduler.Job("fine", 1, lambda: ran.append("fine"))],
                          clock=lambda: now[0])
    for _ in range(20):
        loop.step()
        now[0] += 1
    assert ran.count("fine") == 20 and 3 <= ran.count("broken") <= 6
    recs = [r for r in caplog.records if r.name == "af.scheduler" and r.exc_info]
    assert len(recs) == ran.count("broken") and "broken" in recs[0].getMessage()


# ------------------------------------------------------------------ cache and checkpoints
def test_warnings_survive_a_cache_hit(pg, make):
    eng = make()
    mid = seed_match(pg)
    with psycopg.connect(pg("api_rw"), autocommit=True) as c:
        c.execute("insert into core.manual_calibration (match_id, t_ms, points) values (%s,1000,'[]')", [mid])
    r1 = new_run(eng, mid)
    drive(eng, r1)
    r2 = new_run(eng, mid)
    drive(eng, r2)
    w = {r["id"]: r["warnings"] for r in rows(eng, "select id, warnings from perception.run where match_id=%s", mid)}
    assert w[r1] == w[r2] != []
    assert "run.warning" in kinds(eng, r2)


def test_cache_files_are_read_outside_the_run_transaction(pg, make):
    eng = make()
    mid = seed_match(pg)
    drive(eng, new_run(eng, mid))
    r2 = new_run(eng, mid)
    original, blocked = eng.store.get, []

    def get(key):
        with psycopg.connect(pg("pipeline_rw")) as c:  # the run row must be free while files are being read
            if not c.execute("select 1 from perception.run where id=%s for update skip locked", [r2]).fetchone():
                blocked.append(key)
        return original(key)

    eng.store.get = get
    assert drive(eng, r2) == "succeeded"
    assert blocked == []


def test_detect_continues_from_finished_chunks_after_a_failure(pg, make, monkeypatch):
    eng = make()
    rid = new_run(eng, seed_match(pg))
    advance_to(eng, rid, "detect")
    detect = eng.runner.impls["detect"]
    original, computed = detect.compute_chunk, []

    def flaky(ctx, i, *a):
        if i == 3 and computed.count(3) == 0:
            computed.append(3)
            raise RuntimeError("gpu fell off")
        computed.append(i)
        return original(ctx, i, *a)

    monkeypatch.setattr(detect, "compute_chunk", flaky)
    sr = stage_run_id(eng, rid, "detect")
    assert eng.runner.run_stage(sr) == "retry"
    eng.disp.tick()
    assert eng.runner.run_stage(sr) == "succeeded"
    assert computed == [0, 1, 2, 3, 3, 4]


def test_needs_input_is_announced_while_other_branches_still_work(pg, make):
    eng = make()
    mid = seed_match(pg)
    rid = new_run(eng, mid, mock={"calibration": "needs_input"})
    advance_to(eng, rid, "calibrate", "detect")
    eng.runner._claim(stage_run_id(eng, rid, "detect"))
    eng.runner.run_stage(stage_run_id(eng, rid, "calibrate"))
    eng.disp.tick()
    assert kinds(eng, rid).count("run.needs_input") == 1 and run_status(eng, rid) == "running"
    with psycopg.connect(pg("api_rw")) as c:
        c.execute("select set_config('app.match_ids','*',true)")
        assert c.execute("select status from read.match_status where match_id=%s", [mid]).fetchone()[0] == "needs_input"


def test_events_of_a_run_are_committed_in_id_order(pg, make):
    eng = make()
    rid = new_run(eng, seed_match(pg))
    from af_pipeline.events import emit

    done = []
    with psycopg.connect(pg("pipeline_rw")) as first:
        emit(first, rid, "stage.progress", "detect", {"n": 1})  # not committed yet

        def second():
            with psycopg.connect(pg("pipeline_rw")) as c:
                emit(c, rid, "stage.progress", "proxy", {"n": 2})
            done.append(1)

        t = threading.Thread(target=second)
        t.start()
        time.sleep(0.3)
        assert not done  # the later id waits: a reader can never see it before the earlier one
        first.commit()
        t.join(5)
    assert done


# ------------------------------------------------------------------ validation of the video
class Broken:
    def __init__(self, exc):
        self.exc = exc

    def probe(self, asset):
        raise self.exc


def new_asset(pg, mid):
    with psycopg.connect(pg("api_rw"), autocommit=True) as c:
        return str(c.execute("insert into core.video_asset (id, match_id, s3_key, size_bytes, status) values"
                             " (gen_random_uuid(),%s,'k',1000,'validating') returning id", [mid]).fetchone()[0])


def test_storage_outage_does_not_reject_the_video(pg, make, caplog):
    eng = make()
    aid = new_asset(pg, seed_match(pg, ready_video=False))
    for _ in range(8):
        assert validate_asset(eng.db, eng.settings, Broken(ProbeUnavailable("storage is down")), aid) == "retry"
    assert any("storage is down" in str(r.exc_info[1]) for r in caplog.records if r.exc_info)
    assert validate_asset(eng.db, eng.settings, MockProber(), aid) == "ready"


def test_video_that_always_times_out_is_rejected_after_three_attempts(pg, make):
    import subprocess

    eng = make()
    aid = new_asset(pg, seed_match(pg, ready_video=False))
    out = [validate_asset(eng.db, eng.settings, Broken(subprocess.TimeoutExpired("ffprobe", 60)), aid) for _ in range(3)]
    assert out == ["retry", "retry", "rejected"]


def test_video_without_processing_consent_is_ready_but_not_processed(pg, make):
    eng = make()
    mid = seed_match(pg, ready_video=False, consent=False)
    aid = new_asset(pg, mid)
    assert validate_asset(eng.db, eng.settings, MockProber(), aid) == "ready"
    assert rows(eng, "select 1 from perception.run where match_id=%s", mid) == []


# ------------------------------------------------------------------ deleted matches
def test_files_written_after_a_deletion_are_removed_too(pg, make):
    eng = make()
    mid = seed_match(pg)
    rid = new_run(eng, mid)
    drive(eng, rid)
    with psycopg.connect(pg("api_rw"), autocommit=True) as c:
        c.execute("select core.delete_match(%s,'test')", [mid])
    process_outbox(eng.db, [eng.store])
    eng.store.put(f"runs/{rid}/detect/a1/late.json", b"{}")  # a worker that had not noticed the deletion
    process_outbox(eng.db, [eng.store])
    assert eng.store.list(f"runs/{rid}/")  # too early for the second look
    rows(eng, "update core.deletion_outbox set recheck_at=now() where match_id=%s returning id", mid)
    process_outbox(eng.db, [eng.store])
    assert eng.store.list(f"runs/{rid}/") == []


def test_deletion_survives_a_long_storage_outage(pg, make):
    eng = make()
    mid = seed_match(pg)
    with psycopg.connect(pg("api_rw"), autocommit=True) as c:
        c.execute("select core.delete_match(%s,'test')", [mid])

    class Down:
        def delete_prefix(self, prefix):
            raise ConnectionError("storage is down")

    for _ in range(20):
        process_outbox(eng.db, [Down()])
    it = rows(eng, "select status, attempts, recheck_at > now() as later from core.deletion_outbox where match_id=%s", mid)[0]
    assert it == {"status": "pending", "attempts": 1, "later": True}


def test_run_event_payloads_are_json(pg, make):
    eng = make()
    rid = new_run(eng, seed_match(pg), mock={"fail": {"stage": "probe", "times": 1}})
    drive(eng, rid)
    p = rows(eng, "select payload from perception.run_event where run_id=%s and kind='stage.retry'", rid)[0]["payload"]
    assert json.dumps(p) and p["attempt"] == 1 and p["error"]["type"] == "RuntimeError" and "where" not in p["error"]


def test_large_files_go_through_the_disk(pg, make):
    """A stage may return a path: the file is stored and hashed like bytes, and the working directory is removed."""
    eng = make()
    rid = new_run(eng, seed_match(pg))
    advance_to(eng, rid, "proxy")
    seen = {}

    def execute(ctx):
        src = ctx.fetch("probe", "probe.json")
        big = ctx.workdir / "proxy.mp4"
        big.write_bytes(src.read_bytes() * 1000)
        seen["dir"], seen["data"] = ctx.workdir, big.read_bytes()
        return StageResult(files={"proxy.mp4": big, "timebase.json": b"{}"})

    eng.runner.impls["proxy"].execute = execute
    assert eng.runner.run_stage(stage_run_id(eng, rid, "proxy")) == "succeeded"
    assert eng.store.get(f"runs/{rid}/proxy/a1/proxy.mp4") == seen["data"]
    assert not seen["dir"].exists()


def test_a_storage_outage_does_not_flood_the_log(pg, make, caplog):
    eng = make()
    mid = seed_match(pg)
    assert drive(eng, new_run(eng, mid)) == "succeeded"
    rid = new_run(eng, mid)  # its first stages are cache hits, so the dispatcher reads the storage

    def away(key):
        raise EndpointConnectionError(endpoint_url="http://minio:9000")

    exists, eng.disp.store.exists = eng.disp.store.exists, away
    caplog.clear()
    for _ in range(20):
        eng.disp.tick()
    lines = [r for r in caplog.records if "not advanced" in r.getMessage()]
    assert 1 <= len(lines) <= 6 and all(r.exc_info for r in lines)  # 1st, 2nd, 4th, 8th, 16th time
    assert "16" in lines[-1].getMessage()
    eng.disp.store.exists = exists
    assert drive(eng, rid) == "succeeded"
    assert any("advanced again" in r.getMessage() for r in caplog.records)

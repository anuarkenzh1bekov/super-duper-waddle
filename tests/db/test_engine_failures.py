"""What the engine does when something goes wrong: retries, timeouts, lost messages, dead siblings, bad rows."""

import json
import logging
import threading
import time

import psycopg
import pytest
from botocore.exceptions import EndpointConnectionError

from af_common.db import connect
from af_contracts import RejectCode
from af_pipeline import scheduler
from af_pipeline.outbox import process_outbox
from af_pipeline.stages.base import StageResult, UnusableVideo
from af_pipeline.validate import MockProber, ProbeStopped, ProbeUnavailable, validate_asset
from tests.helpers import drive, make_engine, new_run, run_status, seed_match, stage_run_id, stage_statuses, sweep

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


def test_stage_waiting_behind_a_busy_worker_gets_its_message_again(pg, make):
    eng = make()
    r1, r2 = new_run(eng, seed_match(pg)), new_run(eng, seed_match(pg))
    eng.disp.tick()
    eng.runner._claim(stage_run_id(eng, r1, "probe"))  # the only cpu worker is busy with another match
    age_queue(eng, stage_run_id(eng, r1, "probe"), 120)
    age_queue(eng, stage_run_id(eng, r2, "probe"), 60)
    sweep(eng.db, eng.settings)
    assert stage_statuses(eng, r2)["probe"] == "pending"  # the message is sent again: the queue is busy, not dead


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


def test_failures_in_a_row_of_a_scheduler_job_are_a_metric():
    from af_pipeline import metrics
    from af_pipeline.scheduler import Job, Loop

    now, broken = [0.0], [True]

    def hourly():
        if broken[0]:
            raise RuntimeError("x")

    loop, gauge = Loop([Job("hourly", 3600, hourly)], clock=lambda: now[0]), metrics.JOB_FAILURES.labels("hourly")
    for n in (1, 2):
        loop.step()
        assert gauge._value.get() == n
        now[0] += 3601
    broken[0] = False
    loop.step()
    assert gauge._value.get() == 0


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
    with connect(pg("pipeline_rw")) as first:
        emit(first, rid, "stage.progress", "detect", {"n": 1})  # not committed yet

        def second():
            with connect(pg("pipeline_rw")) as c:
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
    eng = make()
    aid = new_asset(pg, seed_match(pg, ready_video=False))
    out = [validate_asset(eng.db, eng.settings, Broken(ProbeStopped("no answer in 60 s")), aid) for _ in range(3)]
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


def test_files_are_removed_without_a_lock_and_an_abandoned_item_is_taken_over(pg, make):
    eng = make()
    mid = seed_match(pg)
    with psycopg.connect(pg("api_rw"), autocommit=True) as c:
        c.execute("select core.delete_match(%s,'test')", [mid])
    seen = []

    class Slow:
        def delete_prefix(self, prefix):
            if not seen:  # another process looks at the queue while the files are being removed
                seen.append(process_outbox(eng.db, [eng.store]))
                with psycopg.connect(pg(None), autocommit=True) as c:
                    c.execute("set lock_timeout = '1s'")  # the row is not locked either
                    c.execute("update core.deletion_outbox set leased_until = now() where match_id=%s", [mid])
                seen.append(process_outbox(eng.db, [eng.store]))  # the lease is over: now it is taken
            return 0

    assert process_outbox(eng.db, [Slow()]) == 0  # the result of the first one does not count any more
    assert seen == [0, 1]
    it = rows(eng, "select status, attempts, lease_id, leased_until from core.deletion_outbox where match_id=%s", mid)[0]
    assert it == {"status": "done", "attempts": 1, "lease_id": None, "leased_until": None}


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
    caplog.set_level(logging.INFO)  # "advanced again" is an INFO line; another test may have set the level, or not
    eng = make()
    mid = seed_match(pg)
    assert drive(eng, new_run(eng, mid)) == "succeeded"
    rid = new_run(eng, mid)  # its first stages are cache hits, so the dispatcher reads the storage

    def away(key):
        raise EndpointConnectionError(endpoint_url="http://minio:9000")

    listing, eng.disp.store.list = eng.disp.store.list, away  # the cache check lists the files of a hit now
    caplog.clear()
    for _ in range(20):
        eng.disp.tick()
    lines = [r for r in caplog.records if "not advanced" in r.getMessage() or "cannot be prepared" in r.getMessage()]
    assert 1 <= len(lines) <= 6 and all(r.exc_info for r in lines)  # 1st, 2nd, 4th, 8th, 16th time
    # the stage waits between its tries: a few lines, not one per tick
    eng.disp.store.list = listing
    rows(eng, "update perception.stage_run set retry_at=null where run_id=%s", rid)  # do not wait for the pause
    assert drive(eng, rid) == "succeeded"


def test_a_cached_stage_with_a_lost_file_is_computed_again(pg, make):
    """Before: the hit was taken, reading the lost file failed like an outage and was retried for ever."""
    eng = make()
    mid = seed_match(pg)
    r1 = new_run(eng, mid)
    assert drive(eng, r1) == "succeeded"
    with eng.db.tx() as conn:
        prefix = conn.execute("select artifact_prefix from perception.stage_run where run_id=%s and stage='detect'",
                              [r1]).fetchone()["artifact_prefix"]
    lost = [k for k in eng.store.list(prefix) if k.rsplit("/", 1)[-1] not in ("manifest.json", "_SUCCESS")][0]
    (eng.store.root / lost).unlink()
    r2 = new_run(eng, mid)
    assert drive(eng, r2, max_rounds=30) == "succeeded"
    assert stage_statuses(eng, r2)["detect"] == "succeeded"


def test_a_query_that_is_always_too_slow_fails_its_stage(pg, make, monkeypatch):
    """statement_timeout is an OperationalError: before, the stage was retried for ever and the run never ended."""
    from af_pipeline import dispatcher, outage

    eng = make()
    monkeypatch.setattr(outage, "MIN_TRIES", 3)
    monkeypatch.setattr(outage, "LIMIT_SECONDS", 0.0)
    monkeypatch.setattr(dispatcher, "BROKER_RETRY_SECONDS", 0)

    def too_slow(self, conn, sr, key, dep_hashes, to_enqueue):
        raise psycopg.errors.QueryCanceled("canceling statement due to statement timeout")

    monkeypatch.setattr(dispatcher.Dispatcher, "_queue", too_slow)
    rid = new_run(eng, seed_match(pg))
    for _ in range(10):
        eng.disp.tick()
    assert run_status(eng, rid) == "failed"
    with eng.db.tx() as conn:
        err = conn.execute("select error from perception.stage_run where run_id=%s and stage='probe'",
                           [rid]).fetchone()["error"]
    assert err["type"] == "QueryCanceled" and "statement timeout" in err["message"]
    assert "minutes" in err["message"]


def test_a_short_outage_does_not_fail_the_stage(pg, make, monkeypatch):
    from af_pipeline import dispatcher

    eng = make()
    monkeypatch.setattr(dispatcher, "BROKER_RETRY_SECONDS", 0)
    real = dispatcher.Dispatcher._queue
    failures = {"left": 2}

    def flaky(self, conn, sr, key, dep_hashes, to_enqueue):
        if failures["left"]:
            failures["left"] -= 1
            raise psycopg.OperationalError("the database restarts")
        return real(self, conn, sr, key, dep_hashes, to_enqueue)

    monkeypatch.setattr(dispatcher.Dispatcher, "_queue", flaky)
    rid = new_run(eng, seed_match(pg))
    for _ in range(30):
        eng.disp.tick()
        batch = list(eng.queued)
        eng.queued.clear()
        for sr_id, _queue in batch:
            eng.runner.run_stage(str(sr_id))
        if run_status(eng, rid) == "succeeded":
            break
    assert failures["left"] == 0
    assert run_status(eng, rid) == "succeeded"
    with eng.db.tx() as conn:
        assert conn.execute("select error from perception.stage_run where run_id=%s and stage='probe'",
                            [rid]).fetchone()["error"] is None


def test_the_limit_of_each_stage_is_kept_with_its_attempt(pg, make):
    eng = make(stage_timeouts={"probe": 7})
    rid = new_run(eng, seed_match(pg))
    eng.disp.tick()
    eng.runner._claim(stage_run_id(eng, rid, "probe"))
    assert rows(eng, "select time_limit_s from perception.stage_run where run_id=%s and stage='probe'", rid)[0][
        "time_limit_s"] == 7


def test_watchdog_uses_the_limit_of_the_attempt_not_the_longest_one(pg, make):
    """A short stage that hangs is taken after its own limit, not after the limit of the longest stage."""
    eng = make(stage_timeouts={"probe": 1}, stage_timeout_seconds=600)
    rid = new_run(eng, seed_match(pg))
    eng.disp.tick()
    sr = stage_run_id(eng, rid, "probe")
    eng.runner._claim(sr)
    rows(eng, "update perception.stage_run set heartbeat_at=now(), attempt_started_at=now()-interval '200 seconds'"
              " where id=%s returning id", sr)
    assert sweep(eng.db, eng.settings)["requeued_running"] == 1


def test_a_result_that_came_late_is_kept_while_its_attempt_is_current(pg, make):
    """Before: a late result was thrown away as a timeout although nobody else had taken the stage."""
    eng = make(stage_timeout_seconds=1)
    rid = new_run(eng, seed_match(pg))
    eng.disp.tick()
    probe = eng.runner.impls["probe"]
    real = probe.execute

    def late(ctx):
        time.sleep(1.6)  # over the limit of 1 s; the heartbeat asks the stage to stop, but nobody took it
        return real(ctx)

    probe.execute = late
    try:
        assert eng.runner.run_stage(stage_run_id(eng, rid, "probe")) == "succeeded"
    finally:
        del probe.execute
    assert stage_statuses(eng, rid)["probe"] == "succeeded"


def test_resource_exhaustion_is_counted_and_the_next_attempt_knows_the_level(pg, make):
    from af_pipeline.stages import ResourceExhausted

    eng = make()
    rid = new_run(eng, seed_match(pg))
    eng.disp.tick()
    probe = eng.runner.impls["probe"]
    real = probe.execute
    seen: list[int] = []

    def picky(ctx):
        seen.append(ctx.degrade)
        if ctx.degrade == 0:
            raise ResourceExhausted("out of memory")
        return real(ctx)

    probe.execute = picky
    try:
        assert eng.runner.run_stage(stage_run_id(eng, rid, "probe")) == "retry"
        assert drive(eng, rid) == "succeeded"
    finally:
        del probe.execute
    assert seen == [0, 1]
    with eng.db.tx() as conn:
        row = conn.execute("select resource_failures, artifact_prefix from perception.stage_run"
                           " where run_id=%s and stage='probe'", [rid]).fetchone()
    assert row["resource_failures"] == 1
    manifest = json.loads(eng.store.get(row["artifact_prefix"] + "manifest.json"))
    assert manifest["meta"]["degrade"] == 1  # the level used is written down, not hidden in the cache


def test_a_stage_that_reads_an_undeclared_setting_fails_at_once(pg, make):
    eng = make()
    rid = new_run(eng, seed_match(pg))
    eng.disp.tick()
    probe = eng.runner.impls["probe"]
    probe.execute = lambda ctx: ctx.cfg("chunk_ms") and None  # not in probe.config_keys: the cache key would miss it
    try:
        assert eng.runner.run_stage(stage_run_id(eng, rid, "probe")) == "failed"
    finally:
        del probe.execute
    err = rows(eng, "select error from perception.stage_run where run_id=%s and stage='probe'", rid)[0]["error"]
    assert err["type"] == "PermanentStageError" and "chunk_ms" in err["message"]


def synthetic_of(eng, rid):
    return rows(eng, "select synthetic from perception.run where id=%s", rid)[0]["synthetic"]


def test_a_run_is_synthetic_only_while_one_of_its_stages_makes_its_data_up(pg, make, monkeypatch):
    eng = make()
    rid = new_run(eng, seed_match(pg))
    assert drive(eng, rid) == "succeeded"
    assert synthetic_of(eng, rid) is True  # the placeholders make the data up
    for impl in eng.runner.impls.values():
        monkeypatch.setattr(impl, "synthetic", False)
    rid2 = new_run(eng, seed_match(pg))  # another match: nothing comes from the cache
    assert drive(eng, rid2) == "succeeded"
    assert synthetic_of(eng, rid2) is False


def attempt_names(eng, rid, stage):
    """Attempts of a stage that have files in the storage, e.g. ['a2']."""
    return sorted({k.split("/")[3] for k in eng.store.list(f"runs/{rid}/{stage}/")})


def test_a_failed_attempt_leaves_no_files_and_the_next_one_keeps_its_own(pg, make, monkeypatch):
    from af_pipeline import runner as runner_mod

    eng = make()
    rid = new_run(eng, seed_match(pg))
    real_commit = runner_mod.commit_files
    calls: list[str] = []

    def dropped_after_writing(store, prefix, files, **kw):
        out = real_commit(store, prefix, files, **kw)
        calls.append(prefix)
        if len(calls) == 1:
            raise RuntimeError("the connection dropped after the files were written")
        return out

    monkeypatch.setattr(runner_mod, "commit_files", dropped_after_writing)
    assert drive(eng, rid) == "succeeded"
    assert calls[0].endswith("/probe/a1/") and calls[1].endswith("/probe/a2/")
    assert attempt_names(eng, rid, "probe") == ["a2"]


def test_a_commit_that_went_through_is_not_undone_by_a_lost_answer(pg, make, monkeypatch):
    """The commit happened, the answer did not reach the worker: the files are the result and must stay."""
    from af_pipeline.runner import StageRunner

    eng = make()
    rid = new_run(eng, seed_match(pg))
    eng.disp.tick()
    real_finish = StageRunner._finish

    def lost_answer(self, sr, attempt, impl, ctx, result):
        real_finish(self, sr, attempt, impl, ctx, result)
        raise RuntimeError("the answer of the database never came back")

    monkeypatch.setattr(StageRunner, "_finish", lost_answer)
    assert eng.runner.run_stage(stage_run_id(eng, rid, "probe")) == "fenced"
    monkeypatch.undo()
    assert stage_statuses(eng, rid)["probe"] == "succeeded"
    assert attempt_names(eng, rid, "probe") == ["a1"]


@pytest.mark.parametrize("outcome", ["return", "raise"])
def test_an_old_attempt_that_comes_back_cannot_commit_or_fail_the_new_one(pg, make, outcome):
    """The watchdog took attempt 1, attempt 2 is RUNNING, and attempt 1 finishes late. The heartbeat is slow on purpose:
    only the attempt numbers may stop attempt 1."""
    eng = make(heartbeat_interval_seconds=100)
    rid = new_run(eng, seed_match(pg))
    eng.disp.tick()
    sr = stage_run_id(eng, rid, "probe")
    probe = eng.runner.impls["probe"]
    real = probe.execute

    def comes_back(ctx):
        rows(eng, "update perception.stage_run set attempt_started_at=now()-interval '1 day',"
                  " heartbeat_at=now()-interval '1 day' where id=%s returning id", sr)
        assert sweep(eng.db, eng.settings)["requeued_running"] == 1
        eng.disp.tick()  # queued again
        eng.runner._claim(sr)  # attempt 2 is RUNNING now
        if outcome == "raise":
            raise RuntimeError("the old attempt failed late")
        return real(ctx)

    probe.execute = comes_back
    try:
        assert eng.runner.run_stage(sr) == "fenced"
    finally:
        del probe.execute
    with eng.db.tx() as conn:
        row = conn.execute("select status, attempt, failures from perception.stage_run where id=%s", [sr]).fetchone()
    assert (row["status"], row["attempt"], row["failures"]) == ("running", 2, 1)  # attempt 1 counted nothing
    assert attempt_names(eng, rid, "probe") == []


def test_the_watchdog_counts_every_loss_and_gives_up_after_the_limit(pg, make):
    eng = make()
    rid = new_run(eng, seed_match(pg))
    eng.disp.tick()
    sr = stage_run_id(eng, rid, "probe")
    for _ in range(eng.settings.stage_max_attempts):
        eng.runner._claim(sr)
        rows(eng, "update perception.stage_run set attempt_started_at=now()-interval '1 day',"
                  " heartbeat_at=now()-interval '1 day' where id=%s returning id", sr)
        sweep(eng.db, eng.settings)
        eng.disp.tick()
    with eng.db.tx() as conn:
        row = conn.execute("select status, failures from perception.stage_run where id=%s", [sr]).fetchone()
    assert (row["status"], row["failures"]) == ("failed", eng.settings.stage_max_attempts)


def test_the_stages_that_read_the_plugin_are_the_ones_that_declare_it(pg, make, monkeypatch):
    """Behaviour, not the source text: a stage that asks the plugin for its data must say so, or its cache key misses
    the plugin version."""
    import sys

    from af_pipeline.stages import mock

    readers: set[str] = set()
    real_get_sport = mock.get_sport

    def spy(sport):
        ctx = sys._getframe(1).f_locals.get("ctx")
        if ctx is not None:
            readers.add(ctx.stage)
        return real_get_sport(sport)

    monkeypatch.setattr(mock, "get_sport", spy)
    eng = make()
    rid = new_run(eng, seed_match(pg))
    assert drive(eng, rid) == "succeeded"
    assert readers == {i.name for i in eng.runner.impls.values() if i.uses_plugin}


def test_a_missing_model_file_fails_only_the_run_that_needs_it(pg, make):
    eng = make()
    eng.disp.impls["detect"].weights = ("/no/such/model.pt",)
    try:
        rid = new_run(eng, seed_match(pg))
        assert drive(eng, rid, max_rounds=30) == "failed"
        assert stage_statuses(eng, rid)["probe"] == "succeeded"  # the stages before it do not need the file
        err = rows(eng, "select error from perception.stage_run where run_id=%s and stage='detect'", rid)[0]["error"]
        assert err["type"] == "MissingWeights" and "model.pt" in err["message"] and "/no/such" not in err["message"]
    finally:
        eng.disp.impls["detect"].weights = ()


def test_the_limit_of_a_stage_goes_into_its_message(pg, make):
    eng = make(stage_timeouts={"probe": 7})
    seen = []
    eng.disp.enqueue = lambda *a: seen.append(a[1:])
    new_run(eng, seed_match(pg))
    eng.disp.tick()
    assert seen == [("cpu", 7)]


def test_the_age_of_the_oldest_active_run_is_a_metric(pg, make):
    from af_pipeline import metrics

    eng = make()
    rid = new_run(eng, seed_match(pg))
    rows(eng, "update perception.run set created_at = now() - interval '13 hours' where id=%s returning id", rid)
    metrics.refresh_gauges(eng.db)
    assert metrics.OLDEST_RUN._value.get() == pytest.approx(13 * 3600, abs=60)
    assert drive(eng, rid) == "succeeded"
    metrics.refresh_gauges(eng.db)
    assert metrics.OLDEST_RUN._value.get() < 13 * 3600 - 60


# ------------------------------------------------------------------ a video that is of no use
def cut_off(ctx):
    raise UnusableVideo("the video ends at 3000 ms instead of 600000 ms", RejectCode.INCOMPLETE, 3000)


def video_of(eng, mid):
    return rows(eng, "select status, reject_code from core.video_asset where match_id=%s", mid)[0]


def test_a_video_that_no_attempt_can_use_is_rejected(pg, make, monkeypatch, caplog):
    """Before, it stayed "ready": every run failed, and the match took no other video."""
    eng = make()
    mid = seed_match(pg)
    rid = new_run(eng, mid)
    advance_to(eng, rid, "proxy")
    monkeypatch.setattr(eng.runner.impls["proxy"], "execute", cut_off)
    sr, seen = stage_run_id(eng, rid, "proxy"), []
    for _ in range(3):
        eng.runner.run_stage(sr)
        seen.append(video_of(eng, mid)["status"])
        eng.disp.tick()
    assert seen == ["ready", "ready", "rejected"]  # a connection that breaks off looks the same, so it is tried again first
    assert video_of(eng, mid)["reject_code"] == "incomplete_file" and run_status(eng, rid) == "failed"
    assert any("another one can be uploaded" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("earlier", [
    RuntimeError("something else"), UnusableVideo("", RejectCode.INCOMPLETE, 90_000), UnusableVideo("", RejectCode.UNREADABLE)])
def test_a_video_is_not_rejected_for_what_one_attempt_saw(pg, make, monkeypatch, earlier):
    """A connection that breaks off looks like the end of the file, and it breaks off in a different place every time."""
    eng = make()
    mid = seed_match(pg)
    rid = new_run(eng, mid)
    attempts = [earlier, earlier, UnusableVideo("", RejectCode.INCOMPLETE, 3000)]

    def execute(ctx):
        raise attempts.pop(0)

    monkeypatch.setattr(eng.runner.impls["proxy"], "execute", execute)
    assert drive(eng, rid) == "failed" and attempts == []
    assert video_of(eng, mid) == {"status": "ready", "reject_code": None}


def test_a_video_that_was_processed_before_is_not_rejected(pg, make, monkeypatch):
    eng = make()
    mid = seed_match(pg)
    assert drive(eng, new_run(eng, mid)) == "succeeded"
    rid = new_run(eng, mid, analysis_fps=5)  # another setting: nothing of proxy comes from the cache
    monkeypatch.setattr(eng.runner.impls["proxy"], "execute", cut_off)
    assert drive(eng, rid) == "failed"
    assert video_of(eng, mid) == {"status": "ready", "reject_code": None}


def test_an_ordinary_failure_does_not_touch_the_video(pg, make):
    eng = make()
    mid = seed_match(pg)
    assert drive(eng, new_run(eng, mid, mock={"fail": {"stage": "proxy", "times": 100}})) == "failed"
    assert video_of(eng, mid) == {"status": "ready", "reject_code": None}


# ------------------------------------------------------------------ a cached result that makes no sense
def test_a_cached_file_that_makes_no_sense_is_computed_again(pg, make):
    """Before, it was taken for an outage: the run waited half an hour and failed, and so did every later one."""
    eng = make()
    mid = seed_match(pg)
    r1 = new_run(eng, mid)
    assert drive(eng, r1) == "succeeded"
    prefix = rows(eng, "select artifact_prefix from perception.stage_run where run_id=%s and stage='calibrate'", r1)[0]["artifact_prefix"]
    broken = [k for k in eng.store.list(prefix) if k.endswith(".json") and not k.endswith("manifest.json")]
    for k in broken:
        (eng.store.root / k).write_bytes(b"{ not json")
    r2 = new_run(eng, mid)
    assert broken and drive(eng, r2, max_rounds=30) == "succeeded"
    r3 = new_run(eng, mid)
    assert drive(eng, r3, max_rounds=30) == "succeeded"
    reused = {str(r["id"]): r["reused_from"] for r in rows(
        eng, "select run_id as id, reused_from from perception.stage_run where stage='calibrate' and run_id = any(%s)", [r2, r3])}
    assert reused[str(r2)] is None and reused[str(r3)] is not None  # the good result is the one that is found from now on


def test_rows_of_a_cached_result_that_cannot_be_written_are_undone(pg, make, monkeypatch):
    """The files are read, but the format has changed: the error comes while the rows are written."""
    eng = make()
    mid = seed_match(pg)
    assert drive(eng, new_run(eng, mid)) == "succeeded"
    impl, calls = eng.disp.impls["events"], []
    real = impl.build_db_ops

    def old_format(run, match, files):
        ops = real(run, match, files)

        def write(conn):
            ops(conn)
            calls.append(run["id"])
            if len(calls) == 1:
                raise KeyError("a field that did not exist when this was cached")
        return write

    monkeypatch.setattr(impl, "build_db_ops", old_format)
    r2 = new_run(eng, mid)
    assert drive(eng, r2, max_rounds=30) == "succeeded" and calls == [r2, r2]
    n = {r["run_id"]: r["n"] for r in rows(
        eng, "select run_id, count(*) as n from perception.event where match_id=%s group by run_id", mid)}
    assert len(n) == 2 and len(set(n.values())) == 1  # the rows of the first try were undone

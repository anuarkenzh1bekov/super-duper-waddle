"""Outages, lost answers of the database, locks that meet, and results that must not come from an old input."""

import threading
import time
import uuid

import psycopg
import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from af_common.db import one
from af_pipeline import derived, outage, retention
from af_pipeline import runner as runner_mod
from af_pipeline.outbox import process_outbox
from af_pipeline.process import ProcessFailed
from af_pipeline.stages.base import PermanentStageError
from af_pipeline.watchdog import Watchdog
from tests.helpers import drive, make_engine, new_run, run_status, seed_match, stage_run_id, stage_statuses, sweep

pytestmark = pytest.mark.db


@pytest.fixture
def make(pg, tmp_path):
    engines = []

    def _make(**kw):
        engines.append(make_engine(pg, tmp_path, **kw))
        return engines[-1]

    yield _make
    for e in engines:
        e.close()


@pytest.fixture
def admin(pg):
    with psycopg.connect(pg(None), autocommit=True) as c:
        yield c


def row(eng, sql, *args):
    with eng.db.tx() as conn:
        return one(conn.execute(sql, list(args)))


def stage_row(eng, rid, stage):
    return row(eng, "select *, extract(epoch from retry_at - now())::float as pause from perception.stage_run"
                    " where run_id=%s and stage=%s", rid, stage)


def finish_all_stages(eng, rid):
    """Everything is done by the workers; the next pass of the dispatcher will finish the run and show it."""
    for _ in range(200):
        eng.queued.clear()
        eng.disp.tick()
        for sr, _queue in list(eng.queued):
            eng.runner.run_stage(str(sr))
        if set(stage_statuses(eng, rid).values()) == {"succeeded"}:
            return
    raise AssertionError(stage_statuses(eng, rid))


# ------------------------------------------------------------------ cached results
PARTICIPANTS = ("select count(*) as n, count(*) filter (where t.track_id is null) as unknown,"
                " count(*) filter (where t.team_side is distinct from e.team_side) as other_team"
                " from perception.event_participant p join perception.event e on e.id = p.event_id"
                " left join perception.track t on t.run_id = p.run_id and t.track_id = p.track_id where p.run_id=%s")


@pytest.mark.parametrize("first, second", [(11, 7), (7, 11)])
def test_events_of_a_second_run_belong_to_its_own_players(pg, make, first, second):
    """The stages behind "teams" read its result without declaring it, so a changed line-up gave events of the old one."""
    eng = make()
    mid = seed_match(pg)
    for n in (first, second):
        rid = new_run(eng, mid, mock={"players_per_team": n})
        assert drive(eng, rid) == "succeeded"
        got = row(eng, PARTICIPANTS, rid)
        assert got["n"] > 0 and (got["unknown"], got["other_team"]) == (0, 0), n


def test_a_stage_cannot_read_a_stage_it_does_not_declare(pg, make):
    eng = make()
    rid = new_run(eng, seed_match(pg))
    impl = eng.runner.impls["probe"]
    impl.execute = lambda ctx: ctx.read_json("detect", "x.json")
    try:
        assert drive(eng, rid) == "failed"
    finally:
        del impl.execute
    error = stage_row(eng, rid, "probe")["error"]
    assert error["type"] == PermanentStageError.__name__ and "reads detect" in error["message"]


def test_the_analysis_rate_reaches_the_metrics(pg, make):
    eng = make()
    mid = seed_match(pg)
    seen = {}
    for fps in (5, 10):
        rid = new_run(eng, mid, analysis_fps=fps)
        assert drive(eng, rid) == "succeeded"
        seen[fps] = row(eng, "select sum(n_samples)::int as n from perception.metric where run_id=%s and name='distance_m'", rid)["n"]
    assert seen[10] > seen[5] > 0


# ------------------------------------------------------------------ the storage or the database is away
def storage_away(*a, **kw):
    raise EndpointConnectionError(endpoint_url="http://minio:9000")


def test_an_outage_of_the_storage_is_waited_out_and_costs_no_attempt(pg, make, monkeypatch):
    eng = make(stage_retry_base_seconds=10)
    rid = new_run(eng, seed_match(pg))
    eng.disp.tick()
    sr = stage_run_id(eng, rid, "probe")
    pauses = []
    with monkeypatch.context() as m:
        m.setattr(type(eng.store), "put", storage_away)
        for _ in range(8):  # more often than a stage may fail
            assert eng.runner.run_stage(sr) == "retry"
            pauses.append(round(stage_row(eng, rid, "probe")["pause"]))
            with eng.db.tx() as conn:
                conn.execute("update perception.stage_run set retry_at=now() where id=%s", [sr])
            eng.disp.tick()
    waiting = stage_row(eng, rid, "probe")
    assert (waiting["status"], waiting["failures"], waiting["outages"]) == ("queued", 0, 8)
    assert waiting["first_outage_at"] is not None
    assert pauses == [10, 20, 40, 80, 160, 300, 300, 300]
    assert eng.runner.run_stage(sr) == "succeeded"
    done = stage_row(eng, rid, "probe")
    assert (done["failures"], done["outages"], done["first_outage_at"]) == (0, 0, None)


def test_an_outage_that_never_ends_ends_the_run_with_the_reason(pg, make, monkeypatch):
    monkeypatch.setattr(outage, "LIMIT_SECONDS", 0.0)
    monkeypatch.setattr(outage, "MIN_TRIES", 3)
    eng = make()
    rid = new_run(eng, seed_match(pg))
    monkeypatch.setattr(type(eng.store), "put", storage_away)
    assert drive(eng, rid) == "failed"
    failed = stage_row(eng, rid, "probe")
    assert (failed["status"], failed["outages"], failed["failures"]) == ("failed", 3, 0)
    assert failed["error"]["type"] == "EndpointConnectionError"


def test_a_failure_between_two_outages_starts_the_clock_again(pg, make, monkeypatch):
    eng = make()
    rid = new_run(eng, seed_match(pg))
    sr = stage_run_id(eng, rid, "probe")
    impl = eng.runner.impls["probe"]
    errors = [EndpointConnectionError(endpoint_url="x"), RuntimeError("a defect"), EndpointConnectionError(endpoint_url="x")]
    seen = []
    try:
        for e in errors:
            impl.execute = lambda ctx, e=e: (_ for _ in ()).throw(e)
            eng.disp.tick()
            eng.runner.run_stage(sr)
            r = stage_row(eng, rid, "probe")
            seen.append((r["failures"], r["outages"], r["first_outage_at"] is not None))
    finally:
        del impl.execute
    assert seen == [(0, 1, True), (1, 0, False), (1, 1, True)]


# ------------------------------------------------------------------ the transaction that saves the result
@pytest.fixture
def count_detect(make, monkeypatch):
    eng = make()
    calls = []
    impl = type(eng.runner.impls["detect"])
    real = impl.execute
    monkeypatch.setattr(impl, "execute", lambda self, ctx: (calls.append(ctx.attempt), real(self, ctx))[1])
    return eng, calls


def test_a_deadlock_while_saving_does_not_repeat_the_work(pg, count_detect, monkeypatch):
    eng, calls = count_detect
    rid = new_run(eng, seed_match(pg))
    real, broken = runner_mod.emit, []

    def emit(conn, run_id, kind, stage=None, payload=None):
        if (kind, stage) == ("stage.finished", "detect") and len(broken) < 2:
            broken.append(1)
            raise psycopg.errors.DeadlockDetected("the server chose this transaction")
        return real(conn, run_id, kind, stage, payload)

    monkeypatch.setattr(runner_mod, "emit", emit)
    assert drive(eng, rid) == "succeeded"
    r = stage_row(eng, rid, "detect")
    assert (len(broken), calls, r["attempt"], r["failures"]) == (2, [1], 1, 0)


class AnswerLost:
    """The database commits, and the connection breaks before the worker hears of it."""

    def __init__(self, db, kind):
        self.db, self.kind, self.lost = db, kind, 0

    def __getattr__(self, name):
        return getattr(self.db, name)

    def tx(self, *a, **kw):
        outer, inner = self, self.db.tx(*a, **kw)

        class Tx:
            def __enter__(self):
                self.conn = inner.__enter__()
                self.last = conn_before(self.conn)
                return self.conn

            def __exit__(self, *exc):
                saved = exc[0] is None and conn_before(self.conn) != self.last and outer.saved(self.conn)
                inner.__exit__(*exc)
                if saved and not outer.lost:
                    outer.lost += 1
                    raise psycopg.OperationalError("the connection was lost")

        def conn_before(conn):
            return conn.execute("select count(*) as n from perception.run_event where kind=%s", [outer.kind]).fetchone()["n"]

        return Tx()

    def saved(self, conn):
        return conn.execute("select pg_current_xact_id_if_assigned() is not null as wrote").fetchone()["wrote"]


def test_a_result_whose_commit_got_no_answer_is_recognized(pg, make):
    eng = make()
    rid = new_run(eng, seed_match(pg))
    eng.disp.tick()
    eng.runner.db = AnswerLost(eng.db, "stage.finished")
    assert eng.runner.run_stage(stage_run_id(eng, rid, "probe")) == "succeeded"
    assert eng.runner.db.lost == 1
    r = stage_row(eng, rid, "probe")
    assert (r["status"], r["attempt"], r["failures"], r["outages"]) == ("succeeded", 1, 0, 0)
    assert eng.store.list(r["artifact_prefix"])
    n = row(eng, "select count(*) as n from perception.run_event where run_id=%s and kind='stage.finished'", rid)["n"]
    assert n == 1  # the second try wrote nothing
    eng.runner.db = eng.db
    assert drive(eng, rid) == "succeeded"


def test_a_request_for_input_whose_commit_got_no_answer_is_recognized(pg, make):
    eng = make()
    rid = new_run(eng, seed_match(pg), mock={"calibration": "needs_input"})
    eng.disp.tick()
    eng.runner.run_stage(stage_run_id(eng, rid, "probe"))
    eng.disp.tick()
    eng.runner.db = AnswerLost(eng.db, "run.needs_input")
    assert eng.runner.run_stage(stage_run_id(eng, rid, "calibrate")) == "waiting_for_input"
    assert eng.runner.db.lost == 1 and stage_row(eng, rid, "calibrate")["status"] == "waiting_for_input"


def test_an_old_attempt_cannot_ask_for_input_instead_of_the_new_one(pg, make, monkeypatch):
    eng = make()
    rid = new_run(eng, seed_match(pg), mock={"calibration": "needs_input"})
    eng.disp.tick()
    eng.runner.run_stage(stage_run_id(eng, rid, "probe"))
    eng.disp.tick()
    sr, impl = stage_run_id(eng, rid, "calibrate"), eng.runner.impls["calibrate"]

    def execute(ctx):
        result = type(impl).execute(impl, ctx)
        with eng.db.tx() as conn:  # taken away and started by another worker in the meantime
            conn.execute("update perception.stage_run set attempt=attempt+1, worker_id='another' where id=%s", [sr])
        return result

    monkeypatch.setattr(impl, "execute", execute, raising=False)
    assert eng.runner.run_stage(sr) == "fenced"
    r = stage_row(eng, rid, "calibrate")
    assert (r["status"], r["worker_id"], r["needs_input"]) == ("running", "another", None)


def test_a_heartbeat_of_an_old_attempt_does_not_keep_the_new_one_alive(pg, make):
    eng = make(heartbeat_interval_seconds=0.05)
    rid = new_run(eng, seed_match(pg))
    eng.disp.tick()
    sr, attempt = eng.runner._claim(stage_run_id(eng, rid, "probe"))
    with eng.db.tx() as conn:  # taken away and started by another worker, which is silent since
        conn.execute("update perception.stage_run set attempt=attempt+1, heartbeat_at=now()-interval '1 hour' where id=%s", [sr["id"]])
    cancel, stop = threading.Event(), threading.Event()
    t = threading.Thread(target=eng.runner._heartbeat, args=(sr, attempt, cancel, threading.Event(), stop, {"value": 0.5}))
    t.start()
    told = cancel.wait(5)
    stop.set()
    t.join(5)
    assert told
    assert row(eng, "select heartbeat_at < now() - interval '50 minutes' as old from perception.stage_run where id=%s", sr["id"])["old"]


def silent_stage(pg, make, seconds, **kw):
    eng = make(heartbeat_timeout_seconds=100, **kw)
    rid = new_run(eng, seed_match(pg))
    eng.disp.tick()
    sr, _ = eng.runner._claim(stage_run_id(eng, rid, "probe"))

    def last_heartbeat(ago):
        with eng.db.tx() as conn:
            conn.execute("update perception.stage_run set heartbeat_at = now() - make_interval(secs => %s) where id=%s", [ago, sr["id"]])
    last_heartbeat(seconds)
    return eng, rid, last_heartbeat


def test_the_watchdog_believes_only_the_silence_it_has_seen_itself(pg, make):
    """No heartbeat can be written while the database is away. All workers would be taken for dead when it is back."""
    eng, rid, last_heartbeat = silent_stage(pg, make, 5000)
    now = [0.0]
    dog = Watchdog(eng.db, eng.settings, clock=lambda: now[0])

    def status_at(t):
        now[0] = t
        dog.sweep()
        return stage_row(eng, rid, "probe")["status"]

    assert [status_at(0), status_at(49)] == ["running", "running"]
    last_heartbeat(4000)  # the worker was only late: the watch begins again
    assert [status_at(60), status_at(109)] == ["running", "running"]
    real, eng.db.tx = eng.db.tx, storage_away  # the database is away once more, and nobody can report
    with pytest.raises(EndpointConnectionError):
        dog.sweep()
    eng.db.tx = real
    assert [status_at(111), status_at(160)] == ["running", "running"]
    assert status_at(161) == "pending"
    assert stage_row(eng, rid, "probe")["error"]["type"] == "WorkerLost"


def test_a_stage_at_its_limit_can_still_save_its_result_after_an_outage(pg, make, monkeypatch):
    """The watchdog may be the first to reach the database again; the result is there and only waits for its next try."""
    eng = make(heartbeat_timeout_seconds=100)
    rid = new_run(eng, seed_match(pg))
    eng.disp.tick()
    sr = stage_run_id(eng, rid, "probe")
    now, swept, real = [0.0], [], runner_mod.emit
    dog = Watchdog(eng.db, eng.settings, clock=lambda: now[0])

    def emit(conn, run_id, kind, stage=None, payload=None):
        if kind == "stage.finished" and not swept:
            swept.append(1)
            raise psycopg.OperationalError("the database went away")
        if kind == "stage.finished" and len(swept) == 1:
            swept.append(2)
        return real(conn, run_id, kind, stage, payload)

    def pause(seconds):  # between two tries: the stage is over its limit by now, and the database is back
        with eng.db.tx() as conn:
            conn.execute("update perception.stage_run set attempt_started_at=now()-interval '1 day' where id=%s", [sr])
        for now[0] in (0, 49):
            assert dog.sweep()["requeued_running"] == 0

    monkeypatch.setattr(runner_mod, "emit", emit)
    monkeypatch.setattr(runner_mod.time, "sleep", pause)
    assert eng.runner.run_stage(sr) == "succeeded" and swept == [1, 2]


def test_a_stage_that_stays_over_its_limit_is_taken_although_its_worker_reports(pg, make):
    eng, rid, last_heartbeat = silent_stage(pg, make, 0)
    with eng.db.tx() as conn:
        conn.execute("update perception.stage_run set attempt_started_at=now()-interval '1 day' where run_id=%s and stage='probe'", [rid])
    now = [0.0]
    dog = Watchdog(eng.db, eng.settings, clock=lambda: now[0])
    assert dog.sweep()["requeued_running"] == 0
    last_heartbeat(0)
    now[0] = 50
    assert dog.sweep()["requeued_running"] == 1
    assert stage_row(eng, rid, "probe")["error"]["type"] == "StageTimeout"


def test_a_dead_worker_is_noticed_when_the_timeout_ends_and_not_later(pg, make):
    eng, rid, _ = silent_stage(pg, make, 55)
    now = [0.0]
    dog = Watchdog(eng.db, eng.settings, clock=lambda: now[0])
    dog.sweep()
    assert stage_row(eng, rid, "probe")["status"] == "running"  # 55 of 100 seconds: not dead, but watched already
    now[0] = 50
    dog.settings = eng.settings.model_copy(update={"heartbeat_timeout_seconds": 50})  # instead of waiting for 50 seconds
    assert dog.sweep()["requeued_running"] == 1


def test_a_worker_that_was_lost_starts_the_clock_of_the_outages_again(pg, make):
    eng, rid, _ = silent_stage(pg, make, 5000)
    with eng.db.tx() as conn:
        conn.execute("update perception.stage_run set outages=4, first_outage_at=now()-interval '40 minutes' where run_id=%s and stage='probe'",
                     [rid])
    assert sweep(eng.db, eng.settings)["requeued_running"] == 1
    r = stage_row(eng, rid, "probe")
    assert (r["failures"], r["outages"], r["first_outage_at"]) == (1, 0, None)


def test_a_living_worker_keeps_its_stage_and_its_result_through_an_outage(pg, make):
    """The real threads: the database goes away while the result is saved, for longer than a worker may be silent."""
    eng = make(heartbeat_interval_seconds=0.05, heartbeat_timeout_seconds=0.6)
    watcher = make(heartbeat_timeout_seconds=0.6)
    rid = new_run(eng, seed_match(pg))
    eng.disp.tick()
    sr = stage_run_id(eng, rid, "probe")
    away, real, impl = threading.Event(), eng.db.tx, eng.runner.impls["probe"]
    calls, stop, errors = [], threading.Event(), []

    def tx(*a, **kw):
        if away.is_set():
            raise psycopg.OperationalError("connection refused")
        return real(*a, **kw)

    def execute(ctx):
        calls.append(ctx.attempt)
        result = type(impl).execute(impl, ctx)
        away.set()
        threading.Timer(1.5, away.clear).start()
        return result

    dog = Watchdog(watcher.db, watcher.settings)
    dog.db = type("Db", (), {"tx": staticmethod(tx)})()  # the scheduler has lost the same database

    def watch():
        while not stop.wait(0.05):
            try:
                dog.sweep()
            except psycopg.OperationalError:
                errors.append(1)

    t = threading.Thread(target=watch)
    eng.db.tx, impl.execute = tx, execute
    t.start()
    try:
        assert eng.runner.run_stage(sr) == "succeeded"
    finally:
        stop.set()
        t.join(5)
        eng.db.tx = real
        del impl.execute
    r = stage_row(eng, rid, "probe")
    assert (r["status"], r["attempt"], r["failures"], calls) == ("succeeded", 1, 0, [1]) and errors


def test_a_refused_file_of_the_cache_is_computed_again(pg, make, monkeypatch):
    """The storage answered, so waiting for half an hour would not help."""
    eng = make()
    mid = seed_match(pg)
    assert drive(eng, new_run(eng, mid)) == "succeeded"
    real, refused = eng.store.list, []

    def listing(prefix):
        if "/detect/" in prefix and not refused:
            refused.append(prefix)
            raise ClientError({"Error": {"Code": "AccessDenied"}, "ResponseMetadata": {"HTTPStatusCode": 403}}, "ListObjectsV2")
        return real(prefix)

    monkeypatch.setattr(eng.store, "list", listing)
    second = new_run(eng, mid)
    assert drive(eng, second) == "succeeded" and refused
    assert [stage_row(eng, second, s)["attempt"] for s in ("detect", "calibrate")] == [1, 0]  # the others come from the cache


# ------------------------------------------------------------------ the end of a run and other work on its match
@pytest.mark.parametrize("sql", ["select core.withdraw_consent(%s,'{processing}','Coach',null,'admin')",
                                 "select core.delete_match(%s,'admin')"], ids=["withdraw", "delete"])
@pytest.mark.parametrize("where", ["_refresh_run", "_complete"])
def test_the_end_of_a_run_does_not_block_with_a_deletion(pg, make, monkeypatch, sql, where):
    """The dispatcher locked the run and then its match, the api the match and then its runs."""
    eng = make()
    mid = seed_match(pg)
    rid = new_run(eng, mid)
    finish_all_stages(eng, rid)
    inside, errors, answers = threading.Event(), [], []
    real = eng.disp._refresh_run if where == "_refresh_run" else None
    if real:
        def slow(conn, run):
            if run["id"] == rid:
                inside.set()
                time.sleep(0.5)
            return real(conn, run)
        monkeypatch.setattr(eng.disp, "_refresh_run", slow)
    else:
        from af_pipeline import dispatcher
        real_lock = dispatcher.lock_run

        def slow_lock(conn, run_id):
            out = real_lock(conn, run_id)
            if run_id == rid:
                inside.set()
                time.sleep(0.5)
            return out
        monkeypatch.setattr(dispatcher, "lock_run", slow_lock)
    monkeypatch.setattr(eng.disp, "_run_error", lambda r, e: errors.append(e))

    def request():
        inside.wait(10)
        try:
            with psycopg.connect(pg("api_rw")) as c:
                c.execute(sql, [mid])
            answers.append("ok")
        except psycopg.Error as e:
            answers.append(type(e).__name__)

    t = threading.Thread(target=request)
    t.start()
    eng.disp.tick()
    t.join(20)
    assert (answers, errors) == (["ok"], [])


def test_a_run_that_is_complete_but_was_not_finished_is_finished_later(pg, make, monkeypatch):
    eng = make()
    mid = seed_match(pg)
    rid = new_run(eng, mid)
    finish_all_stages(eng, rid)
    with monkeypatch.context() as m:
        m.setattr(eng.disp, "_complete", lambda run_id: (_ for _ in ()).throw(RuntimeError("the scheduler died here")))
        eng.disp.tick()
        assert run_status(eng, rid) == "running"
    eng.disp.tick()
    assert run_status(eng, rid) == "succeeded"
    assert row(eng, "select run_id from perception.active_run where match_id=%s", mid)["run_id"] == rid
    eng.disp.tick()
    n = row(eng, "select count(*) as n from perception.run_event where run_id=%s and kind='run.finished'", rid)["n"]
    assert n == 1


# ------------------------------------------------------------------ one broken item does not stop the others
def test_runs_whose_metrics_cannot_be_computed_do_not_keep_the_others(pg, make, admin, monkeypatch):
    eng = make()
    derived.refresh_metrics(eng.db, limit=1000)  # what earlier tests left in this database
    mine = []
    for _ in range(4):
        mid = seed_match(pg)
        rid = new_run(eng, mid)
        assert drive(eng, rid) == "succeeded"
        admin.execute("insert into perception.metrics_refresh (run_id, match_id) values (%s,%s)", [rid, mid])
        mine.append(rid)
    order = [r[0] for r in admin.execute("select run_id from perception.metrics_refresh where run_id = any(%s::uuid[]) order by run_id",
                                         [mine])]
    broken, real = set(order[:2]), derived._refresh_one

    def refresh(db, run_id):
        if run_id in broken:
            raise RuntimeError("this run cannot be computed")
        return real(db, run_id)

    monkeypatch.setattr(derived, "_refresh_one", refresh)
    failing: dict = {}
    assert [derived.refresh_metrics(eng.db, failing, limit=2) for _ in range(3)] == [0, 2, 0]
    assert set(failing) == broken
    for r in broken:  # the pause is over and the reason is gone
        failing[r] = (1, 0.0)
    broken.clear()
    assert derived.refresh_metrics(eng.db, failing, limit=2) == 2 and failing == {}


def test_a_run_whose_files_cannot_be_removed_does_not_keep_the_others(pg, make, admin):
    eng = make(failed_run_files_keep_days=30)
    runs = []
    for _ in range(3):
        rid = new_run(eng, seed_match(pg), mock={"fail": {"stage": "detect", "times": 100}})
        assert drive(eng, rid) == "failed"
        runs.append(rid)
    admin.execute("update perception.run set finished_at=now()-interval '40 days' where id = any(%s)", [runs])
    admin.execute("update perception.run set files_expired_at=now()-interval '5 hours' where id=%s", [runs[0]])
    admin.execute("update perception.run set files_expired_at=now()-interval '4 hours' where id=%s", [runs[1]])

    class Bad:
        def delete_prefix(self, prefix):
            if str(runs[0]) in prefix:
                raise RuntimeError("this folder cannot be removed")
            return eng.store.delete_prefix(prefix)

    with pytest.raises(RuntimeError, match="cannot be removed"):  # the job is still reported as failing
        retention.sweep_files(eng.db, eng.settings, [Bad()])
    got = dict(admin.execute("select id, case when files_removed_at is not null then 'removed'"
                             " when files_expired_at > now() - interval '1 hour' then 'marked' else 'waiting' end"
                             " from perception.run where id = any(%s)", [runs]).fetchall())
    assert got == {runs[0]: "marked", runs[1]: "removed", runs[2]: "marked"}


@pytest.mark.parametrize("prefix", ["", "matches/", "runs/", "backups/", "matches/{other}/", "runs/{alive}/", "runs/../matches/{other}/"])
def test_the_queue_removes_only_files_of_its_own_deleted_match(pg, make, admin, prefix):
    eng = make()
    other = seed_match(pg)
    alive = new_run(eng, other)
    eng.store.put(f"matches/{other}/video/x.bin", b"x")
    prefix = prefix.format(other=other, alive=alive)
    item = admin.execute("insert into core.deletion_outbox (match_id, s3_prefixes) values (%s,%s) returning id",
                         [uuid.uuid4(), [prefix]]).fetchone()[0]
    asked = []

    class Store:
        def delete_prefix(self, p):
            asked.append(p)
            return 0

    process_outbox(eng.db, [Store()], limit=100)
    status, error = admin.execute("select status, last_error from core.deletion_outbox where id=%s", [item]).fetchone()
    assert status == "failed" and "ForeignPrefix" in error
    assert prefix not in asked


# ------------------------------------------------------------------ what counts as an outage
def test_what_counts_as_an_outage():
    from botocore.exceptions import ClientError
    from s3transfer.exceptions import RetriesExceededError

    def answer(status, code):
        return ClientError({"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}}, "GetObject")

    def wrapped(inner):
        try:
            try:
                raise inner
            except Exception as e:
                raise RuntimeError("could not read the file") from e
        except RuntimeError as e:
            return e

    yes = [psycopg.OperationalError("server closed the connection"), psycopg.errors.DeadlockDetected("x"),
           psycopg.errors.AdminShutdown("x"), psycopg.errors.TooManyConnections("x"), answer(503, "SlowDown"), answer(500, "X"),
           EndpointConnectionError(endpoint_url="x"), wrapped(EndpointConnectionError(endpoint_url="x")),
           RetriesExceededError(EndpointConnectionError(endpoint_url="x")), ConnectionResetError(),
           ProcessFailed("ffmpeg exited", 1, network=True)]
    no = [psycopg.errors.QueryCanceled("statement timeout"), psycopg.errors.UniqueViolation("x"), answer(403, "AccessDenied"),
          answer(404, "NoSuchKey"), OSError(28, "No space left on device"), FileNotFoundError("ffmpeg"), ValueError("x"),
          MemoryError(), ProcessFailed("ffmpeg exited", 1), wrapped(ValueError("x"))]
    assert [outage.is_outage(e) for e in yes] == [True] * len(yes)
    assert [outage.is_outage(e) for e in no] == [False] * len(no)


def test_a_database_that_vanished_without_a_word_is_noticed(pg):
    """The system would ask a silent connection for the first time after two hours; a worker would wait that long for an answer."""
    from af_common.db import Database
    from af_common.settings import Settings

    db = Database(pg("pipeline_rw"))
    db.open()
    try:
        with db._pool.connection() as conn:
            p = conn.info.get_parameters()
            assert int(p["keepalives_idle"]) + int(p["keepalives_interval"]) * int(p["keepalives_count"]) <= 60
            assert 0 < int(p["tcp_user_timeout"]) <= 60_000  # keepalives are not sent while a query is on its way
        # and when it is back, the pool must not sleep for longer than a worker may be silent
        assert db._pool.reconnect_timeout <= Settings().heartbeat_timeout_seconds / 2
    finally:
        db.close()

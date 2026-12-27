"""Removal of the files of old runs: what is shown or reused must survive, whatever happens at the same time."""

import threading

import psycopg
import pytest

from af_pipeline import retention
from tests.helpers import drive, make_engine, new_run, seed_match

pytestmark = pytest.mark.db


@pytest.fixture
def eng(pg, tmp_path):
    e = make_engine(pg, tmp_path, failed_run_files_keep_days=30, old_run_files_keep_days=30)
    yield e
    e.close()


@pytest.fixture
def admin(pg):
    with psycopg.connect(pg(None), autocommit=True) as c:
        yield c


def age(admin, run_id, days=31):
    admin.execute("update perception.run set finished_at = finished_at - make_interval(days => %s) where id=%s", [days, run_id])
    admin.execute("update perception.active_run set activated_at = activated_at - make_interval(days => %s)"
                  " where match_id = (select match_id from perception.run where id=%s)", [days, run_id])


def grace_is_over(admin, run_id):
    admin.execute("update perception.run set files_expired_at = files_expired_at - interval '2 hours' where id=%s", [run_id])


def state(admin, run_id):
    expired, removed = admin.execute("select files_expired_at, files_removed_at from perception.run where id=%s",
                                     [run_id]).fetchone()
    return "removed" if removed else "expired" if expired else "kept"


def sweep(eng):
    retention.sweep_files(eng.db, eng.settings, [eng.store])


def failed_run(eng, mid):
    run = new_run(eng, mid, mock={"fail": {"stage": "detect", "times": 100}})
    assert drive(eng, run) == "failed"
    return run


def test_files_of_an_old_failed_run_go_in_two_steps(eng, admin):
    mid = seed_match(eng_pg(eng))
    run = failed_run(eng, mid)
    prefix = f"runs/{run}/"
    assert eng.store.list(prefix)
    sweep(eng)
    assert state(admin, run) == "kept"  # not old yet
    age(admin, run)
    sweep(eng)
    sweep(eng)
    assert state(admin, run) == "expired" and eng.store.list(prefix)  # somebody may be reading them right now
    grace_is_over(admin, run)
    sweep(eng)
    assert state(admin, run) == "removed" and eng.store.list(prefix) == []


def test_the_shown_run_and_files_reused_by_it_are_never_removed(eng, admin):
    mid = seed_match(eng_pg(eng))
    first = new_run(eng, mid)
    assert drive(eng, first) == "succeeded"
    second = new_run(eng, mid, mock={"seed": 5})
    assert drive(eng, second) == "succeeded"
    reused = admin.execute("select count(*) from perception.stage_run where run_id=%s and artifact_prefix like %s",
                           [second, f"runs/{first}/%"]).fetchone()[0]
    assert reused  # the probe at least does not depend on the seed
    admin.execute("select perception.activate_run(%s, %s, 'manual')", [mid, second])
    for r in (first, second):
        age(admin, r)
    sweep(eng)
    assert (state(admin, first), state(admin, second)) == ("kept", "kept")


def test_an_expired_run_is_not_offered_by_the_cache_and_cannot_be_shown(eng, admin):
    mid = seed_match(eng_pg(eng))
    assert drive(eng, new_run(eng, mid)) == "succeeded"  # the shown one
    old = new_run(eng, mid, mock={"seed": 7})
    assert drive(eng, old) == "succeeded"
    own = {r[0] for r in admin.execute("select stage from perception.stage_run where run_id=%s and artifact_prefix like %s",
                                       [old, f"runs/{old}/%"])}
    age(admin, old)
    sweep(eng)
    assert state(admin, old) == "expired"
    with pytest.raises(psycopg.Error) as e:
        admin.execute("select perception.activate_run(%s, %s, 'manual')", [mid, old])
    assert e.value.sqlstate == "AF004"
    again = new_run(eng, mid, mock={"seed": 7})
    assert drive(eng, again) == "succeeded"
    recomputed = {r[0] for r in admin.execute(
        "select stage from perception.stage_run where run_id=%s and artifact_prefix like %s", [again, f"runs/{again}/%"])}
    assert recomputed == own


def test_a_run_that_took_a_stage_at_the_last_moment_keeps_the_files(eng, admin):
    """The dispatcher has found the stage, then the run expires, then the dispatcher commits."""
    mid = seed_match(eng_pg(eng))
    old = failed_run(eng, mid)
    age(admin, old)
    late = new_run(eng, mid, mock={"seed": 3})
    probe = admin.execute("select artifact_prefix from perception.stage_run where run_id=%s and stage='probe'", [old]).fetchone()[0]
    with psycopg.connect(eng.settings.database_url) as reuse:
        reuse.execute("update perception.stage_run set status='succeeded', artifact_prefix=%s where run_id=%s and stage='probe'",
                      [probe, late])
        sweep(eng)
        assert state(admin, old) == "expired"
        reuse.commit()
    grace_is_over(admin, old)
    sweep(eng)
    assert state(admin, old) == "kept" and eng.store.list(probe)


def test_an_activation_at_the_same_time_wins_or_is_refused(eng, admin):
    mid = seed_match(eng_pg(eng))
    assert drive(eng, new_run(eng, mid)) == "succeeded"  # the shown one
    old = new_run(eng, mid, mock={"seed": 9})
    assert drive(eng, old) == "succeeded"
    age(admin, old)
    with psycopg.connect(admin.info.dsn, password=admin.info.password) as c:
        c.execute("select perception.activate_run(%s, %s, 'manual')", [mid, old])  # not committed: it holds the lock
        t = threading.Thread(target=sweep, args=(eng,))
        t.start()
        t.join(0.5)
        assert t.is_alive()
        c.commit()
        t.join(10)
    assert state(admin, old) == "kept"


def eng_pg(eng):
    return lambda role: eng.settings.database_url.replace("pipeline_rw", role)

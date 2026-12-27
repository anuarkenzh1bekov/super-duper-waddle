import psycopg
import pytest
from psycopg.types.json import Jsonb

from af_agent.model import EventFilter
from af_agent.pg_backend import PgBackend
from af_agent.planner import Answer
from af_agent.store import PgStore
from af_agent.toolbox import ToolBox
from af_common.db import Database
from af_common.ids import new_id
from tests.helpers import drive, make_engine, new_run, seed_match

pytestmark = pytest.mark.db


@pytest.fixture
def setup(pg, tmp_path):
    eng = make_engine(pg, tmp_path)
    mid = seed_match(pg)
    drive(eng, new_run(eng, mid))
    agent_db = Database(pg("agent_ro"), min_size=1, max_size=2)
    agent_db.open()
    yield eng, mid, agent_db
    agent_db.close()
    eng.db.close()


def test_backend_reads_the_active_run_through_read_views(setup):
    eng, mid, agent_db = setup
    be = PgBackend(agent_db, mid)
    assert be.sport == "football" and be.pitch_length_cm == 10500
    with eng.db.tx() as conn:
        n = conn.execute("select count(*) n from perception.event where match_id=%s", [mid]).fetchone()["n"]
    assert len(be.events()) == n > 0
    assert {"pass", "shot"} <= set(be.event_types())
    assert [p.period_no for p in be.periods()] == [1, 2]
    assert be.team_state("A", 5_500) is not None
    assert be.metrics("possession_share", "team", "A", 10)


def test_toolbox_runs_on_the_postgres_backend(setup):
    _, mid, agent_db = setup
    tb = ToolBox(PgBackend(agent_db, mid))
    d = tb.describe_data().data
    assert d["event_counts"] and d["zones"]
    r = tb.aggregate(EventFilter(), group_by="team_side")
    assert sum(r.data["rows"].values()) == r.data["total"]


def test_other_matches_are_invisible_to_the_backend(setup, pg):
    _, mid, agent_db = setup
    with pytest.raises(LookupError):
        _ = PgBackend(agent_db, new_id()).sport
    # the same role with a scope for another match returns no events of this one
    other = seed_match(pg)
    assert PgBackend(agent_db, other).events() == []


def test_correction_version_changes_when_a_correction_is_applied(setup, pg):
    eng, mid, agent_db = setup
    before = PgBackend(agent_db, mid).correction_version()
    be = PgBackend(agent_db, mid)
    ev = be.events()[0]
    with psycopg.connect(pg("api_rw"), autocommit=True) as c:
        run_id = c.execute("select run_id from perception.active_run where match_id=%s", [mid]).fetchone()[0]
        c.execute("insert into core.correction (match_id, run_id, target_kind, target_id, action, payload) "
                  "values (%s,%s,'event',%s,'delete','{}')", [mid, run_id, int(ev.ref.split(":")[1])])
    assert PgBackend(agent_db, mid).correction_version() != before


def test_backend_knows_our_team_and_the_metrics(setup):
    _, mid, agent_db = setup
    d = ToolBox(PgBackend(agent_db, mid)).describe_data().data
    assert d["our_side"] in ("A", "B")
    assert {"possession_share", "pass_accuracy"} <= {m["name"] for m in d["metrics"]}


def test_version_changes_when_an_edited_event_is_edited_again(setup, pg):
    _, mid, agent_db = setup
    ev = PgBackend(agent_db, mid).events()[0]
    seen = [PgBackend(agent_db, mid).correction_version()]
    with psycopg.connect(pg("api_rw"), autocommit=True) as c:
        run_id = c.execute("select run_id from perception.active_run where match_id=%s", [mid]).fetchone()[0]
        for payload in ('{"team_side": "A"}', '{"team_side": "B"}'):
            c.execute("insert into core.correction (match_id, run_id, target_kind, target_id, action, payload) "
                      "values (%s,%s,'event',%s,'edit',%s)", [mid, run_id, int(ev.ref.split(":")[1]), payload])
            seen.append(PgBackend(agent_db, mid).correction_version())
    assert len(set(seen)) == 3


def test_answers_are_stored_with_warnings_and_lost_ones_are_closed(setup, pg):
    _, mid, agent_db = setup
    store = PgStore(agent_db)
    store.fail_stale(older_than_s=0)  # what earlier tests left in this database
    done, lost, fresh = (store.create(mid, "q", None) for _ in range(3))
    store.finish(mid, done, Answer("answered", kind="descriptive", text="t", text_source="template",
                              warnings=[{"code": "step_failed"}]))
    with psycopg.connect(pg(), autocommit=True) as c:
        c.execute("update agent.hypothesis set created_at = now() - interval '10 minutes' where id = any(%s::uuid[])",
                  [[lost, done]])
        assert store.fail_stale(older_than_s=300) == 1
        rows = {str(r[0]): r[1:] for r in c.execute(
            "select id, status, warnings, error->>'code' from agent.hypothesis where match_id=%s", [mid])}
        assert rows[done] == ("done", [{"code": "step_failed"}], None)
        assert rows[lost][0] == "failed" and rows[lost][2] == "agent_restarted" and rows[fresh][0] == "running"
    assert store.fail_stale(older_than_s=0) == 1  # at startup nothing can be in progress


def _metrics(pg, mid, name, rows):
    with psycopg.connect(pg(), autocommit=True) as c:
        run_id = c.execute("select run_id from perception.active_run where match_id=%s", [mid]).fetchone()[0]
        for i, (scope, side) in enumerate(rows):
            c.execute("insert into perception.metric (run_id, match_id, name, scope, team_side, t_start_ms, t_end_ms,"
                      " value, unit, n_samples) values (%s,%s,%s,%s,%s,%s,%s,1,'%%',1)",
                      [run_id, mid, name, scope, side, i * 1000, i * 1000 + 1000])


def test_a_metric_filter_is_applied_before_the_row_limit(setup, pg):
    """Rows of team A must not push team B out of the answer, and a cut answer says that it is cut."""
    _, mid, agent_db = setup
    _metrics(pg, mid, "pass_accuracy", [("team", "A")] * 250 + [("team", "B")] * 3)
    tb = ToolBox(PgBackend(agent_db, mid))
    b = tb.get_metric("pass_accuracy", team_side="B")
    assert b.n >= 3 and {r["team_side"] for r in b.data["rows"]} == {"B"} and not b.truncated
    a = tb.get_metric("pass_accuracy", team_side="A")
    assert a.n == len(a.data["rows"]) == 200 and a.truncated and a.warnings == ["more_found_than_listed"]


def test_version_follows_attributes_and_periods(setup, pg):
    _, mid, agent_db = setup
    ev = next(e for e in PgBackend(agent_db, mid).events() if e.type_code == "shot")
    seen = [PgBackend(agent_db, mid).correction_version()]
    with psycopg.connect(pg("api_rw"), autocommit=True) as c:
        run_id = c.execute("select run_id from perception.active_run where match_id=%s", [mid]).fetchone()[0]
        c.execute("insert into core.correction (match_id, run_id, target_kind, target_id, action, payload) "
                  "values (%s,%s,'event',%s,'edit',%s)", [mid, run_id, int(ev.ref.split(":")[1]),
                  Jsonb({"attrs": {**ev.attrs, "on_target": not ev.attrs["on_target"]}})])
        seen.append(PgBackend(agent_db, mid).correction_version())
    with psycopg.connect(pg(), autocommit=True) as c:
        c.execute("update perception.run_period set t_end_ms = t_end_ms - 1000 where run_id=%s and period_no=2", [run_id])
        seen.append(PgBackend(agent_db, mid).correction_version())
    assert len(set(seen)) == 3


def _same_data(pgb):
    """The memory backend with exactly the rows the Postgres backend reads for this match."""
    from tests.agent_fakes import MemoryBackend

    mid = pgb.match_id
    metrics = [m for name in pgb.metric_names() for m in pgb.metrics(name["name"], None, None, 100_000)]
    state = {
        (r["team_side"], r["t_ms"]): r
        for r in pgb._q(
            "select team_side, t_ms, centroid_x_cm, centroid_y_cm, def_line_cm, width_cm, depth_cm, hull_area_cm2, "
            "n_tracked, possession_side from read.team_state where match_id = %s",
            [mid],
        )
    }
    return MemoryBackend(
        sport=pgb.sport,
        events_=pgb.events(),
        periods_=pgb.periods(),
        pitch_length_cm=pgb.pitch_length_cm,
        pitch_width_cm=pgb.pitch_width_cm,
        event_types_=pgb.event_types(),
        metrics_=metrics,
        team_state_=state,
        version=pgb.correction_version(),
        our_side=pgb.our_side,
    )


def test_the_memory_and_the_postgres_backend_give_the_same_answers(setup):
    """The same calls on the same data give the same results, down to the data of every row."""
    from af_agent.model import CohortSpec, Predicate
    from af_agent.toolbox import ToolBox

    _, mid, agent_db = setup
    pgb = PgBackend(agent_db, mid)
    mem = _same_data(pgb)
    group = CohortSpec(
        trigger=EventFilter(types=["possession_loss"], team_side="A"),
        predicate=Predicate(type_code="shot", within_ms=10_000, team="opponent"),
    )
    baseline = CohortSpec(
        trigger=EventFilter(types=["possession_loss"], team_side="B"),
        predicate=Predicate(type_code="shot", within_ms=10_000, team="opponent"),
    )
    calls = [
        lambda t: t.describe_data(),
        lambda t: t.aggregate(EventFilter(types=["shot"]), group_by="team_side"),
        lambda t: t.aggregate(EventFilter(), op="share", group_by="type_code"),
        lambda t: t.rate(group),
        lambda t: t.compare_cohorts(group, baseline),
        lambda t: t.list_events(EventFilter(types=["pass"]), order_by="confidence", limit=20),
        lambda t: t.to_clips(EventFilter(types=["shot"]), limit=5),
        lambda t: t.state_at_events(EventFilter(types=["shot"]), field="width_cm"),
        lambda t: t.get_metric("possession_share"),
        lambda t: t.get_metric("possession_share", scope="team", team_side="A"),
    ]
    for call in calls:
        assert call(ToolBox(pgb)).as_dict() == call(ToolBox(mem)).as_dict()


def test_consent_and_pending_recalculation_are_read_fresh(setup, pg):
    """The cached context can be older than the last withdrawal: the consent is read again on every call."""
    _, mid, agent_db = setup
    be = PgBackend(agent_db, mid)
    assert be.processing_allowed() is True and be.metrics_pending() is False and be.synthetic is True
    assert PgBackend(agent_db, new_id()).processing_allowed() is False  # no row for this scope: not allowed
    with psycopg.connect(pg(), autocommit=True) as c:
        run_id = c.execute("select run_id from perception.active_run where match_id=%s", [mid]).fetchone()[0]
        c.execute(
            "insert into perception.metrics_refresh (run_id, match_id, version, done_version) values (%s,%s,2,1)"
            " on conflict (run_id) do update set version = 2, done_version = 1",
            [run_id, mid],
        )
    assert be.metrics_pending() is True  # read again although the context was read before


def test_a_withdrawal_is_seen_by_the_same_backend_at_once(setup, pg):
    """The context of the backend is cached; the consent is not. A withdrawal during an answer must stop it."""
    _, mid, agent_db = setup
    be = PgBackend(agent_db, mid)
    assert be.processing_allowed() is True
    with psycopg.connect(pg("api_rw"), autocommit=True) as c:
        c.execute("select core.withdraw_consent(%s,'{processing}','x',null,'x')", [mid])
    assert be.processing_allowed() is False


def test_a_closed_question_stays_closed_in_the_database(setup, pg):
    _, mid, agent_db = setup
    store = PgStore(agent_db)
    hid = store.create(mid, "q", None)
    assert store.fail(mid, hid, "agent_restarted") is True
    assert store.finish(mid, hid, Answer("answered", kind="descriptive", text="late text")) is False
    with psycopg.connect(pg(), autocommit=True) as c:
        status, text = c.execute("select status, answer_text from agent.hypothesis where id=%s", [hid]).fetchone()
    assert status == "failed" and text is None


def test_the_comparisons_of_a_match_are_counted_once_each(setup, pg):
    _, mid, agent_db = setup
    store, be = PgStore(agent_db), PgBackend(agent_db, mid)

    def compare(n, **kw):
        result = {"tool": "compare_cohorts", "args": {"group": {"n": n}, "baseline": {}}, "data": {"reason": "inconclusive"}} | kw
        hid = store.create(str(mid), "q", None)
        assert store.finish(str(mid), hid, Answer(status="answered", text="t", results={f"r{n}": result}))

    assert be.earlier_comparisons({}) == 0
    for n in (1, 2, 2, 3):
        compare(n)
    compare(4, data={"reason": "few_episodes"})  # nothing was compared
    compare(5, tool="aggregate")
    store.create(str(mid), "not answered yet", None)
    assert be.earlier_comparisons({"group": {"n": 9}, "baseline": {}}) == 3
    assert be.earlier_comparisons({"group": {"n": 2}, "baseline": {}}) == 2  # this question again is not another one
    assert PgBackend(agent_db, seed_match(pg)).earlier_comparisons({}) == 0

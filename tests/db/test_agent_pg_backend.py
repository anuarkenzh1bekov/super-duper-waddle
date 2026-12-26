import psycopg
import pytest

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
    assert be.metrics("possession_share", "team", "A")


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
    ev = next(e for e in PgBackend(agent_db, mid).events() if e.type_code == "pass")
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
    done, lost, fresh = (store.create(mid, "q", None) for _ in range(3))
    store.finish(done, Answer("answered", kind="descriptive", text="t", text_source="template",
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

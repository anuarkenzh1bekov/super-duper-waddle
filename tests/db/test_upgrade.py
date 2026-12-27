"""New migrations on a database that already has matches, runs and corrections."""

import json
import shutil
import uuid

import psycopg
import pytest

from af_common.db import Database
from af_common.ids import new_id
from af_common.migrate import LOGIN_ROLES, default_migrations_dir, migrate
from af_pipeline.derived import refresh_metrics
from af_sports.registry import sync_registry
from tests.conftest import PG_ADMIN_DSN, ROLE_PASSWORD

pytestmark = pytest.mark.db


def test_an_applied_migration_cannot_be_edited(tmp_path):
    files = sorted(default_migrations_dir().glob("*.sql"))
    for f in files[:3]:
        shutil.copy(f, tmp_path)
    name = f"af_sum_{uuid.uuid4().hex[:8]}"
    dsn = psycopg.conninfo.make_conninfo(PG_ADMIN_DSN, dbname=name)
    with psycopg.connect(PG_ADMIN_DSN, autocommit=True) as c:
        c.execute(f"create database {name}")
        try:
            migrate(dsn, migrations_dir=tmp_path)
            with psycopg.connect(dsn, autocommit=True) as db:  # a database from before the checksums
                db.execute("alter table public.af_schema_migrations drop column checksum")
            assert migrate(dsn, migrations_dir=tmp_path) == []
            edited = tmp_path / files[1].name
            text = edited.read_text(encoding="utf-8")
            edited.write_bytes(text.replace("\n", "\r\n").encode())  # another checkout, the same migration
            assert migrate(dsn, migrations_dir=tmp_path) == []
            edited.write_text(text + "\nselect 1;\n", encoding="utf-8")
            shutil.copy(files[3], tmp_path)
            with pytest.raises(RuntimeError, match=files[1].stem):
                migrate(dsn, migrations_dir=tmp_path)
            with psycopg.connect(dsn, autocommit=True) as db:  # and nothing new was applied on top of it
                assert db.execute("select count(*) from public.af_schema_migrations").fetchone()[0] == 3
            edited.write_text(text, encoding="utf-8")
            assert migrate(dsn, migrations_dir=tmp_path) == [files[3].stem]
        finally:
            c.execute(f"drop database {name} with (force)")


def test_a_changed_view_is_applied_again_and_an_unchanged_one_is_not(tmp_path):
    versions, repeatable = tmp_path / "versions", tmp_path / "repeatable"
    shutil.copytree(default_migrations_dir(), versions)
    shutil.copytree(default_migrations_dir().parent / "repeatable", repeatable)
    name = f"af_rep_{uuid.uuid4().hex[:8]}"
    dsn = psycopg.conninfo.make_conninfo(PG_ADMIN_DSN, dbname=name)
    with psycopg.connect(PG_ADMIN_DSN, autocommit=True) as c:
        c.execute(f"create database {name}")
        try:
            applied = migrate(dsn, migrations_dir=versions)
            files = [f"repeatable/{p.stem}" for p in sorted(repeatable.glob("*.sql"))]
            assert files and applied[-len(files):] == files  # after the versions: they use what those create
            assert migrate(dsn, migrations_dir=versions) == []
            view = repeatable / "match_context.sql"
            view.write_text(view.read_text(encoding="utf-8").replace("as processing_allowed", "as processing_allowed, 7 as n"),
                            encoding="utf-8")
            assert migrate(dsn, migrations_dir=versions) == ["repeatable/match_context"]
            assert migrate(dsn, migrations_dir=versions) == []
            with psycopg.connect(dsn) as db:
                assert db.execute("select n from read.match_context").description[0].name == "n"
        finally:
            c.execute(f"drop database {name} with (force)")


@pytest.fixture(params=[5])
def old_db(request, tmp_path):
    """A database at an older version (0005 unless a test asks for another one). Returns its DSN and a function that
    applies the rest."""
    old = sorted(default_migrations_dir().glob("*.sql"))[:request.param]
    for f in old:
        shutil.copy(f, tmp_path)
    name = f"af_old_{uuid.uuid4().hex[:8]}"
    passwords = {r: ROLE_PASSWORD for r in LOGIN_ROLES}
    with psycopg.connect(PG_ADMIN_DSN, autocommit=True) as c:
        c.execute(f"create database {name}")
        dsn = psycopg.conninfo.make_conninfo(PG_ADMIN_DSN, dbname=name)
        try:
            assert migrate(dsn, passwords=passwords, migrations_dir=tmp_path)[-1] == old[-1].stem
            yield dsn, lambda: migrate(dsn, passwords=passwords)
        finally:
            c.execute(f"drop database {name} with (force)")


def test_corrections_made_before_the_upgrade_reach_events_and_metrics(old_db):
    dsn, upgrade = old_db
    mid, run = new_id(), new_id()
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute("insert into core.match (id, sport, title, pitch_length_cm, pitch_width_cm)"
                  " values (%s,'football','old match',10500,6800)", [mid])
        c.execute("insert into perception.run (id, match_id, status, config_hash) values (%s,%s,'succeeded','h')",
                  [run, mid])
        c.execute("insert into perception.active_run (match_id, run_id, mode) values (%s,%s,'auto')", [mid, run])
        sync_registry(c)
        ids = [c.execute("insert into perception.event (run_id, match_id, sport, type_code, t_ms, team_side, outcome,"
                         " confidence) values (%s,%s,'football','pass',%s,'A','success',0.5) returning id",
                         [run, mid, t]).fetchone()[0] for t in (1000, 2000)]
        c.execute("insert into perception.metric (run_id, match_id, name, scope, team_side, value, unit, n_samples)"
                  " values (%s,%s,'pass_accuracy','team','A',100,'%%',2)", [run, mid])
        for payload in ({"outcome": "fail"}, {"x_cm": 700}):  # two edits of one event
            c.execute("insert into core.correction (match_id, run_id, target_kind, target_id, action, payload)"
                      " values (%s,%s,'event',%s,'edit',%s)", [mid, run, ids[0], json.dumps(payload)])

    assert upgrade()[0] == "0006_hardening"

    db = Database(psycopg.conninfo.make_conninfo(dsn, user="pipeline_rw", password=ROLE_PASSWORD), max_size=2)
    db.open()
    try:
        assert refresh_metrics(db) == 1
        with db.tx([mid]) as c:
            first = c.execute("select outcome, x_cm from read.events_effective where event_id=%s", [ids[0]]).fetchone()
            value = c.execute("select value from perception.metric where run_id=%s and name='pass_accuracy'"
                              " and team_side='A'", [run]).fetchone()["value"]
        assert (first["outcome"], first["x_cm"], value) == ("fail", 700, 50)
    finally:
        db.close()


@pytest.mark.parametrize("old_db", [7, 11], indirect=True)
def test_a_database_in_use_keeps_its_runs_and_marks_them_as_synthetic(old_db):
    """All stages were placeholders before 0012, so everything computed by then was made up."""
    dsn, upgrade = old_db
    mid, run = new_id(), new_id()
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute("insert into core.match (id, sport, title) values (%s,'football','old match')", [mid])
        c.execute("insert into core.consent_record (match_id, terms_version, scope, accepted_by, has_minors)"
                  " values (%s,'v1','{filming,processing}','Coach',true)", [mid])  # the api refused it, but it is history
        c.execute("insert into perception.run (id, match_id, status, config_hash) values (%s,%s,'succeeded','h')",
                  [run, mid])
        c.execute("insert into perception.active_run (match_id, run_id, mode) values (%s,%s,'auto')", [mid, run])
        sync_registry(c)
        c.execute("insert into perception.event (run_id, match_id, sport, type_code, t_ms, team_side, x_cm, attrs, confidence)"
                  " values (%s,%s,'football','pass',1000,'B',700,'{}',0.5)", [run, mid])
    upgrade()
    with psycopg.connect(dsn) as c:
        c.execute("select set_config('app.match_ids', %s, true)", [str(mid)])
        assert c.execute("select synthetic, pending_recalculation, processing_allowed from read.match_context").fetchone() \
            == (True, False, True)
        # a run without any periods still takes the usual direction
        assert c.execute("select x_att_cm from read.events_effective").fetchone() == (9800,)
        assert c.execute("select to_regclass('perception.model_version')").fetchone() == (None,)


@pytest.mark.parametrize("old_db", [12], indirect=True)
def test_questions_and_results_from_before_0013_stay_readable(old_db):
    """0013 puts row rights on the questions and drops columns that the views named."""
    dsn, upgrade = old_db
    mid, run, asked, answered = (new_id() for _ in range(4))
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute("insert into core.match (id, sport, title) values (%s,'football','old match')", [mid])
        c.execute("insert into perception.run (id, match_id, status, config_hash) values (%s,%s,'succeeded','h')", [run, mid])
        c.execute("insert into perception.active_run (match_id, run_id, mode) values (%s,%s,'auto')", [mid, run])
        c.execute("insert into perception.stage_run (run_id, stage, queue, status) values (%s,'probe','cpu','running')", [run])
        c.execute("insert into perception.metric (run_id, match_id, name, scope, team_side, value, unit, n_samples)"
                  " values (%s,%s,'pass_accuracy','team','A',70,'%%',2)", [run, mid])
        c.execute("insert into perception.clip (run_id, match_id, kind, t_start_ms, t_end_ms, reason_code)"
                  " values (%s,%s,'review_moment',0,5000,'x')", [run, mid])
        c.execute("insert into agent.hypothesis (id, match_id, question, status) values (%s,%s,'q','running'), (%s,%s,'q','done')",
                  [asked, mid, answered, mid])
    assert upgrade()[0] == "0013_review_fixes_2"

    def as_role(role):
        return psycopg.connect(psycopg.conninfo.make_conninfo(dsn, user=role, password=ROLE_PASSWORD))

    with as_role("api_rw") as c:
        assert c.execute("select count(*) from agent.hypothesis").fetchone() == (2,)
    with as_role("agent_ro") as c:
        assert c.execute("select count(*) from agent.hypothesis").fetchone() == (0,)
        assert c.execute("select agent.close_stale(0)").fetchone() == (1,)  # the restart after the upgrade
        c.execute("select set_config('app.match_ids', %s, true)", [str(mid)])
        assert dict(c.execute("select id, status from agent.hypothesis").fetchall()) == {asked: "failed", answered: "done"}
        assert c.execute("select value from read.metrics_effective").fetchall() == [(70,)]
        assert c.execute("select t_end_ms from read.clips").fetchall() == [(5000,)]
    with as_role("pipeline_rw") as c:
        assert c.execute("select outages, first_outage_at from perception.stage_run").fetchall() == [(0, None)]
        assert c.execute("select core.lock_match(%s, true)", [mid]).fetchone() == (True,)

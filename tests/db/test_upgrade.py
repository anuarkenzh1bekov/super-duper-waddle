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


@pytest.fixture
def old_db(tmp_path):
    """A database at version 0005. Returns its DSN and a function that applies the rest."""
    for f in sorted(default_migrations_dir().glob("*.sql"))[:5]:
        shutil.copy(f, tmp_path)
    name = f"af_old_{uuid.uuid4().hex[:8]}"
    passwords = {r: ROLE_PASSWORD for r in LOGIN_ROLES}
    with psycopg.connect(PG_ADMIN_DSN, autocommit=True) as c:
        c.execute(f"create database {name}")
        dsn = psycopg.conninfo.make_conninfo(PG_ADMIN_DSN, dbname=name)
        try:
            assert migrate(dsn, passwords=passwords, migrations_dir=tmp_path)[-1] == "0005_agent"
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

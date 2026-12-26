"""Permission matrix: each test connects AS the role it checks."""

import uuid
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest

from af_common.db import Database
from af_common.ids import new_id
from af_common.migrate import LOGIN_ROLES, migrate
from tests.conftest import PG_ADMIN_DSN, ROLE_PASSWORD
from tests.helpers import seed_match

pytestmark = pytest.mark.db


def conn(pg, role):
    return psycopg.connect(pg(role), autocommit=True)


def denied(c, sql, args=None):
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        c.execute(sql, args or [])


def test_api_cannot_delete_match_directly(pg):
    mid = seed_match(pg)
    with conn(pg, "api_rw") as c:
        denied(c, "delete from core.match where id=%s", [mid])
        c.execute("select core.delete_match(%s, 'test')", [mid])  # calling it through the function is allowed
        assert c.execute("select count(*) from core.match where id=%s", [mid]).fetchone()[0] == 0


def test_pipeline_cannot_write_core_or_active_run(pg):
    mid = seed_match(pg)
    with conn(pg, "pipeline_rw") as c:
        denied(c, "insert into core.match (id, sport, title) values (%s,'football','x')", [new_id()])
        denied(c, "update core.video_asset set status='ready' where match_id=%s", [mid])
        denied(c, "insert into perception.active_run (match_id, run_id, mode) values (%s,%s,'auto')",
               [mid, new_id()])
        denied(c, "delete from core.correction")


def test_api_cannot_write_perception(pg):
    with conn(pg, "api_rw") as c:
        denied(c, "insert into perception.model_version (kind,name,version) values ('a','b','c')")
        denied(c, "update perception.run set status='failed'")
        denied(c, "insert into perception.active_run (match_id, run_id, mode) values (%s,%s,'auto')",
               [new_id(), new_id()])


def test_agent_ro_sees_only_read_schema(pg):
    mid = seed_match(pg)
    with conn(pg, "agent_ro") as c:
        for t in ("core.match", "core.correction", "perception.event", "perception.run", "core.session",
                  "core.share_link"):
            denied(c, f"select * from {t}")
        denied(c, "insert into core.match (id, sport, title) values (%s,'football','x')", [new_id()])
        denied(c, "select core.delete_match(%s, 'x')", [mid])
        denied(c, "select perception.activate_run(%s, %s, 'manual')", [mid, new_id()])


def test_agent_sees_nothing_without_scope_and_only_listed_matches(pg):
    a, b = seed_match(pg), seed_match(pg)
    with conn(pg, "agent_ro") as c:
        q = "select match_id from read.match_context"
        assert c.execute(q).fetchall() == []  # nothing by default
        with c.transaction():
            c.execute("select set_config('app.match_ids', %s, true)", [str(a)])
            assert {r[0] for r in c.execute(q).fetchall()} == {a}
        with c.transaction():
            c.execute("select set_config('app.match_ids', %s, true)", [f"{a},{b}"])
            assert {r[0] for r in c.execute(q).fetchall()} == {a, b}
        assert c.execute(q).fetchall() == []  # the setting applied only inside the transaction
        with c.transaction():
            c.execute("select set_config('app.match_ids', '*', true)")
            assert c.execute(q).fetchall() == []  # the wildcard does not work for the agent
        with c.transaction():
            c.execute("select set_config('app.match_ids', '', true)")
            assert c.execute(q).fetchall() == []


def test_wildcard_works_for_api_and_eval_only(pg):
    mid = seed_match(pg)
    for role, expect in (("api_rw", True), ("eval_rw", True), ("agent_ro", False)):
        with conn(pg, role) as c:
            with c.transaction():
                c.execute("select set_config('app.match_ids', '*', true)")
                ids = {r[0] for r in c.execute("select match_id from read.match_context").fetchall()}
                assert (mid in ids) is expect, role


def test_functions_not_executable_by_public_roles(pg):
    with conn(pg, "metrics_ro") as c:
        denied(c, "select core.delete_match(%s, 'x')", [new_id()])
        denied(c, "select read.allowed_matches()")
        denied(c, "select * from read.match_context")
        denied(c, "select * from core.match")
    with conn(pg, "eval_rw") as c:
        denied(c, "select core.delete_match(%s, 'x')", [new_id()])


def test_security_definer_functions_have_pinned_search_path_and_safe_owner(pg):
    with conn(pg, None) as c:
        rows = c.execute(
            "select p.oid::regprocedure::text, p.proconfig, r.rolsuper, r.rolcanlogin"
            " from pg_proc p join pg_namespace n on n.oid=p.pronamespace join pg_roles r on r.oid=p.proowner"
            " where p.prosecdef and n.nspname in ('core','perception')").fetchall()
    assert len(rows) == 9
    for sig, cfg, is_super, can_login in rows:
        assert cfg and any(x.startswith("search_path=") for x in cfg), sig
        assert not is_super and not can_login, sig


def test_correction_requires_target_unless_add(pg):
    mid = seed_match(pg)
    with conn(pg, "api_rw") as c:
        with pytest.raises(psycopg.errors.CheckViolation):
            c.execute("insert into core.correction (match_id, run_id, target_kind, action)"
                      " values (%s,%s,'event','delete')", [mid, new_id()])


def test_migrations_are_idempotent(pg):
    from af_common.migrate import migrate
    assert migrate(pg(None)) == []


def test_agent_role_writes_only_the_agent_schema_and_api_only_reads_it(pg):
    mid = seed_match(pg)
    hid = new_id()
    with conn(pg, "agent_ro") as c:
        c.execute("insert into agent.hypothesis (id, match_id, question) values (%s,%s,'q')", [hid, mid])
        c.execute("update agent.hypothesis set status='done' where id=%s", [hid])
        denied(c, "delete from agent.hypothesis where id=%s", [hid])
    with conn(pg, "api_rw") as c:
        assert c.execute("select status from agent.hypothesis where id=%s", [hid]).fetchone()[0] == "done"
        denied(c, "update agent.hypothesis set status='failed' where id=%s", [hid])
        denied(c, "insert into agent.hypothesis (id, match_id, question) values (%s,%s,'q')", [new_id(), mid])
    with conn(pg, "metrics_ro") as c:
        denied(c, "select * from agent.hypothesis")


def test_a_restart_of_the_database_is_not_noticed_by_the_next_request(pg):
    """The pool keeps connections that died with the server; a request must get a working one."""
    db = Database(pg("api_rw"), min_size=2, max_size=2)
    db.open()
    try:
        assert db.check()
        with psycopg.connect(pg(), autocommit=True) as c:
            c.execute("select pg_terminate_backend(pid) from pg_stat_activity where usename='api_rw'"
                      " and datname = current_database()")
        assert db.check() and db.check()
    finally:
        db.close()


def test_migrations_of_several_databases_can_run_at_the_same_time():
    def one(_):
        name = f"af_par_{uuid.uuid4().hex[:8]}"
        with psycopg.connect(PG_ADMIN_DSN, autocommit=True) as c:
            c.execute(f"create database {name}")
            try:
                dsn = psycopg.conninfo.make_conninfo(PG_ADMIN_DSN, dbname=name)
                return migrate(dsn, passwords={r: ROLE_PASSWORD for r in LOGIN_ROLES})
            finally:
                c.execute(f"drop database {name} with (force)")

    with ThreadPoolExecutor(6) as pool:
        assert all(len(done) >= 6 for done in pool.map(one, range(12)))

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
        denied(c, "update perception.run set status='failed'")
        denied(c, "insert into perception.active_run (match_id, run_id, mode) values (%s,%s,'auto')",
               [new_id(), new_id()])


def test_consent_records_cannot_be_edited_and_minors_need_their_guardians(pg):
    mid = seed_match(pg)
    add = ("insert into core.consent_record (match_id, terms_version, scope, accepted_by, has_minors, guardian_consent)"
           " values (%s,'v1','{filming}','Coach',true,%s)")
    with conn(pg, "api_rw") as c:
        denied(c, "update core.consent_record set scope='{training}' where match_id=%s", [mid])
        denied(c, "delete from core.consent_record where match_id=%s", [mid])
        c.execute(add, [mid, True])
        with pytest.raises(psycopg.errors.CheckViolation):  # the rule holds without the api too
            c.execute(add, [mid, False])
        c.execute("select core.delete_match(%s, 'test')", [mid])  # with their match they do go away
        assert c.execute("select count(*) from core.consent_record where match_id=%s", [mid]).fetchone()[0] == 0


def test_the_agent_learns_whether_a_match_may_be_processed_only_through_its_view(pg):
    mid = seed_match(pg)
    with conn(pg, "api_rw") as api, conn(pg, "agent_ro") as agent:
        def allowed():
            with agent.transaction():
                agent.execute("select set_config('app.match_ids', %s, true)", [str(mid)])
                return agent.execute("select processing_allowed from read.match_context").fetchone()[0]

        assert allowed() is True
        api.execute("select core.withdraw_consent(%s, '{processing}', 'Parent', null, 'admin')", [mid])
        assert allowed() is False
        denied(agent, "select core.consent_scope(%s)", [mid])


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
            " where p.prosecdef and n.nspname not in ('pg_catalog','information_schema')").fetchall()
    # all schemas and no fixed number: a new function is checked as well. The list proves that the query sees them
    names = {sig.split("(")[0] for sig, *_ in rows}
    assert {"core.delete_match", "core.withdraw_consent", "perception.create_run", "perception.activate_run"} <= names
    for sig, cfg, is_super, can_login in rows:
        assert cfg and any(x.startswith("search_path=") for x in cfg), sig
        assert not is_super and not can_login, sig


def test_views_with_match_data_are_closed_and_functions_are_not_public(pg):
    """`create or replace` silently drops options that are not repeated, so the final state is checked."""
    with conn(pg, None) as c:
        options = dict(c.execute("select relname, reloptions from pg_class c join pg_namespace n on n.oid=c.relnamespace"
                                 " where n.nspname='read' and relkind='v'").fetchall())
        public = c.execute("select p.oid::regprocedure::text from pg_proc p join pg_namespace n on n.oid=p.pronamespace"
                           " where n.nspname in ('core','perception','read','agent') and p.prorettype <> 'trigger'::regtype"
                           " and has_function_privilege('metrics_ro', p.oid, 'execute')").fetchall()
    reference = {"sport_event_types", "metric_defs", "sport_zones"}
    assert {v for v, o in options.items() if "security_barrier=true" not in (o or [])} == reference
    assert public == []


def test_every_foreign_key_has_an_index(pg):
    """Without one a deletion reads the whole referencing table for every deleted row. The reference tables are left out:
    their rows are never deleted."""
    with conn(pg, None) as c:
        missing = c.execute("""
            select f.conrelid::regclass::text, f.conname from pg_constraint f
             where f.contype = 'f' and f.confrelid not in ('core.sport'::regclass, 'perception.sport_event_type'::regclass)
               and not exists (
                 select 1 from pg_index i
                  where i.indrelid = f.conrelid
                    -- a partial index will do if it leaves out only the rows that refer to nothing
                    and (i.indpred is null or pg_get_expr(i.indpred, i.indrelid) = format('(%I IS NOT NULL)', (
                      select attname from pg_attribute where attrelid = f.conrelid and attnum = f.conkey[1])))
                    and (string_to_array(i.indkey::text, ' ')::int2[])[1:cardinality(f.conkey)] @> f.conkey)""").fetchall()
    assert missing == []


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
    with conn(pg, "agent_ro") as c, c.transaction():
        c.execute("select set_config('app.match_ids', %s, true)", [str(mid)])
        c.execute("insert into agent.hypothesis (id, match_id, question) values (%s,%s,'q')", [hid, mid])
        assert c.execute("update agent.hypothesis set status='done' where id=%s", [hid]).rowcount == 1
        # an answer that was given stays as it is
        assert c.execute("update agent.hypothesis set answer_text='another one' where id=%s", [hid]).rowcount == 0
    with conn(pg, "agent_ro") as c:
        denied(c, "delete from agent.hypothesis where id=%s", [hid])
        for column in ("match_id", "question", "run_id", "created_at"):
            denied(c, f"update agent.hypothesis set {column}=null where id=%s", [hid])
    with conn(pg, "api_rw") as c:
        assert c.execute("select status from agent.hypothesis where id=%s", [hid]).fetchone()[0] == "done"
        denied(c, "update agent.hypothesis set status='failed' where id=%s", [hid])
        denied(c, "insert into agent.hypothesis (id, match_id, question) values (%s,%s,'q')", [new_id(), mid])
    with conn(pg, "metrics_ro") as c:
        denied(c, "select * from agent.hypothesis")


def test_the_agent_writes_only_about_the_match_in_its_scope(pg):
    mine, other = seed_match(pg), seed_match(pg)
    theirs = new_id()
    with conn(pg, None) as c:
        c.execute("insert into agent.hypothesis (id, match_id, question) values (%s,%s,'q')", [theirs, other])
    with conn(pg, "agent_ro") as c:
        insert = "insert into agent.hypothesis (id, match_id, question) values (%s,%s,'q')"
        for scope in ("", "*", str(mine)):
            with c.transaction():
                c.execute("select set_config('app.match_ids', %s, true)", [scope])
                assert c.execute("select count(*) from agent.hypothesis where id=%s", [theirs]).fetchone()[0] == 0
                assert c.execute("update agent.hypothesis set status='failed' where id=%s", [theirs]).rowcount == 0
            with pytest.raises(psycopg.errors.InsufficientPrivilege), c.transaction():
                c.execute("select set_config('app.match_ids', %s, true)", [scope])
                c.execute(insert, [new_id(), other])
        # what nobody works on any more is closed for all matches, by a function that can do nothing else
        c.execute("select agent.close_stale(3600)")
        with conn(pg, "api_rw") as reader:  # it is not an hour old
            assert reader.execute("select status from agent.hypothesis where id=%s", [theirs]).fetchone() == ("running",)
        assert c.execute("select agent.close_stale(0)").fetchone()[0] >= 1
    with conn(pg, "api_rw") as c:  # the api reads the questions of all matches
        assert c.execute("select status, error->>'code' from agent.hypothesis where id=%s", [theirs]).fetchone() \
            == ("failed", "agent_restarted")
        denied(c, "select agent.close_stale(0)")


def test_the_pipeline_cannot_say_which_files_are_deleted(pg):
    mid = seed_match(pg)
    with conn(pg, "api_rw") as c:
        c.execute("select core.delete_match(%s, 'test')", [mid])
    with conn(pg, "pipeline_rw") as c:
        for column, value in (("s3_prefixes", "'{matches/}'"), ("match_id", "gen_random_uuid()")):
            denied(c, f"update core.deletion_outbox set {column}={value} where match_id=%s", [mid])
        denied(c, "insert into core.deletion_outbox (match_id, s3_prefixes) values (%s, '{matches/}')", [new_id()])
        assert c.execute("update core.deletion_outbox set attempts=0 where match_id=%s", [mid]).rowcount == 1
        assert c.execute("select core.lock_match(%s), core.lock_match(%s, true)", [new_id(), new_id()]).fetchone() == (False, False)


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

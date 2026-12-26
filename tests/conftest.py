"""Shared fixtures. Tests that need a real DB are enabled by the AF_TEST_PG_DSN variable
(superuser DSN of a test Postgres 15+ cluster, for example
``host=127.0.0.1 port=54329 user=postgres dbname=postgres``); without it they are skipped."""

from __future__ import annotations

import os
import uuid

import pytest

pytest_plugins = ["tests.api_env"]
PG_ADMIN_DSN = os.environ.get("AF_TEST_PG_DSN")
ROLE_PASSWORD = "test-pw"


def pytest_collection_modifyitems(config, items):
    if PG_ADMIN_DSN:
        return
    skip = pytest.mark.skip(reason="AF_TEST_PG_DSN is not set (database tests need a Postgres cluster)")
    for item in items:
        if "db" in item.keywords:
            item.add_marker(skip)


@pytest.fixture(scope="session")
def pg():
    """Fresh DB with migrations applied. Returns a function role -> DSN."""
    import psycopg
    from psycopg import sql

    from af_common.migrate import LOGIN_ROLES, migrate

    name = f"af_test_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(PG_ADMIN_DSN, autocommit=True) as c:
        c.execute(sql.SQL("create database {}").format(sql.Identifier(name)))

    def dsn_for(role: str | None = None) -> str:
        base = psycopg.conninfo.conninfo_to_dict(PG_ADMIN_DSN)
        base["dbname"] = name
        if role:
            base["user"], base["password"] = role, ROLE_PASSWORD
        return psycopg.conninfo.make_conninfo(**base)

    migrate(dsn_for(None), passwords={r: ROLE_PASSWORD for r in LOGIN_ROLES})
    yield dsn_for
    with psycopg.connect(PG_ADMIN_DSN, autocommit=True) as c:
        c.execute(sql.SQL("drop database {} with (force)").format(sql.Identifier(name)))

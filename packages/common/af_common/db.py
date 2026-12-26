"""Postgres connection. All services use psycopg 3 with explicit SQL (the schema has
views and functions, so an ORM would only get in the way).

The match scope for ``read.*`` is set by the ``app.match_ids`` setting, **local to the transaction**
(set_config(..., true)). A session-level SET is not used because pooled connections are reused
from the pool.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

WILDCARD = "*"


def connect(dsn: str, *, autocommit: bool = False) -> psycopg.Connection:
    return psycopg.connect(dsn, row_factory=dict_row, autocommit=autocommit)


def scope_value(match_ids: Iterable[uuid.UUID | str] | str | None) -> str:
    """'*' = all matches (trusted roles only, see read.is_wildcard()); None/empty = none."""
    if match_ids is None:
        return ""
    if isinstance(match_ids, str):
        return match_ids  # already a ready value, e.g. '*'
    return ",".join(str(m) for m in match_ids)


def set_scope(conn: psycopg.Connection, match_ids: Iterable[uuid.UUID | str] | str | None) -> None:
    conn.execute("select set_config('app.match_ids', %s, true)", [scope_value(match_ids)])


class Database:
    """Thin wrapper around the connection pool."""

    def __init__(self, dsn: str, *, min_size: int = 1, max_size: int = 10) -> None:
        self._pool = ConnectionPool(
            dsn,
            min_size=min_size,
            max_size=max_size,
            kwargs={"row_factory": dict_row, "connect_timeout": 5},
            # a connection that died with a restart of the server is replaced before anybody gets it
            check=ConnectionPool.check_connection,
            timeout=5,  # while the database is away a request fails soon instead of holding a thread for long
            open=False,
        )

    def open(self) -> None:
        self._pool.open(wait=True, timeout=30)

    def close(self) -> None:
        self._pool.close()

    @contextmanager
    def tx(
        self, scope: Iterable[uuid.UUID | str] | str | None = None
    ) -> Iterator[psycopg.Connection]:
        """Transaction: commit on exit, rollback on exception."""
        with self._pool.connection() as conn:
            if scope is not None:
                set_scope(conn, scope)
            yield conn

    def check(self) -> bool:
        with self.tx() as conn:
            return conn.execute("select 1 as ok").fetchone()["ok"] == 1

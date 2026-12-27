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
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from af_common.settings import Settings

WILDCARD = "*"

Row = dict[str, Any]
Conn = psycopg.Connection[Row]


def one(cur: psycopg.Cursor[Row]) -> Row:
    """The row of a statement that always returns one (an aggregate, a function, ``insert ... returning``)."""
    row = cur.fetchone()
    if row is None:
        raise LookupError("the statement returned no row")
    return row


def connect(dsn: str, *, autocommit: bool = False) -> Conn:
    return psycopg.connect(dsn, row_factory=dict_row, autocommit=autocommit)


def scope_value(match_ids: Iterable[uuid.UUID | str] | str | None) -> str:
    """'*' = all matches (trusted roles only, see read.is_wildcard()); None/empty = none."""
    if match_ids is None:
        return ""
    if isinstance(match_ids, str):
        return match_ids  # already a ready value, e.g. '*'
    return ",".join(str(m) for m in match_ids)


def set_scope(conn: Conn, match_ids: Iterable[uuid.UUID | str] | str | None) -> None:
    conn.execute("select set_config('app.match_ids', %s, true)", [scope_value(match_ids)])


class Database:
    """Thin wrapper around the connection pool."""

    def __init__(self, dsn: str, *, min_size: int = 1, max_size: int = 10, statement_timeout_s: float = 0,
                 lock_timeout_s: float = 0) -> None:
        """The timeouts apply to every statement of the pool; 0 = none. Without them one stuck query or one forgotten
        lock holds a connection and a thread for as long as it likes."""
        self._pool: ConnectionPool[Conn] = ConnectionPool(
            dsn,
            min_size=min_size,
            max_size=max_size,
            connection_class=psycopg.Connection[Row],
            kwargs={"row_factory": dict_row, "connect_timeout": 5,
                    # A server whose host is gone does not close the connection. The first line is for a connection that waits
                    # for an answer (two hours otherwise), the second for one whose query was never received (15 minutes).
                    "keepalives_idle": 30, "keepalives_interval": 10, "keepalives_count": 3,
                    "tcp_user_timeout": 30_000,
                    "options": f"-c statement_timeout={int(statement_timeout_s * 1000)}"
                               f" -c lock_timeout={int(lock_timeout_s * 1000)}"},
            # a connection that died with a restart of the server is replaced before anybody gets it
            check=ConnectionPool.check_connection,
            timeout=5,  # while the database is away a request fails soon instead of holding a thread for long
            # The pool doubles the pause between its attempts to connect. After an outage of ten minutes it would sleep for minutes
            # more, and with it the heartbeat of a worker. Given up early, the next request starts a new attempt.
            reconnect_timeout=10,
            open=False,
        )

    @classmethod
    def of(cls, s: Settings) -> Database:
        return cls(s.database_url, min_size=s.db_pool_min, max_size=s.db_pool_max,
                   statement_timeout_s=s.db_statement_timeout_seconds, lock_timeout_s=s.db_lock_timeout_seconds)

    def open(self) -> None:
        self._pool.open(wait=True, timeout=30)

    def close(self) -> None:
        self._pool.close()

    @contextmanager
    def tx(
        self, scope: Iterable[uuid.UUID | str] | str | None = None
    ) -> Iterator[Conn]:
        """Transaction: commit on exit, rollback on exception."""
        with self._pool.connection() as conn:
            if scope is not None:
                set_scope(conn, scope)
            yield conn

    def check(self) -> bool:
        with self.tx() as conn:
            return one(conn.execute("select 1 as ok"))["ok"] == 1

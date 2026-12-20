"""Подключение к Postgres. Все сервисы работают через psycopg 3 с явным SQL (схема содержит
views и функции, ORM тут только мешал бы).

Область видимости матчей для ``read.*`` задаётся настройкой ``app.match_ids`` **локально для
транзакции** (set_config(..., true)); сессионный SET не используется, потому что соединения
из пула переиспользуются.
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
    """'*' = все матчи (только для доверенных ролей, см. read.is_wildcard()); None/пусто = ничего."""
    if match_ids is None:
        return ""
    if isinstance(match_ids, str):
        return match_ids  # уже готовое значение, например '*'
    return ",".join(str(m) for m in match_ids)


def set_scope(conn: psycopg.Connection, match_ids: Iterable[uuid.UUID | str] | str | None) -> None:
    conn.execute("select set_config('app.match_ids', %s, true)", [scope_value(match_ids)])


class Database:
    """Тонкая обёртка над пулом соединений."""

    def __init__(self, dsn: str, *, min_size: int = 1, max_size: int = 10) -> None:
        self._pool = ConnectionPool(
            dsn,
            min_size=min_size,
            max_size=max_size,
            kwargs={"row_factory": dict_row},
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
        """Транзакция: commit при выходе, rollback при исключении."""
        with self._pool.connection() as conn:
            if scope is not None:
                set_scope(conn, scope)
            yield conn

    def check(self) -> bool:
        with self.tx() as conn:
            return conn.execute("select 1 as ok").fetchone()["ok"] == 1

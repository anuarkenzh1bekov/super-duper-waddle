from __future__ import annotations

from typing import Any

from psycopg.types.json import Jsonb

from af_common.db import Conn, Row


def lock(conn: Conn, principal: str, endpoint: str, key: str) -> None:
    """Requests with the same key go one after another: the second one waits for the commit of the first."""
    conn.execute("select pg_advisory_xact_lock(hashtextextended(%s, 0))", [f"{principal}|{endpoint}|{key}"])


def get(conn: Conn, principal: str, endpoint: str, key: str) -> Row | None:
    return conn.execute("select request_hash, status_code, response from core.idempotency_key"
                        " where principal=%s and key=%s and endpoint=%s", [principal, key, endpoint]).fetchone()


def save(conn: Conn, principal: str, endpoint: str, key: str, *, request_hash: str, status_code: int,
         response: dict[str, Any]) -> None:
    conn.execute(
        "insert into core.idempotency_key (principal, key, endpoint, request_hash, status_code, response)"
        " values (%s,%s,%s,%s,%s,%s)", [principal, key, endpoint, request_hash, status_code, Jsonb(response)])

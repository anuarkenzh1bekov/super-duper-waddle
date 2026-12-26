"""Writes to the run event journal (the SSE source)."""

from __future__ import annotations

import uuid
from typing import Any

import psycopg
from psycopg.types.json import Jsonb


def lock_run(conn: psycopg.Connection, run_id: uuid.UUID | str) -> str | None:
    """Lock the run row and return its status (None = the run was deleted).

    Every transaction that changes stages of a run takes this lock FIRST. That gives one lock order (run, then
    stage_run), and event ids of a run are committed in the order they were given: a reader that remembers the last id
    it saw cannot miss an event that was committed later."""
    row = conn.execute("select status from perception.run where id=%s for no key update", [run_id]).fetchone()
    if row is None:
        return None
    return row["status"] if isinstance(row, dict) else row[0]


def emit(
    conn: psycopg.Connection,
    run_id: uuid.UUID | str,
    kind: str,
    stage: str | None = None,
    payload: dict[str, Any] | None = None,
) -> None:
    lock_run(conn, run_id)
    conn.execute(
        "insert into perception.run_event (run_id, kind, stage, payload) values (%s,%s,%s,%s)",
        [run_id, kind, stage, Jsonb(payload or {})],
    )

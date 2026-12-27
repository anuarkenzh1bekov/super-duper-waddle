"""Writes to the run event journal (the SSE source)."""

from __future__ import annotations

import uuid
from typing import Any

from psycopg.types.json import Jsonb

from af_common.db import Conn


def lock_run(conn: Conn, run_id: uuid.UUID | str) -> str | None:
    """Lock the run row and return its status (None = the run was deleted).

    Every transaction that changes stages of a run takes this lock FIRST. That gives one lock order (run, then
    stage_run), and event ids of a run are committed in the order they were given: a reader that remembers the last id
    it saw cannot miss an event that was committed later."""
    row = conn.execute("select status from perception.run where id=%s for no key update", [run_id]).fetchone()
    return row["status"] if row else None


def emit(
    conn: Conn,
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

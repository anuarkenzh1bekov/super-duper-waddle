"""Writes to the run event journal (the SSE source)."""

from __future__ import annotations

import uuid
from typing import Any

from psycopg.types.json import Jsonb

from af_common.db import Conn


def hold_match(conn: Conn, run_id: uuid.UUID | str) -> None:
    """Keep the match of a run from being deleted while this transaction works on the run. Rows of a result refer to the match,
    so the transaction needs it anyway, and it must have it before the run: a deletion locks the match first."""
    conn.execute("select core.lock_match(match_id) from perception.run where id=%s", [run_id])


def lock_run(conn: Conn, run_id: uuid.UUID | str) -> str | None:
    """Lock the run row and return its status (None = the run was deleted).

    Every transaction that changes stages of a run calls this FIRST. That gives one lock order (match, run, stage_run),
    and event ids of a run are committed in the order they were given: a reader that remembers the last id it saw cannot
    miss an event that was committed later."""
    hold_match(conn, run_id)
    row = conn.execute("select status from perception.run where id=%s for no key update", [run_id]).fetchone()
    return row["status"] if row else None


def emit(
    conn: Conn,
    run_id: uuid.UUID | str,
    kind: str,
    stage: str | None = None,
    payload: dict[str, Any] | None = None,
) -> None:
    lock_run(conn, run_id)  # for a transaction that writes only an event; the others hold it already
    conn.execute(
        "insert into perception.run_event (run_id, kind, stage, payload) values (%s,%s,%s,%s)",
        [run_id, kind, stage, Jsonb(payload or {})],
    )

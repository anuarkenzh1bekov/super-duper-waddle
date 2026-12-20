"""Writes to the run event journal (the SSE source)."""

from __future__ import annotations

import uuid
from typing import Any

import psycopg
from psycopg.types.json import Jsonb


def emit(
    conn: psycopg.Connection,
    run_id: uuid.UUID | str,
    kind: str,
    stage: str | None = None,
    payload: dict[str, Any] | None = None,
) -> None:
    conn.execute(
        "insert into perception.run_event (run_id, kind, stage, payload) values (%s,%s,%s,%s)",
        [run_id, kind, stage, Jsonb(payload or {})],
    )

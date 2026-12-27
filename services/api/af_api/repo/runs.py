from __future__ import annotations

import json
from datetime import datetime
from typing import Any
from uuid import UUID

from af_common.db import Conn, Row, one


def get(conn: Conn, run_id: UUID | str) -> Row | None:
    return conn.execute("select * from perception.run where id=%s", [run_id]).fetchone()


def active_id(conn: Conn, match_id: UUID) -> UUID | None:
    row = conn.execute("select run_id from perception.active_run where match_id=%s", [match_id]).fetchone()
    return row["run_id"] if row else None


def of_match(conn: Conn, match_id: UUID, *, before: tuple[datetime, UUID] | None, limit: int) -> list[Row]:
    """Newest first. ``before`` is the last row of the previous page."""
    return conn.execute("select r.*, (a.run_id = r.id) as is_active from perception.run r"
                        " left join perception.active_run a on a.match_id = r.match_id"
                        " where r.match_id=%s" + (" and (r.created_at, r.id) < (%s, %s)" if before else "")
                        + " order by r.created_at desc, r.id desc limit %s",
                        [match_id, *(before or ()), limit]).fetchall()


def stages(conn: Conn, run_id: UUID) -> list[Row]:
    return conn.execute(
        "select stage, status, gate, queue, attempt, failures, progress, needs_input, error,"
        " (reused_from is not null) as cached from perception.stage_run where run_id=%s", [run_id]).fetchall()


def activate(conn: Conn, match_id: UUID, run_id: UUID) -> None:
    conn.execute("select perception.activate_run(%s, %s, 'manual')", [match_id, run_id])


def cancel(conn: Conn, run_id: UUID) -> bool:
    """False if the run is already over."""
    return one(conn.execute("select perception.cancel_run(%s) as ok", [run_id]))["ok"]


def waiting_for_calibration(conn: Conn, match_id: UUID) -> list[UUID]:
    return [r["id"] for r in conn.execute(
        "select r.id from perception.run r join perception.stage_run s on s.run_id = r.id"
        " where r.match_id=%s and s.stage='calibrate' and s.status='waiting_for_input'"
        " order by r.id", [match_id])]


def add_calibration(conn: Conn, match_id: UUID, *, t_ms: int, points: list[dict[str, Any]], author: str) -> None:
    conn.execute("insert into core.manual_calibration (match_id, t_ms, points, author) values (%s,%s,%s,%s)",
                 [match_id, t_ms, json.dumps(points), author])


def resume_calibration(conn: Conn, run_id: UUID) -> bool:
    """False if the run does not wait for the points any more."""
    return one(conn.execute("select perception.provide_input(%s, 'calibrate') as ok", [run_id]))["ok"]


# ------------------------------------------------------------------ events of a run
def one_snapshot(conn: Conn) -> None:
    """Everything read in this transaction belongs to one moment. Must be its first statement, so it does not work
    together with a scope."""
    conn.execute("set transaction isolation level repeatable read")


def last_event_id(conn: Conn, run_id: UUID) -> int:
    return one(conn.execute("select coalesce(max(id),0) as m from perception.run_event where run_id=%s", [run_id]))["m"]


def last_event_ids(conn: Conn, run_ids: list[UUID]) -> dict[UUID, int]:
    return {r["run_id"]: r["m"] for r in conn.execute(
        "select run_id, max(id) as m from perception.run_event where run_id = any(%s) group by run_id", [run_ids])}


def events_after(conn: Conn, run_id: UUID, after: int) -> list[Row]:
    return conn.execute("select id, kind, stage, payload, at from perception.run_event where run_id=%s and id > %s"
                        " order by id limit 200", [run_id, after]).fetchall()

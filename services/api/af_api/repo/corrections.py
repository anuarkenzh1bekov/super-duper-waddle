from __future__ import annotations

import json
from typing import Any, Literal
from uuid import UUID

from af_common.db import Conn, Row, one


def event(conn: Conn, match_id: UUID, event_id: int) -> Row | None:
    """The event as the coach sees it now, with the earlier corrections. A correction is checked against it."""
    return conn.execute("select type_code, t_ms, t_end_ms, period_no, team_side, outcome, x_cm, y_cm, attrs"
                        " from read.events_effective where match_id=%s and event_id=%s",
                        [match_id, event_id]).fetchone()


def add(conn: Conn, match_id: UUID, run_id: UUID, *, target_id: int | None, action: str, payload: dict[str, Any],
        before: dict[str, Any] | None, anchor: dict[str, Any], author: str) -> int:
    return one(conn.execute(
        "insert into core.correction (match_id, run_id, target_kind, target_id, action, payload, before,"
        " anchor, author) values (%s,%s,'event',%s,%s,%s,%s,%s,%s) returning id",
        [match_id, run_id, target_id, action, json.dumps(payload), json.dumps(before) if before else None,
         json.dumps(anchor), author]))["id"]


def get(conn: Conn, correction_id: int) -> Row | None:
    return conn.execute("select id, match_id, run_id, origin_correction_id, reverted_at from core.correction"
                        " where id=%s", [correction_id]).fetchone()


def active_copy(conn: Conn, match_id: UUID, run_id: UUID | None, root: int) -> int | None:
    """The copy of a correction in the run that is shown now, if it is still in force."""
    if run_id is None:
        return None
    row = conn.execute("select id from core.correction where match_id=%s and run_id=%s and reverted_at is null"
                       " and coalesce(origin_correction_id, id)=%s order by id limit 1",
                       [match_id, run_id, root]).fetchone()
    return row["id"] if row else None


def revert(conn: Conn, correction_id: int, actor: str) -> bool:
    """False if somebody else has reverted it in the meantime. The caller holds the lock of the match and has checked that
    the run is the active one."""
    return conn.execute("update core.correction set reverted_at=now(), reverted_by=%s"
                        " where id=%s and reverted_at is null", [actor, correction_id]).rowcount == 1


def of_active_run(conn: Conn, match_id: UUID, status: Literal["applied", "unmatched", "reverted"] | None = None, *,
                  before: int | None = None, limit: int) -> list[Row]:
    """Newest first; ``before`` is the last one of the previous page. Older runs keep their own copies, they are not
    shown."""
    where = "match_id=%s and run_id = (select run_id from perception.active_run where match_id=%s)"
    args: list[Any] = [match_id, match_id]
    if status == "reverted":
        where += " and reverted_at is not null"
    elif status:
        where += " and reverted_at is null and match_status=%s"
        args.append(status)
    if before is not None:
        where += " and id < %s"
        args.append(before)
    return conn.execute("select id, run_id, target_kind, target_id, action, payload, anchor, match_status, match_reason,"
                        " created_at, reverted_at from core.correction where " + where + " order by id desc limit %s",
                        [*args, limit]).fetchall()


def carried_over(conn: Conn, run_id: UUID) -> Row:
    """How many corrections moved to this run when it was activated, and how many found no matching event."""
    return one(conn.execute(
        "select count(*) filter (where match_status='applied') as applied,"
        " count(*) filter (where match_status='unmatched') as unmatched from core.correction"
        " where run_id=%s and reverted_at is null", [run_id]))

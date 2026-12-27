from __future__ import annotations

import datetime as dt
from typing import Any
from uuid import UUID

from af_common.db import Conn, Row, one


def get(conn: Conn, match_id: UUID) -> Row | None:
    return conn.execute("select * from core.match where id=%s", [match_id]).fetchone()


def add(conn: Conn, match_id: UUID, *, sport: str, title: str, played_at: dt.date | None, pitch_length_cm: int,
        pitch_width_cm: int, teams: list[dict[str, Any]]) -> None:
    conn.execute("insert into core.match (id, sport, title, played_at, pitch_length_cm, pitch_width_cm)"
                 " values (%s,%s,%s,%s,%s,%s)", [match_id, sport, title, played_at, pitch_length_cm, pitch_width_cm])
    for t in teams:
        conn.execute("insert into core.match_team (match_id, side, name, is_ours, kit_color, gk_kit_color)"
                     " values (%s,%s,%s,%s,%s,%s)",
                     [match_id, t["side"], t["name"], t["is_ours"], t["kit_color"], t["gk_kit_color"]])


def lock_for_write(conn: Conn, match_id: UUID) -> None:
    """Changes of one match that must not overlap wait here for each other."""
    conn.execute("select 1 from core.match where id=%s for no key update", [match_id])


def lock_shared(conn: Conn, match_id: UUID) -> None:
    """Wait for a change that holds the match (a run being activated, a consent being withdrawn) and keep others away."""
    conn.execute("select 1 from core.match where id=%s for share", [match_id])


def page(conn: Conn, *, only: UUID | None, before: tuple[dt.datetime, UUID] | None, limit: int) -> list[Row]:
    """Newest first. ``before`` is the last row of the previous page."""
    where: list[str] = []
    args: list[Any] = []
    if only is not None:
        where.append("m.id = %s")
        args.append(only)
    if before is not None:
        where.append("(m.created_at, m.id) < (%s, %s)")
        args += before
    return conn.execute(
        "select m.id, m.title, m.sport, m.played_at, m.created_at, s.status, s.active_run_id"
        " from core.match m join read.match_status s on s.match_id = m.id"
        + (" where " + " and ".join(where) if where else "")
        + " order by m.created_at desc, m.id desc limit %s", [*args, limit]).fetchall()


def status(conn: Conn, match_id: UUID) -> Row:
    return one(conn.execute("select * from read.match_status where match_id=%s", [match_id]))


def teams(conn: Conn, match_id: UUID) -> list[Row]:
    return conn.execute("select side, name, is_ours, kit_color, gk_kit_color from core.match_team"
                        " where match_id=%s order by side", [match_id]).fetchall()


def videos(conn: Conn, match_id: UUID) -> list[Row]:
    return conn.execute("select id, seq_no, status, reject_code, warnings, duration_ms, fps, width, height, size_bytes"
                        " from core.video_asset where match_id=%s order by seq_no", [match_id]).fetchall()


def delete(conn: Conn, match_id: UUID, actor: str) -> None:
    """Rows go at once, files through core.deletion_outbox. Writes the audit log itself."""
    # one statement follows every foreign key of the match: with hundreds of events it takes longer than the default
    # limit of the pool (30 s). Only this transaction gets the longer limit.
    conn.execute("set local statement_timeout = '5min'")
    conn.execute("select core.delete_match(%s, %s)", [match_id, actor])

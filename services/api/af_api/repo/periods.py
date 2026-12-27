from __future__ import annotations

from typing import Any
from uuid import UUID

from af_api.repo import matches
from af_common.db import Conn, one


def effective(conn: Conn, match_id: UUID) -> list[dict[str, Any]]:
    return conn.execute("select period_no, kind, t_start_ms, t_end_ms, side_a_attacks, source from read.periods_effective"
                        " where match_id=%s order by period_no", [match_id]).fetchall()


def contains(period: dict[str, Any], t_ms: int) -> bool:
    """The rule of read.events_effective: a period holds its start and not its end."""
    return period["t_start_ms"] <= t_ms < period["t_end_ms"]


def events_outside(conn: Conn, match_id: UUID, effective_periods: list[dict[str, Any]]) -> int:
    """Events of the active run that lie in none of the periods. Without periods nothing is outside: 0."""
    if not effective_periods:
        return 0
    return one(conn.execute(
        "select count(*) as n from read.events_effective e where e.match_id=%s and not exists ("
        " select 1 from read.periods_effective p where p.match_id=e.match_id"
        " and e.t_ms >= p.t_start_ms and e.t_ms < p.t_end_ms)", [match_id]))["n"]


def video_duration_ms(conn: Conn, match_id: UUID) -> int | None:
    return one(conn.execute("select max(offset_ms + duration_ms) as d from core.video_asset where match_id=%s"
                            " and status='ready'", [match_id]))["d"]


def replace(conn: Conn, match_id: UUID, periods: list[dict[str, Any]]) -> int:
    """Set the manual periods; an empty list brings the detected ones back. Returns how many manual rows there were."""
    matches.lock_for_write(conn, match_id)  # two editors one after another
    before = conn.execute("delete from core.match_period where match_id=%s", [match_id]).rowcount
    for p in periods:
        conn.execute("insert into core.match_period (match_id, period_no, kind, t_start_ms, t_end_ms, side_a_attacks)"
                     " values (%s,%s,%s,%s,%s,%s)",
                     [match_id, p["period_no"], p["kind"], p["t_start_ms"], p["t_end_ms"], p["side_a_attacks"]])
    return before

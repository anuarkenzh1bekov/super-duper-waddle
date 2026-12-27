"""The report of a match. Only ``read.*`` views, whose rows are limited by the scope of the transaction, and the paths of
the files of the active run."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from af_common.db import Conn, Row, one


def _filter(match_id: UUID, equal: dict[str, Any]) -> tuple[str, list[Any]]:
    """``equal``: column name (from the code, never from the request) -> value; None means no condition."""
    used = {col: v for col, v in equal.items() if v is not None}
    return " and ".join(["match_id=%s", *(f"{col}=%s" for col in used)]), [match_id, *used.values()]


def context(conn: Conn, match_id: UUID) -> Row | None:
    return conn.execute("select * from read.match_context where match_id=%s", [match_id]).fetchone()


def confidence(conn: Conn, match_id: UUID) -> list[Row]:
    return conn.execute("select type_code, n, n_low_conf, mean_conf from read.confidence_summary"
                        " where match_id=%s order by type_code", [match_id]).fetchall()


def n_metrics(conn: Conn, match_id: UUID) -> int:
    return one(conn.execute("select count(*) as n from read.metrics_effective where match_id=%s", [match_id]))["n"]


def events(conn: Conn, match_id: UUID, *, type_code: str | None, team_side: str | None, period_no: int | None,
           min_confidence: float | None, after: tuple[int, str], limit: int) -> list[Row]:
    where, args = _filter(match_id, {"type_code": type_code, "team_side": team_side, "period_no": period_no})
    where += " and (t_ms, event_ref) > (%s, %s)"
    args += after
    if min_confidence is not None:
        where += " and confidence >= %s"
        args.append(min_confidence)
    return conn.execute(
        "select event_ref, type_code, period_no, t_ms, t_end_ms, team_side, x_cm, y_cm, x_att_cm, y_att_cm,"
        " outcome, confidence, source, attrs, is_corrected from read.events_effective where " + where
        + " order by t_ms, event_ref limit %s", [*args, limit]).fetchall()


def metrics(conn: Conn, match_id: UUID, *, name: str | None, scope: str | None) -> list[Row]:
    where, args = _filter(match_id, {"name": name, "scope": scope})
    return conn.execute("select metric_id, name, scope, team_side, track_id, period_no, value, unit,"
                        " n_samples, ci_low, ci_high from read.metrics_effective where " + where
                        + " order by name, scope, team_side, track_id", args).fetchall()


def metrics_pending(conn: Conn, match_id: UUID) -> bool:
    """A correction was made and the scheduler has not recalculated the metrics yet."""
    return conn.execute("select 1 from perception.metrics_refresh f join perception.active_run a"
                        " on a.run_id = f.run_id where a.match_id=%s and f.done_version < f.version",
                        [match_id]).fetchone() is not None


def clips(conn: Conn, match_id: UUID, *, kind: str | None, after: tuple[float, int] | None, limit: int) -> list[Row]:
    """The most important first. ``after``: priority and id of the last clip of the previous page."""
    where, args = _filter(match_id, {"kind": kind})
    if after is not None:
        where += " and (priority < %s::real or (priority = %s::real and clip_id > %s))"
        args += [after[0], after[0], after[1]]
    return conn.execute("select clip_id, kind, t_start_ms, t_end_ms, reason_code, params, priority,"
                        " event_id from read.clips where " + where + " order by priority desc, clip_id limit %s",
                        [*args, limit]).fetchall()


def tracks(conn: Conn, match_id: UUID, *, after: int | None, limit: int) -> list[Row]:
    return conn.execute("select track_id, role, team_side, position_role, position_role_conf, t_first_ms, t_last_ms,"
                        " mean_conf from read.tracks_effective where match_id=%s and track_id > %s"
                        " order by track_id limit %s", [match_id, -1 if after is None else after, limit]).fetchall()


def phases(conn: Conn, match_id: UUID) -> list[Row]:
    return conn.execute("select t_start_ms, t_end_ms, kind, team_side from read.phases"
                        " where match_id=%s order by t_start_ms", [match_id]).fetchall()


def media_prefixes(conn: Conn, run_id: UUID) -> dict[str, str]:
    """Stage -> where its files are. A stage taken from the cache keeps its files under the run that computed them."""
    rows = conn.execute("select stage, artifact_prefix from perception.stage_run where run_id=%s"
                        " and stage in ('proxy','viewer_chunks') and status='succeeded'", [run_id]).fetchall()
    return {r["stage"]: r["artifact_prefix"] for r in rows}

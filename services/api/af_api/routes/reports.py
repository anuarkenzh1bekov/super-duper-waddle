"""Read reports: only through the ``read.*`` views (the principal sets the scope)."""

from __future__ import annotations

import uuid
from typing import Literal

from fastapi import APIRouter, Depends, Query, Request

from af_api import schemas
from af_api.errors import ApiError
from af_api.routes.matches import get_match_or_404
from af_api.security import Principal, current_principal
from af_contracts import ErrorCode

router = APIRouter(prefix="/v1/matches/{match_id}", tags=["report"])


def _q(request: Request, p: Principal, match_id: uuid.UUID, sql: str, args: list):
    with request.app.state.db.tx(p.scope) as conn:
        get_match_or_404(conn, p, match_id)
        return conn.execute(sql, [match_id, *args]).fetchall()


def _ser(rows):
    out = []
    for r in rows:
        out.append({k: (str(v) if isinstance(v, uuid.UUID) else v) for k, v in r.items()})
    return out


@router.get("/summary", response_model=schemas.Summary)
def summary(match_id: uuid.UUID, request: Request, p: Principal = Depends(current_principal)):
    with request.app.state.db.tx(p.scope) as conn:
        get_match_or_404(conn, p, match_id)
        ctx = conn.execute("select * from read.match_context where match_id=%s", [match_id]).fetchone()
        conf = conn.execute("select type_code, n, n_low_conf, mean_conf from read.confidence_summary"
                            " where match_id=%s order by type_code", [match_id]).fetchall()
        n_metrics = conn.execute("select count(*) as n from read.metrics_effective where match_id=%s",
                                 [match_id]).fetchone()["n"]
        status = conn.execute("select status from read.match_status where match_id=%s", [match_id]).fetchone()
    return {"match": _ser([ctx])[0] if ctx else None, "status": status["status"],
            "confidence": conf, "n_metrics": n_metrics}


@router.get("/events", response_model=schemas.EventPage)
def events(match_id: uuid.UUID, request: Request, p: Principal = Depends(current_principal),
           type_code: str | None = None, team_side: Literal["A", "B"] | None = None,
           period_no: int | None = Query(None, ge=1, le=100), min_confidence: float | None = Query(None, ge=0, le=1),
           after_t_ms: int = Query(-1, ge=-1, lt=2**63), after_ref: str = "", limit: int = Query(100, ge=1, le=500)):
    where, args = ["match_id=%s", "(t_ms, event_ref) > (%s, %s)"], [after_t_ms, after_ref]
    for col, val in (("type_code", type_code), ("team_side", team_side), ("period_no", period_no)):
        if val is not None:
            where.append(f"{col}=%s")
            args.append(val)
    if min_confidence is not None:
        where.append("confidence >= %s")
        args.append(min_confidence)
    rows = _q(request, p, match_id,
              "select event_ref, type_code, period_no, t_ms, t_end_ms, team_side, x_cm, y_cm, x_att_cm, y_att_cm,"
              " outcome, confidence, source, attrs, is_corrected from read.events_effective where "
              + " and ".join(where) + " order by t_ms, event_ref limit %s", [*args, limit + 1])
    more = rows[limit:]
    rows = rows[:limit]
    return {"items": rows, "next": {"after_t_ms": rows[-1]["t_ms"], "after_ref": rows[-1]["event_ref"]}
            if more else None}


@router.get("/metrics", response_model=schemas.MetricList)
def metrics(match_id: uuid.UUID, request: Request, p: Principal = Depends(current_principal),
            name: str | None = None, scope: str | None = None):
    where, args = ["match_id=%s"], []
    if name:
        where.append("name=%s")
        args.append(name)
    if scope:
        where.append("scope=%s")
        args.append(scope)
    with request.app.state.db.tx(p.scope) as conn:
        get_match_or_404(conn, p, match_id)
        rows = conn.execute("select metric_id, name, scope, team_side, track_id, period_no, value, unit,"
                            " n_samples, ci_low, ci_high from read.metrics_effective where " + " and ".join(where) +
                            " order by name, scope, team_side, track_id", [match_id, *args]).fetchall()
        pending = conn.execute("select 1 from perception.metrics_refresh f join perception.active_run a"
                               " on a.run_id = f.run_id where a.match_id=%s and f.done_version < f.version",
                               [match_id]).fetchone()
    return {"items": rows, "pending_recalculation": pending is not None}


@router.get("/clips", response_model=schemas.ClipList)
def clips(match_id: uuid.UUID, request: Request, p: Principal = Depends(current_principal),
          kind: Literal["event", "review_moment"] | None = None, limit: int = Query(100, ge=1, le=500)):
    where, args = ["match_id=%s"], []
    if kind:
        where.append("kind=%s")
        args.append(kind)
    rows = _q(request, p, match_id, "select clip_id, kind, t_start_ms, t_end_ms, reason_code, params, priority,"
              " event_id from read.clips where " + " and ".join(where) + " order by priority desc limit %s",
              [*args, limit])
    return {"items": rows}


@router.get("/tracks", response_model=schemas.TrackList)
def tracks(match_id: uuid.UUID, request: Request, p: Principal = Depends(current_principal)):
    return {"items": _q(request, p, match_id, "select track_id, role, team_side, position_role,"
                        " position_role_conf, t_first_ms, t_last_ms, mean_conf from read.tracks_effective"
                        " where match_id=%s order by track_id", [])}


@router.get("/timeline", response_model=schemas.Timeline)
def timeline(match_id: uuid.UUID, request: Request, p: Principal = Depends(current_principal)):
    phases = _q(request, p, match_id, "select t_start_ms, t_end_ms, kind, team_side from read.phases"
                " where match_id=%s order by t_start_ms", [])
    periods = _q(request, p, match_id, "select period_no, kind, t_start_ms, t_end_ms, side_a_attacks, source"
                 " from read.periods_effective where match_id=%s order by period_no", [])
    return {"phases": phases, "periods": periods}


@router.get("/media", response_model=schemas.Media)
def media(match_id: uuid.UUID, request: Request, p: Principal = Depends(current_principal)):
    """Paths to the large files of the active run. The proxy serves the bytes after the access check."""
    with request.app.state.db.tx(p.scope) as conn:
        get_match_or_404(conn, p, match_id)
        ar = conn.execute("select run_id from perception.active_run where match_id=%s", [match_id]).fetchone()
        if not ar:
            raise ApiError(ErrorCode.MATCH_NOT_READY)
        rows = conn.execute("select stage, artifact_prefix from perception.stage_run where run_id=%s"
                            " and stage in ('proxy','viewer_chunks') and status='succeeded'",
                            [ar["run_id"]]).fetchall()
    pref = {r["stage"]: r["artifact_prefix"] for r in rows}
    return {"run_id": str(ar["run_id"]),
            "video": f"/media/{pref['proxy']}proxy.mp4" if "proxy" in pref else None,
            "viewer_index": f"/media/{pref['viewer_chunks']}viewer/index.json" if "viewer_chunks" in pref else None,
            "viewer_chunk_template": f"/media/{pref['viewer_chunks']}viewer/chunk_{{n:04d}}.json"
            if "viewer_chunks" in pref else None}

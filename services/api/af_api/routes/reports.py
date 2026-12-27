"""Read reports: only through the ``read.*`` views (the principal sets the scope)."""

from __future__ import annotations

import uuid
from typing import Literal

from fastapi import APIRouter, Depends, Query, Request

from af_api import schemas
from af_api.errors import ApiError
from af_api.paging import after_moment, after_number, after_priority, page
from af_api.repo import matches, periods, reports, runs
from af_api.routes.matches import get_match_or_404
from af_api.routing import RepeatingRoute
from af_api.security import Principal, current_principal
from af_contracts import ErrorCode

router = APIRouter(prefix="/v1/matches/{match_id}", tags=["report"], route_class=RepeatingRoute)


def _ser(rows):
    return [{k: (str(v) if isinstance(v, uuid.UUID) else v) for k, v in r.items()} for r in rows]


@router.get("/summary", response_model=schemas.Summary)
def summary(match_id: uuid.UUID, request: Request, p: Principal = Depends(current_principal)):
    with request.app.state.db.tx(p.scope_for(match_id)) as conn:
        get_match_or_404(conn, p, match_id)
        ctx = reports.context(conn, match_id)
        return {"match": _ser([ctx])[0] if ctx else None, "status": matches.status(conn, match_id)["status"],
                "confidence": reports.confidence(conn, match_id), "n_metrics": reports.n_metrics(conn, match_id)}


@router.get("/events", response_model=schemas.EventPage)
def events(match_id: uuid.UUID, request: Request, p: Principal = Depends(current_principal),
           type_code: str | None = None, team_side: Literal["A", "B"] | None = None,
           period_no: int | None = Query(None, ge=1, le=100), min_confidence: float | None = Query(None, ge=0, le=1),
           limit: int = Query(100, ge=1, le=500), cursor: str | None = None,
           after_t_ms: int = Query(-1, ge=-1, lt=2**63, deprecated=True), after_ref: str = Query("", deprecated=True)):
    after = after_moment(cursor) or (after_t_ms, after_ref)
    with request.app.state.db.tx(p.scope_for(match_id)) as conn:
        get_match_or_404(conn, p, match_id)
        rows = reports.events(conn, match_id, type_code=type_code, team_side=team_side, period_no=period_no,
                              min_confidence=min_confidence, after=after, limit=limit + 1)
    answer = page(rows, limit, "t_ms", "event_ref")
    last = rows[limit - 1] if answer["next_cursor"] else None
    return {**answer, "next": {"after_t_ms": last["t_ms"], "after_ref": last["event_ref"]} if last else None}


@router.get("/metrics", response_model=schemas.MetricList)
def metrics(match_id: uuid.UUID, request: Request, p: Principal = Depends(current_principal),
            name: str | None = None, scope: str | None = None):
    with request.app.state.db.tx(p.scope_for(match_id)) as conn:
        get_match_or_404(conn, p, match_id)
        return {"items": reports.metrics(conn, match_id, name=name or None, scope=scope or None),
                "pending_recalculation": reports.metrics_pending(conn, match_id)}


@router.get("/clips", response_model=schemas.ClipList)
def clips(match_id: uuid.UUID, request: Request, p: Principal = Depends(current_principal),
          kind: Literal["event", "review_moment"] | None = None, limit: int = Query(100, ge=1, le=500),
          cursor: str | None = None):
    after = after_priority(cursor)
    with request.app.state.db.tx(p.scope_for(match_id)) as conn:
        get_match_or_404(conn, p, match_id)
        rows = reports.clips(conn, match_id, kind=kind, after=after, limit=limit + 1)
    return page(rows, limit, "priority", "clip_id")


@router.get("/tracks", response_model=schemas.TrackList)
def tracks(match_id: uuid.UUID, request: Request, p: Principal = Depends(current_principal),
           limit: int = Query(200, ge=1, le=1000), cursor: str | None = None):
    after = after_number(cursor)
    with request.app.state.db.tx(p.scope_for(match_id)) as conn:
        get_match_or_404(conn, p, match_id)
        rows = reports.tracks(conn, match_id, after=after, limit=limit + 1)
    return page(rows, limit, "track_id")


@router.get("/timeline", response_model=schemas.Timeline)
def timeline(match_id: uuid.UUID, request: Request, p: Principal = Depends(current_principal)):
    with request.app.state.db.tx(p.scope_for(match_id)) as conn:
        get_match_or_404(conn, p, match_id)
        ctx = reports.context(conn, match_id)
        return {"phases": reports.phases(conn, match_id), "periods": periods.effective(conn, match_id),
                "synthetic": ctx["synthetic"] if ctx else None}


@router.get("/media", response_model=schemas.Media)
def media(match_id: uuid.UUID, request: Request, p: Principal = Depends(current_principal)):
    """Paths to the large files of the active run. The proxy serves the bytes after the access check."""
    with request.app.state.db.tx(p.scope_for(match_id)) as conn:
        get_match_or_404(conn, p, match_id)
        run_id = runs.active_id(conn, match_id)
        if not run_id:
            raise ApiError(ErrorCode.MATCH_NOT_READY)
        pref = reports.media_prefixes(conn, run_id)
    return {"run_id": str(run_id),
            "video": f"/media/{pref['proxy']}proxy.mp4" if "proxy" in pref else None,
            "viewer_index": f"/media/{pref['viewer_chunks']}viewer/index.json" if "viewer_chunks" in pref else None,
            "viewer_chunk_template": f"/media/{pref['viewer_chunks']}viewer/chunk_{{n:04d}}.json"
            if "viewer_chunks" in pref else None}

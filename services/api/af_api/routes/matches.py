from __future__ import annotations

import base64
import datetime as dt
import uuid
from typing import Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, model_validator

from af_api import schemas
from af_api.errors import ApiError
from af_api.idempotency import run_idempotent
from af_api.security import Principal, admin_only, current_principal
from af_common.ids import new_id
from af_contracts import ErrorCode
from af_sports import get_sport

router = APIRouter(prefix="/v1", tags=["matches"])


class TeamIn(BaseModel):
    side: Literal["A", "B"]
    name: str = Field(min_length=1, max_length=100)
    is_ours: bool = False
    kit_color: str | None = Field(default=None, max_length=32)
    gk_kit_color: str | None = Field(default=None, max_length=32)


class ConsentIn(BaseModel):
    terms_version: str = Field(min_length=1, max_length=50)
    scope: list[Literal["filming", "processing", "training"]] = Field(min_length=1)
    accepted_by: str = Field(min_length=1, max_length=200)
    has_minors: bool = False  # players under 18: the consent of their guardians is required
    guardian_consent: bool = False
    note: str | None = Field(default=None, max_length=500)


class MatchIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    sport: Literal["football", "volleyball"]
    played_at: dt.date | None = None
    teams: list[TeamIn] = Field(default_factory=list, max_length=2)
    consent: ConsentIn

    @model_validator(mode="after")
    def _teams(self):
        sides = [t.side for t in self.teams]
        if len(set(sides)) != len(sides) or sum(t.is_ours for t in self.teams) > 1:
            raise ValueError("duplicate side or more than one own team")
        return self


def _add_consent(conn, match_id: uuid.UUID, c: ConsentIn) -> None:
    conn.execute("insert into core.consent_record (match_id, terms_version, scope, accepted_by,"
                 " guardian_consent, has_minors, note) values (%s,%s,%s,%s,%s,%s,%s)",
                 [match_id, c.terms_version, c.scope, c.accepted_by, c.guardian_consent, c.has_minors, c.note])


def _check_guardian(c: ConsentIn) -> None:
    if c.has_minors and not c.guardian_consent:
        raise ApiError(ErrorCode.CONSENT_REQUIRED, {"scope": "guardian"})


def get_match_or_404(conn, p: Principal, match_id: uuid.UUID):
    """A foreign match looks the same as a missing one (no existence leak)."""
    if not p.can_access(match_id):
        raise ApiError(ErrorCode.NOT_FOUND)
    row = conn.execute("select * from core.match where id=%s", [match_id]).fetchone()
    if not row:
        raise ApiError(ErrorCode.NOT_FOUND)
    return row


def _cursor_enc(created, mid) -> str:
    return base64.urlsafe_b64encode(f"{created.isoformat()}|{mid}".encode()).decode()


def _cursor_dec(c: str):
    try:
        ts, mid = base64.urlsafe_b64decode(c.encode()).decode().split("|")
        return dt.datetime.fromisoformat(ts), uuid.UUID(mid)
    except Exception as e:  # noqa: BLE001
        raise ApiError(ErrorCode.VALIDATION, {"field": "cursor"}) from e


@router.post("/matches", status_code=201, response_model=schemas.MatchCreated)
def create_match(body: MatchIn, request: Request, p: Principal = Depends(admin_only)):
    if "filming" not in body.consent.scope:
        raise ApiError(ErrorCode.CONSENT_REQUIRED, {"scope": "filming"})
    _check_guardian(body.consent)
    sport = get_sport(body.sport)

    def do():
        mid = new_id()
        conn.execute(
            "insert into core.match (id, sport, title, played_at, pitch_length_cm, pitch_width_cm)"
            " values (%s,%s,%s,%s,%s,%s)",
            [mid, body.sport, body.title, body.played_at, sport.pitch_length_cm, sport.pitch_width_cm])
        for t in body.teams:
            conn.execute("insert into core.match_team (match_id, side, name, is_ours, kit_color, gk_kit_color)"
                         " values (%s,%s,%s,%s,%s,%s)",
                         [mid, t.side, t.name, t.is_ours, t.kit_color, t.gk_kit_color])
        _add_consent(conn, mid, body.consent)
        conn.execute("insert into core.audit_log (actor, action, match_id) values (%s,'match.create',%s)",
                     [p.subject, mid])
        return 201, {"id": str(mid)}

    with request.app.state.db.tx() as conn:
        status, resp = run_idempotent(request, conn, p, "POST /matches", body.model_dump(mode="json"), do)
    return JSONResponse(resp, status_code=status)


@router.post("/matches/{match_id}/consent", status_code=201, response_model=schemas.ConsentOut)
def add_consent(match_id: uuid.UUID, body: ConsentIn, request: Request, p: Principal = Depends(admin_only)):
    """Record a later consent, for example for processing. Earlier records stay as history."""
    _check_guardian(body)
    with request.app.state.db.tx() as conn:
        get_match_or_404(conn, p, match_id)
        _add_consent(conn, match_id, body)
        conn.execute("insert into core.audit_log (actor, action, match_id) values (%s,'consent.add',%s)",
                     [p.subject, match_id])
        scopes = conn.execute("select distinct unnest(scope) as s from core.consent_record where match_id=%s order by 1",
                              [match_id]).fetchall()
    return {"scope": [r["s"] for r in scopes]}


@router.get("/matches", response_model=schemas.MatchPage)
def list_matches(request: Request, p: Principal = Depends(current_principal),
                 limit: int = Query(20, ge=1, le=100), cursor: str | None = None):
    with request.app.state.db.tx(p.scope) as conn:
        args: list = []
        where = ""
        if not p.is_admin:
            where, args = "where m.id = %s", [p.match_id]
        if cursor:
            ts, mid = _cursor_dec(cursor)
            where += (" and " if where else "where ") + "(m.created_at, m.id) < (%s, %s)"
            args += [ts, mid]
        rows = conn.execute(
            "select m.id, m.title, m.sport, m.played_at, m.created_at, s.status, s.active_run_id"
            " from core.match m join read.match_status s on s.match_id = m.id " + where +
            " order by m.created_at desc, m.id desc limit %s", args + [limit + 1]).fetchall()
    more = rows[limit:]
    rows = rows[:limit]
    return {"items": [{**r, "id": str(r["id"]),
                       "active_run_id": str(r["active_run_id"]) if r["active_run_id"] else None} for r in rows],
            "next_cursor": _cursor_enc(rows[-1]["created_at"], rows[-1]["id"]) if more else None}


@router.get("/matches/{match_id}", response_model=schemas.MatchOut)
def get_match(match_id: uuid.UUID, request: Request, p: Principal = Depends(current_principal)):
    with request.app.state.db.tx(p.scope) as conn:
        m = get_match_or_404(conn, p, match_id)
        status = conn.execute("select * from read.match_status where match_id=%s", [match_id]).fetchone()
        teams = conn.execute("select side, name, is_ours, kit_color, gk_kit_color from core.match_team"
                             " where match_id=%s order by side", [match_id]).fetchall()
        assets = conn.execute(
            "select id, seq_no, status, reject_code, warnings, duration_ms, fps, width, height, size_bytes"
            " from core.video_asset where match_id=%s order by seq_no", [match_id]).fetchall()
    return {
        "id": str(m["id"]), "title": m["title"], "sport": m["sport"], "played_at": m["played_at"],
        "status": status["status"],
        "active_run_id": str(status["active_run_id"]) if status["active_run_id"] else None,
        "latest_run_id": str(status["latest_run_id"]) if status["latest_run_id"] else None,
        "teams": teams, "videos": [{**a, "id": str(a["id"])} for a in assets],
    }


@router.delete("/matches/{match_id}", status_code=202, response_model=schemas.Status)
def delete_match(match_id: uuid.UUID, request: Request, p: Principal = Depends(admin_only)):
    with request.app.state.db.tx() as conn:
        conn.execute("select core.delete_match(%s, %s)", [match_id, p.subject])
    return {"status": "deleting"}

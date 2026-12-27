from __future__ import annotations

import datetime as dt
import uuid
from typing import Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, model_validator

from af_api import schemas
from af_api.errors import ApiError
from af_api.idempotency import run_idempotent
from af_api.paging import after_time, page
from af_api.repo import audit, consent, matches, reports
from af_api.routing import RepeatingRoute
from af_api.security import Principal, admin_only, current_principal
from af_common.ids import new_id
from af_contracts import ErrorCode
from af_sports import get_sport

router = APIRouter(prefix="/v1", tags=["matches"], route_class=RepeatingRoute)
Scope = Literal["filming", "processing", "training"]


class TeamIn(BaseModel):
    side: Literal["A", "B"]
    name: str = Field(min_length=1, max_length=100)
    is_ours: bool = False
    kit_color: str | None = Field(default=None, max_length=32)
    gk_kit_color: str | None = Field(default=None, max_length=32)


class ConsentIn(BaseModel):
    terms_version: str = Field(min_length=1, max_length=50)
    scope: list[Scope] = Field(min_length=1)
    accepted_by: str = Field(min_length=1, max_length=200)
    has_minors: bool = False  # players under 18: the consent of their guardians is required
    guardian_consent: bool = False
    note: str | None = Field(default=None, max_length=500)


class ConsentWithdrawalIn(BaseModel):
    scope: list[Scope] = Field(min_length=1)
    requested_by: str = Field(min_length=1, max_length=200)  # who took the consent back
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


def _check_guardian(c: ConsentIn) -> None:
    if c.has_minors and not c.guardian_consent:
        raise ApiError(ErrorCode.CONSENT_REQUIRED, {"scope": "guardian"})


def get_match_or_404(conn, p: Principal, match_id: uuid.UUID):
    """A foreign match looks the same as a missing one (no existence leak)."""
    if not p.can_access(match_id):
        raise ApiError(ErrorCode.NOT_FOUND)
    row = matches.get(conn, match_id)
    if not row:
        raise ApiError(ErrorCode.NOT_FOUND)
    return row


@router.post("/matches", status_code=201, response_model=schemas.MatchCreated)
def create_match(body: MatchIn, request: Request, p: Principal = Depends(admin_only)):
    if "filming" not in body.consent.scope:
        raise ApiError(ErrorCode.CONSENT_REQUIRED, {"scope": "filming"})
    _check_guardian(body.consent)
    sport = get_sport(body.sport)

    def do():
        mid = new_id()
        matches.add(conn, mid, sport=body.sport, title=body.title, played_at=body.played_at,
                    pitch_length_cm=sport.pitch_length_cm, pitch_width_cm=sport.pitch_width_cm,
                    teams=[t.model_dump() for t in body.teams])
        consent.add(conn, mid, **body.consent.model_dump())
        audit.record(conn, p.subject, "match.create", mid)
        return 201, {"id": str(mid)}

    with request.app.state.db.tx() as conn:
        status, resp = run_idempotent(request, conn, p, "POST /matches", body.model_dump(mode="json"), do)
    return JSONResponse(resp, status_code=status)


@router.post("/matches/{match_id}/consent", status_code=201, response_model=schemas.ConsentOut)
def add_consent(match_id: uuid.UUID, body: ConsentIn, request: Request, p: Principal = Depends(admin_only)):
    """Record a later consent, for example for processing. Earlier records stay as history, and what they say about the players
    stays true: when one of them names players under 18, a later consent needs their guardians as well. A consent that would
    change nothing is refused: processing and training need the consent for filming."""
    _check_guardian(body)
    with request.app.state.db.tx() as conn:
        matches.lock_for_write(conn, match_id)  # another consent or a withdrawal is either seen here or waits
        get_match_or_404(conn, p, match_id)

        def do():
            if not body.guardian_consent and consent.names_minors(conn, match_id):
                raise ApiError(ErrorCode.CONSENT_REQUIRED, {"scope": "guardian"})
            consent.add(conn, match_id, **body.model_dump())
            scope = consent.valid_scope(conn, match_id)
            if not set(body.scope) <= set(scope):
                raise ApiError(ErrorCode.CONSENT_REQUIRED, {"scope": "filming"})
            audit.record(conn, p.subject, "consent.add", match_id, scope=body.scope)
            return 201, {"scope": scope}

        _, resp = run_idempotent(request, conn, p, f"POST /matches/{match_id}/consent", body.model_dump(), do)
    return resp


@router.post("/matches/{match_id}/consent/withdraw", response_model=schemas.ConsentWithdrawn)
def withdraw_consent(match_id: uuid.UUID, body: ConsentWithdrawalIn, request: Request,
                     p: Principal = Depends(admin_only)):
    """Take a consent back. Without the consent for processing (or filming) active runs are canceled, new ones are
    refused and share links are closed. The match itself stays until it is deleted."""
    with request.app.state.db.tx() as conn:
        get_match_or_404(conn, p, match_id)

        def do():
            done = consent.withdraw(conn, match_id, **body.model_dump(), actor=p.subject)
            return 200, {"scope": consent.valid_scope(conn, match_id), **done}

        _, resp = run_idempotent(request, conn, p, f"POST /matches/{match_id}/consent/withdraw",
                                 body.model_dump(), do)
    return resp


@router.get("/matches/{match_id}/consent", response_model=schemas.ConsentState)
def get_consent(match_id: uuid.UUID, request: Request, p: Principal = Depends(admin_only)):
    """The consents of a match: what is allowed now, every record, every withdrawal. Only the admin reads them."""
    with request.app.state.db.tx() as conn:
        get_match_or_404(conn, p, match_id)
        return {"scope": consent.valid_scope(conn, match_id), "records": consent.records(conn, match_id),
                "withdrawals": consent.withdrawals(conn, match_id)}


@router.get("/matches", response_model=schemas.MatchPage)
def list_matches(request: Request, p: Principal = Depends(current_principal),
                 limit: int = Query(20, ge=1, le=100), cursor: str | None = None):
    before = after_time(cursor)
    with request.app.state.db.tx(p.scope) as conn:
        rows = matches.page(conn, only=None if p.is_admin else p.match_id, before=before, limit=limit + 1)
    return page(rows, limit, "created_at", "id")


@router.get("/matches/{match_id}", response_model=schemas.MatchOut)
def get_match(match_id: uuid.UUID, request: Request, p: Principal = Depends(current_principal)):
    with request.app.state.db.tx(p.scope_for(match_id)) as conn:
        m = get_match_or_404(conn, p, match_id)
        status = matches.status(conn, match_id)
        teams, assets = matches.teams(conn, match_id), matches.videos(conn, match_id)
        ctx = reports.context(conn, match_id)
    return {
        "id": str(m["id"]), "title": m["title"], "sport": m["sport"], "played_at": m["played_at"],
        "status": status["status"],
        "active_run_id": str(status["active_run_id"]) if status["active_run_id"] else None,
        "latest_run_id": str(status["latest_run_id"]) if status["latest_run_id"] else None,
        "teams": teams, "videos": [{**a, "id": str(a["id"])} for a in assets],
        "synthetic": ctx["synthetic"] if ctx else None,
    }


@router.delete("/matches/{match_id}", status_code=202, response_model=schemas.Status)
def delete_match(match_id: uuid.UUID, request: Request, p: Principal = Depends(admin_only)):
    with request.app.state.db.tx() as conn:
        matches.delete(conn, match_id, p.subject)
    return {"status": "deleting"}

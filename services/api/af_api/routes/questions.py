"""Questions to the agent. Share-link viewers cannot ask or read answers (admin only)."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field

from af_api import schemas
from af_api.agent_client import AgentBusy, AgentUnavailable
from af_api.errors import ApiError
from af_api.idempotency import given_key
from af_api.paging import after_time, page
from af_api.ratelimit import question_limit
from af_api.repo import consent, matches, questions
from af_api.routes.matches import get_match_or_404
from af_api.routing import RepeatingRoute
from af_api.security import Principal, admin_only
from af_contracts import MAX_QUESTION_CHARS, ErrorCode

router = APIRouter(prefix="/v1", tags=["questions"], route_class=RepeatingRoute)


KEYS = uuid.UUID("5a0a3a52-6c0e-4c55-9d0f-6a1f1f0c7f10")  # any constant: the ids below must be the same every time


class QuestionIn(BaseModel):
    text: str = Field(min_length=1, max_length=MAX_QUESTION_CHARS)


def _asked_before(conn, hypothesis_id: uuid.UUID, text: str) -> bool:
    row = questions.get(conn, hypothesis_id)
    if row and row["question"] != text:
        raise ApiError(ErrorCode.IDEMPOTENCY_MISMATCH)
    return row is not None


@router.post("/matches/{match_id}/questions", status_code=202, response_model=schemas.QuestionAccepted)
def ask(match_id: uuid.UUID, body: QuestionIn, request: Request, p: Principal = Depends(admin_only),
        _limit: None = Depends(question_limit)):
    """With an Idempotency-Key the id of the question follows from the key, and the stored question itself is the record of
    the request. So a repeated request finds it even when the answer of the agent was lost, and no model is asked twice."""
    db, key = request.app.state.db, given_key(request)
    hid = uuid.uuid5(KEYS, f"{p.subject}|{match_id}|{key}") if key else None
    with db.tx(p.scope_for(match_id)) as conn:
        get_match_or_404(conn, p, match_id)
        if hid and _asked_before(conn, hid, body.text):
            return {"hypothesis_id": hid}
        # a question makes the agent read the data of the match: that is processing, which must still be allowed
        if "processing" not in consent.valid_scope(conn, match_id):
            raise ApiError(ErrorCode.CONSENT_REQUIRED, {"scope": "processing"})
        status = matches.status(conn, match_id)
    if status["status"] != "ready":
        raise ApiError(ErrorCode.MATCH_NOT_READY)
    try:
        asked = request.app.state.agent.ask(match_id, body.text, hid)
    except AgentUnavailable as e:
        raise ApiError(ErrorCode.AGENT_BUSY if isinstance(e, AgentBusy) else ErrorCode.AGENT_UNAVAILABLE) from e
    if hid:  # two requests at once with this key: the agent has kept the question of one of them
        with db.tx() as conn:
            _asked_before(conn, hid, body.text)
    return {"hypothesis_id": asked}


@router.get("/hypotheses/{hypothesis_id}", response_model=schemas.HypothesisOut)
def get_hypothesis(hypothesis_id: uuid.UUID, request: Request, p: Principal = Depends(admin_only)):
    with request.app.state.db.tx() as conn:
        row = questions.get(conn, hypothesis_id)
    if not row:
        raise ApiError(ErrorCode.NOT_FOUND)
    return {**row, "id": str(row["id"]), "match_id": str(row["match_id"])}


@router.get("/matches/{match_id}/hypotheses", response_model=schemas.HypothesisList)
def list_hypotheses(match_id: uuid.UUID, request: Request, p: Principal = Depends(admin_only),
                    limit: int = Query(100, ge=1, le=200), cursor: str | None = None):
    before = after_time(cursor)
    with request.app.state.db.tx(p.scope_for(match_id)) as conn:
        get_match_or_404(conn, p, match_id)
        rows = questions.of_match(conn, match_id, before=before, limit=limit + 1)
    return page(rows, limit, "created_at", "id")

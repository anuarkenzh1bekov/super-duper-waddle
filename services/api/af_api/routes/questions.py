"""Questions to the agent. Share-link viewers cannot ask or read answers (admin only)."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from af_api import schemas
from af_api.agent_client import AgentBusy, AgentUnavailable
from af_api.errors import ApiError
from af_api.ratelimit import question_limit
from af_api.repo import consent, matches, questions
from af_api.routes.matches import get_match_or_404
from af_api.security import Principal, admin_only
from af_contracts import MAX_QUESTION_CHARS, ErrorCode

router = APIRouter(prefix="/v1", tags=["questions"])


class QuestionIn(BaseModel):
    text: str = Field(min_length=1, max_length=MAX_QUESTION_CHARS)


@router.post("/matches/{match_id}/questions", status_code=202, response_model=schemas.QuestionAccepted)
def ask(match_id: uuid.UUID, body: QuestionIn, request: Request, p: Principal = Depends(admin_only),
        _limit: None = Depends(question_limit)):
    with request.app.state.db.tx(p.scope_for(match_id)) as conn:
        get_match_or_404(conn, p, match_id)
        # a question makes the agent read the data of the match: that is processing, which must still be allowed
        if "processing" not in consent.valid_scope(conn, match_id):
            raise ApiError(ErrorCode.CONSENT_REQUIRED, {"scope": "processing"})
        status = matches.status(conn, match_id)
    if status["status"] != "ready":
        raise ApiError(ErrorCode.MATCH_NOT_READY)
    try:
        hid = request.app.state.agent.ask(match_id, body.text)
    except AgentUnavailable as e:
        raise ApiError(ErrorCode.AGENT_BUSY if isinstance(e, AgentBusy) else ErrorCode.AGENT_UNAVAILABLE) from e
    return {"hypothesis_id": hid}


@router.get("/hypotheses/{hypothesis_id}", response_model=schemas.HypothesisOut)
def get_hypothesis(hypothesis_id: uuid.UUID, request: Request, p: Principal = Depends(admin_only)):
    with request.app.state.db.tx() as conn:
        row = questions.get(conn, hypothesis_id)
    if not row:
        raise ApiError(ErrorCode.NOT_FOUND)
    return {**row, "id": str(row["id"]), "match_id": str(row["match_id"])}


@router.get("/matches/{match_id}/hypotheses", response_model=schemas.HypothesisList)
def list_hypotheses(match_id: uuid.UUID, request: Request, p: Principal = Depends(admin_only)):
    with request.app.state.db.tx(p.scope_for(match_id)) as conn:
        get_match_or_404(conn, p, match_id)
        rows = questions.of_match(conn, match_id)
    return {"items": [{**r, "id": str(r["id"]), "match_id": str(r["match_id"])} for r in rows]}

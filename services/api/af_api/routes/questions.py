"""Questions to the agent. Share-link viewers cannot ask or read answers (admin only)."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from af_api import schemas
from af_api.agent_client import AgentBusy, AgentUnavailable
from af_api.errors import ApiError
from af_api.ratelimit import question_limit
from af_api.routes.matches import get_match_or_404
from af_api.security import Principal, admin_only
from af_contracts import MAX_QUESTION_CHARS, ErrorCode

router = APIRouter(prefix="/v1", tags=["questions"])


class QuestionIn(BaseModel):
    text: str = Field(min_length=1, max_length=MAX_QUESTION_CHARS)


@router.post("/matches/{match_id}/questions", status_code=202, response_model=schemas.QuestionAccepted)
def ask(match_id: uuid.UUID, body: QuestionIn, request: Request, p: Principal = Depends(admin_only),
        _limit: None = Depends(question_limit)):
    with request.app.state.db.tx(p.scope) as conn:
        get_match_or_404(conn, p, match_id)
        status = conn.execute("select status from read.match_status where match_id=%s", [match_id]).fetchone()
    if status["status"] != "ready":
        raise ApiError(ErrorCode.MATCH_NOT_READY)
    try:
        hid = request.app.state.agent.ask(match_id, body.text)
    except AgentUnavailable as e:
        raise ApiError(ErrorCode.AGENT_BUSY if isinstance(e, AgentBusy) else ErrorCode.AGENT_UNAVAILABLE) from e
    return {"hypothesis_id": hid}


_COLS = ("id, match_id, question, status, kind, verdict, reason, answer_text, text_source, answer_status,"
         " assumptions, warnings, error, llm_calls, created_at, finished_at")


@router.get("/hypotheses/{hypothesis_id}", response_model=schemas.HypothesisOut)
def get_hypothesis(hypothesis_id: uuid.UUID, request: Request, p: Principal = Depends(admin_only)):
    with request.app.state.db.tx() as conn:
        row = conn.execute(f"select {_COLS}, results from agent.hypothesis where id=%s", [hypothesis_id]).fetchone()
    if not row:
        raise ApiError(ErrorCode.NOT_FOUND)
    return {**row, "id": str(row["id"]), "match_id": str(row["match_id"])}


@router.get("/matches/{match_id}/hypotheses", response_model=schemas.HypothesisList)
def list_hypotheses(match_id: uuid.UUID, request: Request, p: Principal = Depends(admin_only)):
    with request.app.state.db.tx(p.scope) as conn:
        get_match_or_404(conn, p, match_id)
        rows = conn.execute(f"select {_COLS} from agent.hypothesis where match_id=%s"
                            " order by created_at desc limit 100", [match_id]).fetchall()
    return {"items": [{**r, "id": str(r["id"]), "match_id": str(r["match_id"])} for r in rows]}

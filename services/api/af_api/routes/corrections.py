from __future__ import annotations

import json
import uuid
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field, model_validator

from af_contracts import ErrorCode
from af_api.errors import ApiError
from af_api.routes.matches import get_match_or_404
from af_api.security import Principal, admin_only, current_principal

router = APIRouter(prefix="/v1", tags=["corrections"])
EDITABLE = {"type_code", "t_ms", "team_side", "x_cm", "y_cm", "outcome"}
ADDABLE = EDITABLE | {"t_end_ms", "period_no", "attrs", "x2_cm", "y2_cm"}


class CorrectionIn(BaseModel):
    # MVP only corrects events; track and period corrections come together with their recalculation
    target_kind: Literal["event"] = "event"
    action: Literal["delete", "edit", "add"]
    target_id: int | None = None
    payload: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _shape(self):
        if self.action == "add":
            if self.target_id is not None or not {"type_code", "t_ms"} <= set(self.payload):
                raise ValueError("add needs payload.type_code and payload.t_ms and no target_id")
            bad = set(self.payload) - ADDABLE
        else:
            if self.target_id is None:
                raise ValueError("target_id is required")
            bad = set(self.payload) - EDITABLE if self.action == "edit" else set(self.payload)
            if self.action == "edit" and not self.payload:
                raise ValueError("edit needs payload")
        if bad:
            raise ValueError(f"unexpected payload keys: {sorted(bad)}")
        return self


@router.post("/matches/{match_id}/corrections", status_code=201)
def add_correction(match_id: uuid.UUID, body: CorrectionIn, request: Request, p: Principal = Depends(admin_only)):
    with request.app.state.db.tx(p.scope) as conn:
        m = get_match_or_404(conn, p, match_id)
        active = conn.execute("select run_id from perception.active_run where match_id=%s", [match_id]).fetchone()
        if not active:
            raise ApiError(ErrorCode.MATCH_NOT_READY)
        if body.action == "add":
            ok = conn.execute("select 1 from read.sport_event_types where sport=%s and code=%s",
                              [m["sport"], body.payload["type_code"]]).fetchone()
            if not ok:
                raise ApiError(ErrorCode.VALIDATION, {"field": "payload.type_code"})
            before, anchor = None, {"type_code": body.payload["type_code"], "t_ms": body.payload["t_ms"],
                                    "team_side": body.payload.get("team_side")}
        else:
            ev = conn.execute("select type_code, t_ms, team_side, outcome, x_cm, y_cm from read.events_effective"
                              " where match_id=%s and event_id=%s", [match_id, body.target_id]).fetchone()
            if not ev:
                raise ApiError(ErrorCode.NOT_FOUND)
            before = dict(ev)
            anchor = {"type_code": ev["type_code"], "t_ms": ev["t_ms"], "team_side": ev["team_side"]}
        cid = conn.execute(
            "insert into core.correction (match_id, run_id, target_kind, target_id, action, payload, before,"
            " anchor, author) values (%s,%s,'event',%s,%s,%s,%s,%s,%s) returning id",
            [match_id, active["run_id"], body.target_id, body.action, json.dumps(body.payload),
             json.dumps(before) if before else None, json.dumps(anchor), p.subject]).fetchone()["id"]
    return {"id": cid}


@router.delete("/corrections/{correction_id}")
def revert_correction(correction_id: int, request: Request, p: Principal = Depends(admin_only)):
    with request.app.state.db.tx() as conn:
        row = conn.execute("update core.correction set reverted_at=now() where id=%s and reverted_at is null"
                           " returning id", [correction_id]).fetchone()
        if not row:
            raise ApiError(ErrorCode.NOT_FOUND)
    return {"reverted": correction_id}


@router.get("/matches/{match_id}/corrections")
def list_corrections(match_id: uuid.UUID, request: Request, p: Principal = Depends(admin_only),
                     status: Literal["applied", "unmatched", "reverted"] | None = Query(None)):
    where, args = "match_id=%s", [match_id]
    if status == "reverted":
        where += " and reverted_at is not null"
    elif status:
        where += " and reverted_at is null and match_status=%s"
        args.append(status)
    with request.app.state.db.tx() as conn:
        get_match_or_404(conn, p, match_id)
        rows = conn.execute("select id, run_id, target_kind, target_id, action, payload, anchor, match_status,"
                            " created_at, reverted_at from core.correction where " + where + " order by id desc",
                            args).fetchall()
    return {"items": [{**r, "run_id": str(r["run_id"])} for r in rows]}

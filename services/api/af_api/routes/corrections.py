from __future__ import annotations

import json
import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from af_api import schemas
from af_api.errors import ApiError
from af_api.routes.matches import get_match_or_404
from af_api.security import Principal, admin_only
from af_contracts import ErrorCode
from af_sports import get_sport

router = APIRouter(prefix="/v1", tags=["corrections"])
OUTSIDE_CM = 1000  # the ball may be up to 10 m outside the lines

Millis = Annotated[int, Field(ge=0, le=24 * 3600_000)]
Centimetres = Annotated[int, Field(ge=-100_000, le=100_000)]  # the size of the field is checked separately


class EventEdit(BaseModel):
    """Fields of an event that can be changed. Types are strict: "7" and 12.5 are not whole numbers."""

    model_config = ConfigDict(extra="forbid", strict=True)

    type_code: str = Field(default=None, min_length=1, max_length=50)
    t_ms: Millis = None
    team_side: Literal["A", "B"] = None
    x_cm: Centimetres = None
    y_cm: Centimetres = None
    outcome: Literal["success", "fail"] = None


class EventAdd(EventEdit):
    type_code: str = Field(min_length=1, max_length=50)
    t_ms: Millis
    t_end_ms: Millis = None
    period_no: int = Field(default=None, ge=1, le=20)
    x2_cm: Centimetres = None
    y2_cm: Centimetres = None
    attrs: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _order(self):
        if self.t_end_ms is not None and self.t_end_ms < self.t_ms:
            raise ValueError("t_end_ms is before t_ms")
        return self


class CorrectionIn(BaseModel):
    # MVP only corrects events; track and period corrections come together with their recalculation
    target_kind: Literal["event"] = "event"
    action: Literal["delete", "edit", "add"]
    target_id: int | None = Field(default=None, ge=1, lt=2**63)
    payload: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _shape(self):
        if (self.action == "add") != (self.target_id is None):
            raise ValueError("target_id is required for edit and delete and must be absent for add")
        if self.action == "delete":
            if self.payload:
                raise ValueError("delete has no payload")
            return self
        try:
            data = (EventAdd if self.action == "add" else EventEdit).model_validate(self.payload)
        except ValidationError as e:
            first = e.errors()[0]
            raise ValueError(f"payload.{'.'.join(map(str, first['loc']))}: {first['type']}") from e
        self.payload = data.model_dump(exclude_unset=True)
        if not self.payload:
            raise ValueError("edit needs payload")
        return self


def _check_against_sport(match: dict, payload: dict[str, Any]) -> None:
    """What depends on the match: event types of the sport, their attributes and the size of the field."""
    sport = get_sport(match["sport"])
    if "type_code" in payload:
        try:
            etype = sport.event_type(payload["type_code"])
        except KeyError as e:
            raise ApiError(ErrorCode.VALIDATION, {"field": "payload.type_code"}) from e
        bad = etype.attr_errors(payload.get("attrs") or {})
        if bad:
            raise ApiError(ErrorCode.VALIDATION, {"field": f"payload.attrs.{bad[0]}"})
    for axis, size in (("x", match["pitch_length_cm"]), ("y", match["pitch_width_cm"])):
        for key in (f"{axis}_cm", f"{axis}2_cm"):
            if key in payload and not -OUTSIDE_CM <= payload[key] <= size + OUTSIDE_CM:
                raise ApiError(ErrorCode.VALIDATION, {"field": f"payload.{key}", "max": size + OUTSIDE_CM})


@router.post("/matches/{match_id}/corrections", status_code=201, response_model=schemas.CorrectionCreated)
def add_correction(match_id: uuid.UUID, body: CorrectionIn, request: Request, p: Principal = Depends(admin_only)):
    with request.app.state.db.tx(p.scope) as conn:
        m = get_match_or_404(conn, p, match_id)
        _check_against_sport(m, body.payload)
        # waits for a run that is being activated right now, so the correction cannot land on the old run
        conn.execute("select 1 from core.match where id=%s for share", [match_id])
        active = conn.execute("select run_id from perception.active_run where match_id=%s", [match_id]).fetchone()
        if not active:
            raise ApiError(ErrorCode.MATCH_NOT_READY)
        if body.action == "add":
            before, anchor = None, {k: body.payload.get(k) for k in ("type_code", "t_ms", "team_side")}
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


@router.delete("/corrections/{correction_id}", response_model=schemas.CorrectionReverted)
def revert_correction(correction_id: int, request: Request, p: Principal = Depends(admin_only)):
    with request.app.state.db.tx() as conn:
        row = conn.execute("update core.correction set reverted_at=now() where id=%s and reverted_at is null"
                           " returning id", [correction_id]).fetchone()
        if not row:
            raise ApiError(ErrorCode.NOT_FOUND)
    return {"reverted": correction_id}


@router.get("/matches/{match_id}/corrections", response_model=schemas.CorrectionList)
def list_corrections(match_id: uuid.UUID, request: Request, p: Principal = Depends(admin_only),
                     status: Literal["applied", "unmatched", "reverted"] | None = Query(None)):
    # corrections of the active run only: older runs keep their own copies
    where = "match_id=%s and run_id = (select run_id from perception.active_run where match_id=%s)"
    args: list = [match_id, match_id]
    if status == "reverted":
        where += " and reverted_at is not null"
    elif status:
        where += " and reverted_at is null and match_status=%s"
        args.append(status)
    with request.app.state.db.tx() as conn:
        get_match_or_404(conn, p, match_id)
        rows = conn.execute("select id, run_id, target_kind, target_id, action, payload, anchor, match_status, match_reason,"
                            " created_at, reverted_at from core.correction where " + where + " order by id desc",
                            args).fetchall()
    return {"items": [{**r, "run_id": str(r["run_id"])} for r in rows]}

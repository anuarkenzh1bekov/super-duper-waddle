from __future__ import annotations

import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from af_api import schemas
from af_api.errors import ApiError
from af_api.idempotency import run_idempotent
from af_api.paging import after_number, page
from af_api.repo import audit, corrections, matches, periods, runs
from af_api.routes.matches import get_match_or_404
from af_api.routing import RepeatingRoute
from af_api.security import Principal, admin_only
from af_contracts import ErrorCode
from af_sports import get_sport

router = APIRouter(prefix="/v1", tags=["corrections"], route_class=RepeatingRoute)
OUTSIDE_CM = 1000  # the ball may be up to 10 m outside the lines

Millis = Annotated[int, Field(ge=0, le=24 * 3600_000)]
Centimetres = Annotated[int, Field(ge=-100_000, le=100_000)]  # the size of the field is checked separately


OMITTED: Any = None  # the field may be left out, but null is not a value


class EventEdit(BaseModel):
    """Fields of an event that can be changed. Types are strict: "7" and 12.5 are not whole numbers."""

    model_config = ConfigDict(extra="forbid", strict=True)

    type_code: str = Field(default=OMITTED, min_length=1, max_length=50)
    t_ms: Millis = OMITTED
    team_side: Literal["A", "B"] = OMITTED
    x_cm: Centimetres = OMITTED
    y_cm: Centimetres = OMITTED
    outcome: Literal["success", "fail"] = OMITTED
    attrs: dict[str, Any] = OMITTED  # replaces the whole object of the attributes, it is not merged


class EventAdd(EventEdit):
    type_code: str = Field(min_length=1, max_length=50)
    t_ms: Millis
    t_end_ms: Millis = OMITTED
    period_no: int = Field(default=OMITTED, ge=1, le=20)
    x2_cm: Centimetres = OMITTED
    y2_cm: Centimetres = OMITTED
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
    """What depends on the match alone: event types of the sport, their attributes and the size of the field. The
    attributes of an event whose type is not in the payload are checked later, against the event (see _check_state)."""
    sport = get_sport(match["sport"])
    if "type_code" in payload:
        try:
            etype = sport.event_type(payload["type_code"])
        except KeyError as e:
            raise ApiError(ErrorCode.VALIDATION, {"field": "payload.type_code"}) from e
        if "attrs" in payload:
            _attrs_fit(etype, payload["attrs"], "payload.attrs")
    for axis, size in (("x", match["pitch_length_cm"]), ("y", match["pitch_width_cm"])):
        for key in (f"{axis}_cm", f"{axis}2_cm"):
            if key in payload and not -OUTSIDE_CM <= payload[key] <= size + OUTSIDE_CM:
                raise ApiError(ErrorCode.VALIDATION, {"field": f"payload.{key}", "max": size + OUTSIDE_CM})


def _attrs_fit(etype, attrs: dict[str, Any], field: str) -> None:
    bad = etype.attr_errors(attrs or {})
    if bad:
        raise ApiError(ErrorCode.VALIDATION, {"field": f"{field}.{bad[0]}"})


def _check_state(conn, match: dict, match_id: uuid.UUID, action: str, payload: dict[str, Any],
                 before: dict[str, Any] | None) -> None:
    """What depends on the event as it is now, on the periods and on the length of the video. Runs under the lock of the
    match, so the periods and the active run are the ones the correction will land on."""
    sport = get_sport(match["sport"])
    if before is not None:
        if "type_code" in payload and "attrs" not in payload:
            # the attributes stay: they must fit the new type, otherwise the coach has to send new ones
            if sport.event_type(payload["type_code"]).attr_errors(before["attrs"] or {}):
                raise ApiError(ErrorCode.VALIDATION, {"field": "payload.type_code", "reason": "attrs_of_other_type"})
        elif "attrs" in payload and "type_code" not in payload:
            _attrs_fit(sport.event_type(before["type_code"]), payload["attrs"], "payload.attrs")
    duration = periods.video_duration_ms(conn, match_id)  # unknown until the video is ready: then nothing to check
    for key in ("t_ms", "t_end_ms"):
        if key in payload and duration is not None and payload[key] > duration:
            raise ApiError(ErrorCode.VALIDATION, {"field": f"payload.{key}", "max": duration})
    eff = periods.effective(conn, match_id)
    if not eff:
        return
    if action == "add" and payload.get("period_no") is not None:
        period = next((x for x in eff if x["period_no"] == payload["period_no"]), None)
        if period is None or not periods.contains(period, payload["t_ms"]):
            raise ApiError(ErrorCode.VALIDATION, {"field": "payload.period_no"})
    if action == "edit" and before is not None and before["period_no"] is not None and "t_ms" in payload:
        # a moved event must stay in the period it is in; an event outside of the periods is not held to one
        period = next((x for x in eff if x["period_no"] == before["period_no"]), None)
        if period is not None and not periods.contains(period, payload["t_ms"]):
            raise ApiError(ErrorCode.VALIDATION, {"field": "payload.t_ms", "reason": "outside_period"})


@router.post("/matches/{match_id}/corrections", status_code=201, response_model=schemas.CorrectionCreated)
def add_correction(match_id: uuid.UUID, body: CorrectionIn, request: Request, p: Principal = Depends(admin_only)):
    def do():
        _check_against_sport(m, body.payload)
        # waits for a run that is being activated right now, so the correction cannot land on the old run
        matches.lock_shared(conn, match_id)
        run_id = runs.active_id(conn, match_id)
        if not run_id:
            raise ApiError(ErrorCode.MATCH_NOT_READY)
        if body.target_id is None:  # add
            before, anchor = None, {k: body.payload.get(k) for k in ("type_code", "t_ms", "team_side")}
        else:
            before = corrections.event(conn, match_id, body.target_id)
            if not before:
                raise ApiError(ErrorCode.NOT_FOUND)
            anchor = {"type_code": before["type_code"], "t_ms": before["t_ms"], "team_side": before["team_side"]}
        _check_state(conn, m, match_id, body.action, body.payload, before)
        cid = corrections.add(conn, match_id, run_id, target_id=body.target_id, action=body.action,
                              payload=body.payload, before=before, anchor=anchor, author=p.subject)
        audit.record(conn, p.subject, "correction.add", match_id, correction_id=cid, action=body.action,
                     target_id=body.target_id, run_id=run_id)
        return 201, {"id": cid}

    with request.app.state.db.tx(p.scope_for(match_id)) as conn:
        m = get_match_or_404(conn, p, match_id)
        # an added event has no natural key: without this a request repeated after a lost answer adds it twice
        status, resp = run_idempotent(request, conn, p, f"POST /matches/{match_id}/corrections", body.model_dump(), do)
    return JSONResponse(resp, status_code=status)


@router.delete("/corrections/{correction_id}", response_model=schemas.CorrectionReverted)
def revert_correction(correction_id: int, request: Request, p: Principal = Depends(admin_only)):
    with request.app.state.db.tx() as conn:
        row = corrections.get(conn, correction_id)
        if not row or row["reverted_at"] is not None:
            raise ApiError(ErrorCode.NOT_FOUND)
        match_id = row["match_id"]
        # the same lock as an activation: an activation under way finishes first, and the check below sees its result
        matches.lock_shared(conn, match_id)
        row = corrections.get(conn, correction_id)
        if not row or row["reverted_at"] is not None:
            raise ApiError(ErrorCode.NOT_FOUND)
        active = runs.active_id(conn, match_id)
        if row["run_id"] != active:
            # the coach sees the copy in the active run: that is the one to revert now
            root = row["origin_correction_id"] or row["id"]
            current = corrections.active_copy(conn, match_id, active, root)
            raise ApiError(ErrorCode.CONFLICT, {"reason": "correction_of_inactive_run", "current_id": current})
        if not corrections.revert(conn, correction_id, p.subject):  # the lock is shared: two reverts can come this far
            raise ApiError(ErrorCode.NOT_FOUND)
        audit.record(conn, p.subject, "correction.revert", match_id, correction_id=correction_id)
    return {"reverted": correction_id}


@router.get("/matches/{match_id}/corrections", response_model=schemas.CorrectionList)
def list_corrections(match_id: uuid.UUID, request: Request, p: Principal = Depends(admin_only),
                     status: Literal["applied", "unmatched", "reverted"] | None = Query(None),
                     limit: int = Query(100, ge=1, le=500), cursor: str | None = None):
    before = after_number(cursor)
    with request.app.state.db.tx() as conn:
        get_match_or_404(conn, p, match_id)
        rows = corrections.of_active_run(conn, match_id, status, before=before, limit=limit + 1)
    return page(rows, limit, "id")

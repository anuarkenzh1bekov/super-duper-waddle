"""Halves and sets of a match set by the coach: their times and the direction in which team A attacks.

They replace the detected periods as a whole and stay for later runs of the match. Zones ("final third") and everything
the agent computes per period follow them; stored metrics do not depend on periods."""

from __future__ import annotations

import uuid
from itertools import pairwise
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from af_api import schemas
from af_api.errors import ApiError
from af_api.repo import audit, periods
from af_api.routes.matches import get_match_or_404
from af_api.routing import RepeatingRoute
from af_api.security import Principal, admin_only, current_principal
from af_contracts import ErrorCode

router = APIRouter(prefix="/v1/matches/{match_id}/periods", tags=["periods"], route_class=RepeatingRoute)
Millis = Annotated[int, Field(ge=0, le=24 * 3600_000)]


class PeriodIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    period_no: int = Field(ge=1, le=20)
    kind: Literal["half", "set", "extra"]
    t_start_ms: Millis
    t_end_ms: Millis
    side_a_attacks: Literal["+x", "-x"]


class PeriodsIn(BaseModel):
    periods: list[PeriodIn] = Field(min_length=1, max_length=20)

    @model_validator(mode="after")
    def _in_order(self):
        for p in self.periods:
            if p.t_end_ms <= p.t_start_ms:
                raise ValueError(f"period {p.period_no} ends before it starts")
        for a, b in pairwise(self.periods):
            if b.period_no <= a.period_no or b.t_start_ms < a.t_end_ms:
                raise ValueError("periods must be in order and must not overlap")
        return self


def _listing(conn, match_id: uuid.UUID) -> dict:
    eff = periods.effective(conn, match_id)
    return {"items": eff, "events_outside": periods.events_outside(conn, match_id, eff)}


@router.get("", response_model=schemas.PeriodList)
def get_periods(match_id: uuid.UUID, request: Request, p: Principal = Depends(current_principal)):
    with request.app.state.db.tx(p.scope_for(match_id)) as conn:
        get_match_or_404(conn, p, match_id)
        return _listing(conn, match_id)


@router.put("", response_model=schemas.PeriodList)
def set_periods(match_id: uuid.UUID, body: PeriodsIn, request: Request, p: Principal = Depends(admin_only)):
    """Replace all periods of the match. Send the whole list, also when only one of them is wrong."""
    with request.app.state.db.tx(p.scope_for(match_id)) as conn:
        get_match_or_404(conn, p, match_id)
        length = periods.video_duration_ms(conn, match_id)
        if length is not None and body.periods[-1].t_end_ms > length:
            raise ApiError(ErrorCode.VALIDATION, {"field": "periods", "max": length})
        periods.replace(conn, match_id, [x.model_dump() for x in body.periods])
        audit.record(conn, p.subject, "periods.set", match_id, periods=[x.model_dump() for x in body.periods])
        return _listing(conn, match_id)


@router.delete("", response_model=schemas.PeriodList)
def reset_periods(match_id: uuid.UUID, request: Request, p: Principal = Depends(admin_only)):
    """Forget the manual periods and return to the detected ones."""
    with request.app.state.db.tx(p.scope_for(match_id)) as conn:
        get_match_or_404(conn, p, match_id)
        if periods.replace(conn, match_id, []):
            audit.record(conn, p.subject, "periods.reset", match_id)
        return _listing(conn, match_id)

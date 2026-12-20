from __future__ import annotations

from fastapi import APIRouter, Request

from af_api.errors import problem
from af_contracts import ErrorCode

router = APIRouter()


@router.get("/healthz")
def healthz():
    return {"status": "ok"}


@router.get("/readyz")
def readyz(request: Request):
    try:
        request.app.state.db.check()
    except Exception:  # noqa: BLE001
        return problem(ErrorCode.INTERNAL, 503)
    return {"status": "ready"}

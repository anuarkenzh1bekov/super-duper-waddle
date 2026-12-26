from __future__ import annotations

import logging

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
    except Exception:  # noqa: BLE001 - any reason means "not ready"
        logging.getLogger("af.api").warning("not ready: the database does not answer", exc_info=True)
        return problem(ErrorCode.SERVICE_UNAVAILABLE, 503)
    return {"status": "ready"}

"""API errors in problem+json format: only ``code`` and ``params``, no localized text."""

from __future__ import annotations

from typing import Any

import psycopg
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from af_common.runs import gate_error_code
from af_contracts import ErrorCode

STATUS = {
    ErrorCode.UNAUTHENTICATED: 401, ErrorCode.FORBIDDEN: 403, ErrorCode.NOT_FOUND: 404,
    ErrorCode.VALIDATION: 422, ErrorCode.CONSENT_REQUIRED: 422, ErrorCode.CSRF: 403,
    ErrorCode.RATE_LIMITED: 429, ErrorCode.CONFLICT: 409, ErrorCode.IDEMPOTENCY_MISMATCH: 422,
    ErrorCode.MATCH_NOT_READY: 409, ErrorCode.UPLOAD_TOO_LARGE: 413, ErrorCode.UPLOAD_STATE: 409,
    ErrorCode.RUN_NOT_ACTIVATABLE: 409, ErrorCode.NO_INPUT_EXPECTED: 409, ErrorCode.LINK_INVALID: 404,
    ErrorCode.AGENT_UNAVAILABLE: 503, ErrorCode.INTERNAL: 500,
}


class ApiError(Exception):
    def __init__(self, code: ErrorCode | str, params: dict[str, Any] | None = None) -> None:
        self.code = ErrorCode(code)
        self.params = params or {}
        self.status = STATUS[self.code]


def problem(code: ErrorCode, status: int, params: dict[str, Any] | None = None) -> JSONResponse:
    return JSONResponse(
        {"type": "about:blank", "title": code.value, "status": status, "code": code.value,
         "params": params or {}},
        status_code=status, media_type="application/problem+json")


def install(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def _api(_: Request, e: ApiError):
        resp = problem(e.code, e.status, e.params)
        if e.code == ErrorCode.RATE_LIMITED and "retry_after_seconds" in e.params:
            resp.headers["Retry-After"] = str(e.params["retry_after_seconds"])
        return resp

    @app.exception_handler(RequestValidationError)
    async def _val(_: Request, e: RequestValidationError):
        errs = [{"loc": [str(p) for p in x["loc"]], "type": x["type"]} for x in e.errors()]
        return problem(ErrorCode.VALIDATION, 422, {"errors": errs})

    @app.exception_handler(StarletteHTTPException)
    async def _http(_: Request, e: StarletteHTTPException):
        code = {404: ErrorCode.NOT_FOUND, 405: ErrorCode.VALIDATION, 401: ErrorCode.UNAUTHENTICATED,
                403: ErrorCode.FORBIDDEN}.get(e.status_code, ErrorCode.INTERNAL)
        return problem(code, e.status_code)

    @app.exception_handler(psycopg.Error)
    async def _db(_: Request, e: psycopg.Error):
        code = gate_error_code(e)
        if code:
            return problem(ErrorCode(code), STATUS[ErrorCode(code)])
        if isinstance(e, psycopg.errors.UniqueViolation):
            return problem(ErrorCode.CONFLICT, 409)
        import logging
        logging.getLogger("af.api").exception("database error")
        return problem(ErrorCode.INTERNAL, 500)

    @app.exception_handler(Exception)
    async def _any(_: Request, e: Exception):
        import logging
        logging.getLogger("af.api").exception("unhandled error")
        return problem(ErrorCode.INTERNAL, 500)

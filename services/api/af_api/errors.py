"""API errors in problem+json format: only ``code`` and ``params``, no localized text.

The client gets a code; the log gets the reason. Refusals (4xx) add their code and details to the access line,
failures (5xx) are logged separately with the exception."""

from __future__ import annotations

import logging
from typing import Any

import psycopg
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from af_api.observe import note
from af_common.jsonlog import redact
from af_common.runs import gate_error_code
from af_common.s3 import StorageError
from af_contracts import ErrorCode

log = logging.getLogger("af.api")

STATUS = {
    ErrorCode.BAD_REQUEST: 400, ErrorCode.METHOD_NOT_ALLOWED: 405, ErrorCode.UNAUTHENTICATED: 401, ErrorCode.FORBIDDEN: 403, ErrorCode.NOT_FOUND: 404,
    ErrorCode.VALIDATION: 422, ErrorCode.CONSENT_REQUIRED: 422, ErrorCode.CSRF: 403,
    ErrorCode.RATE_LIMITED: 429, ErrorCode.CONFLICT: 409, ErrorCode.IDEMPOTENCY_MISMATCH: 422,
    ErrorCode.MATCH_NOT_READY: 409, ErrorCode.UPLOAD_TOO_LARGE: 413, ErrorCode.UPLOAD_STATE: 409,
    ErrorCode.RUN_NOT_ACTIVATABLE: 409, ErrorCode.NO_INPUT_EXPECTED: 409, ErrorCode.LINK_INVALID: 404,
    ErrorCode.AGENT_UNAVAILABLE: 503, ErrorCode.AGENT_BUSY: 503,
    ErrorCode.SERVICE_UNAVAILABLE: 503, ErrorCode.INTERNAL: 500,
}
RETRY_SECONDS = 5


class ApiError(Exception):
    def __init__(self, code: ErrorCode | str, params: dict[str, Any] | None = None) -> None:
        self.code = ErrorCode(code)
        self.params = params or {}
        self.status = STATUS[self.code]
        super().__init__(self.code.value)


def problem(code: ErrorCode, status: int, params: dict[str, Any] | None = None) -> JSONResponse:
    resp = JSONResponse(
        {"type": "about:blank", "title": code.value, "status": status, "code": code.value,
         "params": params or {}},
        status_code=status, media_type="application/problem+json")
    if code == ErrorCode.RATE_LIMITED and params and "retry_after_seconds" in params:
        resp.headers["Retry-After"] = str(params["retry_after_seconds"])
    elif code in (ErrorCode.SERVICE_UNAVAILABLE, ErrorCode.AGENT_BUSY):
        resp.headers["Retry-After"] = str(RETRY_SECONDS)
    return resp


def _what(request: Request) -> str:
    return f"{request.method} {redact(request.url.path)}"


def unexpected(request: Request) -> JSONResponse:
    """Answer for an error nobody expected. Call it from an ``except`` block."""
    log.error("unexpected error in %s", _what(request), exc_info=True)
    note(request, error_code=ErrorCode.INTERNAL.value)
    return problem(ErrorCode.INTERNAL, 500)


def install(app: FastAPI) -> None:
    def answer(request: Request, code: ErrorCode, params: dict[str, Any] | None = None,
               status: int | None = None, **reason: Any) -> JSONResponse:
        note(request, error_code=code.value, **reason)
        return problem(code, status or STATUS[code], params)

    @app.exception_handler(ApiError)
    async def _api(request: Request, e: ApiError):
        if e.status >= 500:
            log.error("%s failed: %s", _what(request), e.code.value, exc_info=e, extra={"params": e.params})
        if e.params:
            note(request, params=e.params)
        return answer(request, e.code, e.params)

    @app.exception_handler(RequestValidationError)
    async def _val(request: Request, e: RequestValidationError):
        errs = [{"loc": [str(p) for p in x["loc"]], "type": x["type"]} for x in e.errors()]
        # names and kinds only: the values belong to the user
        return answer(request, ErrorCode.VALIDATION, {"errors": errs},
                      problems=[f"{'.'.join(x['loc'])}: {x['type']}" for x in errs])

    @app.exception_handler(StarletteHTTPException)
    async def _http(request: Request, e: StarletteHTTPException):
        code = {404: ErrorCode.NOT_FOUND, 401: ErrorCode.UNAUTHENTICATED, 403: ErrorCode.FORBIDDEN,
                405: ErrorCode.METHOD_NOT_ALLOWED}.get(e.status_code)
        if code is None:
            code = ErrorCode.BAD_REQUEST if e.status_code < 500 else ErrorCode.INTERNAL
        resp = answer(request, code, status=e.status_code, reason=str(e.detail))
        resp.headers.update(e.headers or {})  # 405 names the methods that are allowed
        return resp

    @app.exception_handler(psycopg.Error)
    async def _db(request: Request, e: psycopg.Error):
        gate = gate_error_code(e)
        if gate:
            return answer(request, ErrorCode(gate), reason=e.diag.message_primary)
        if isinstance(e, psycopg.IntegrityError):  # a parallel request was faster (duplicate, deleted parent row)
            log.warning("%s conflicts with other data", _what(request), exc_info=e)
            return answer(request, ErrorCode.CONFLICT)
        if isinstance(e, psycopg.DataError):  # a value the database cannot store: a zero byte, a huge number
            log.warning("%s has a value the database does not accept", _what(request), exc_info=e)
            return answer(request, ErrorCode.VALIDATION)
        if isinstance(e, psycopg.OperationalError):  # unreachable, no free connection, timeout, deadlock
            log.error("%s failed: the database is not available", _what(request), exc_info=e)
            return answer(request, ErrorCode.SERVICE_UNAVAILABLE)
        log.error("%s failed: database error", _what(request), exc_info=e)
        return answer(request, ErrorCode.INTERNAL)

    async def _storage(request: Request, e: Exception):
        log.error("%s failed: object storage error", _what(request), exc_info=e)
        return answer(request, ErrorCode.SERVICE_UNAVAILABLE)

    for exc in (BotoCoreError, ClientError, StorageError):
        app.add_exception_handler(exc, _storage)

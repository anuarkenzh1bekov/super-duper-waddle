"""Idempotency-Key: a repeated request returns the stored response."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import Request

from af_api.errors import ApiError
from af_api.repo import idempotency
from af_api.security import Principal
from af_common.hashing import stable_hash
from af_contracts import ErrorCode


def given_key(request: Request) -> str | None:
    key = request.headers.get("idempotency-key")
    if key and len(key) > 200:
        raise ApiError(ErrorCode.VALIDATION, {"field": "Idempotency-Key"})
    return key


def stored_answer(request: Request, conn, principal: Principal, endpoint: str, body: Any) -> tuple[int, dict] | None:
    """The answer stored for this key, if any. Reads without the lock: a request that wants to do slow work before it
    takes the lock (a storage call) may first see that the answer is already there. run_idempotent checks again."""
    key = given_key(request)
    if not key:
        return None
    row = idempotency.get(conn, principal.subject, endpoint, key)
    if not row:
        return None
    if row["request_hash"] != stable_hash(body):
        raise ApiError(ErrorCode.IDEMPOTENCY_MISMATCH)
    return row["status_code"], row["response"]


def run_idempotent(request: Request, conn, principal: Principal, endpoint: str, body: Any,
                   fn: Callable[[], tuple[int, dict]]) -> tuple[int, dict]:
    key = given_key(request)
    if not key:
        return fn()
    req_hash = stable_hash(body)
    # serialize concurrent requests with the same key: the second one waits for the first commit and then
    # sees its stored response instead of repeating the side effects (S3 multipart, run creation)
    idempotency.lock(conn, principal.subject, endpoint, key)
    row = idempotency.get(conn, principal.subject, endpoint, key)
    if row:
        if row["request_hash"] != req_hash:
            raise ApiError(ErrorCode.IDEMPOTENCY_MISMATCH)
        return row["status_code"], row["response"]
    status, resp = fn()
    idempotency.save(conn, principal.subject, endpoint, key, request_hash=req_hash, status_code=status, response=resp)
    return status, resp

"""Idempotency-Key: a repeated request returns the stored response."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import Request
from psycopg.types.json import Jsonb

from af_api.errors import ApiError
from af_api.security import Principal
from af_common.hashing import stable_hash
from af_contracts import ErrorCode


def run_idempotent(request: Request, conn, principal: Principal, endpoint: str, body: Any,
                   fn: Callable[[], tuple[int, dict]]) -> tuple[int, dict]:
    key = request.headers.get("idempotency-key")
    if not key:
        return fn()
    if len(key) > 200:
        raise ApiError(ErrorCode.VALIDATION, {"field": "Idempotency-Key"})
    req_hash = stable_hash(body)
    # serialize concurrent requests with the same key: the second one waits for the first commit and then
    # sees its stored response instead of repeating the side effects (S3 multipart, run creation)
    conn.execute("select pg_advisory_xact_lock(hashtextextended(%s, 0))",
                 [f"{principal.subject}|{endpoint}|{key}"])
    row = conn.execute(
        "select request_hash, status_code, response from core.idempotency_key"
        " where principal=%s and key=%s and endpoint=%s", [principal.subject, key, endpoint]).fetchone()
    if row:
        if row["request_hash"] != req_hash:
            raise ApiError(ErrorCode.IDEMPOTENCY_MISMATCH)
        return row["status_code"], row["response"]
    status, resp = fn()
    conn.execute(
        "insert into core.idempotency_key (principal, key, endpoint, request_hash, status_code, response)"
        " values (%s,%s,%s,%s,%s,%s)", [principal.subject, key, endpoint, req_hash, status, Jsonb(resp)])
    return status, resp

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from af_api import schemas
from af_api.errors import ApiError
from af_api.ratelimit import client_ip, limited
from af_api.security import Principal, create_session, current_principal, set_session_cookie
from af_common.tokens import hash_token, verify_token
from af_contracts import ErrorCode

router = APIRouter(prefix="/v1/auth", tags=["auth"])


class Login(BaseModel):
    token: str = Field(min_length=1, max_length=512)


@router.post("/login", response_model=schemas.LoginOut)
def login(body: Login, request: Request):
    s = request.app.state.settings
    limiter, key = request.app.state.limiter, f"login:{client_ip(request)}"
    if s.rate_limit_enabled:
        wait = limiter.peek(key, s.rate_limit_login_failures_per_10min, 600)
        if wait:
            raise limited(wait)
    if not verify_token(body.token, s.admin_token_hash):
        limiter.record(key, 600)  # only failures count, so a legitimate login is never throttled by its own hits
        raise ApiError(ErrorCode.UNAUTHENTICATED)
    with request.app.state.db.tx() as conn:
        sid, exp = create_session(conn, s, Principal("admin"))
        conn.execute("insert into core.audit_log (actor, action) values ('admin','auth.login')")
    resp = JSONResponse({"kind": "admin"})
    set_session_cookie(resp, s, sid, exp)
    return resp


@router.post("/logout", response_model=schemas.Ok)
def logout(request: Request):
    s = request.app.state.settings
    sid = request.cookies.get(s.cookie_name)
    if sid:
        with request.app.state.db.tx() as conn:
            conn.execute("delete from core.session where id_hash=%s", [hash_token(sid)])
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(s.cookie_name, path="/")
    return resp


@router.get("/me", response_model=schemas.Me)
def me(p: Principal = Depends(current_principal)):
    return {"kind": p.kind, "match_id": str(p.match_id) if p.match_id else None}

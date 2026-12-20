from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from af_common.tokens import hash_token, verify_token
from af_contracts import ErrorCode
from af_api.errors import ApiError
from af_api.security import Principal, create_session, current_principal, set_session_cookie

router = APIRouter(prefix="/v1/auth", tags=["auth"])


class Login(BaseModel):
    token: str = Field(min_length=1, max_length=512)


@router.post("/login")
def login(body: Login, request: Request):
    s = request.app.state.settings
    if not verify_token(body.token, s.admin_token_hash):
        raise ApiError(ErrorCode.UNAUTHENTICATED)
    with request.app.state.db.tx() as conn:
        sid, exp = create_session(conn, s, Principal("admin"))
        conn.execute("insert into core.audit_log (actor, action) values ('admin','auth.login')")
    resp = JSONResponse({"kind": "admin"})
    set_session_cookie(resp, s, sid, exp)
    return resp


@router.post("/logout")
def logout(request: Request):
    s = request.app.state.settings
    sid = request.cookies.get(s.cookie_name)
    if sid:
        with request.app.state.db.tx() as conn:
            conn.execute("delete from core.session where id_hash=%s", [hash_token(sid)])
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(s.cookie_name, path="/")
    return resp


@router.get("/me")
def me(p: Principal = Depends(current_principal)):
    return {"kind": p.kind, "match_id": str(p.match_id) if p.match_id else None}

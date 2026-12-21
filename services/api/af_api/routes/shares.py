from __future__ import annotations

import re
import uuid
from datetime import timedelta
from urllib.parse import unquote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response
from pydantic import BaseModel, Field

from af_api.errors import ApiError
from af_api.routes.matches import get_match_or_404
from af_api.security import Principal, admin_only, create_session, now, resolve_principal, set_session_cookie
from af_common.ids import new_id
from af_common.tokens import generate_token, hash_token
from af_contracts import ErrorCode

router = APIRouter(tags=["share"])


class ShareIn(BaseModel):
    days: int | None = Field(default=None, ge=1, le=365)


@router.post("/v1/matches/{match_id}/share-links", status_code=201)
def create_share(match_id: uuid.UUID, body: ShareIn, request: Request, p: Principal = Depends(admin_only)):
    s = request.app.state.settings
    token = generate_token()
    lid = new_id()
    exp = now() + timedelta(days=body.days or s.share_link_default_days)
    with request.app.state.db.tx() as conn:
        get_match_or_404(conn, p, match_id)
        conn.execute("insert into core.share_link (id, match_id, token_hash, created_by, expires_at)"
                     " values (%s,%s,%s,%s,%s)", [lid, match_id, hash_token(token), p.subject, exp])
        conn.execute("insert into core.audit_log (actor, action, match_id, details)"
                     " values (%s,'share.create',%s,jsonb_build_object('link_id',%s::text))", [p.subject, match_id, str(lid)])
    # the token is shown once: the DB keeps only its hash
    return {"id": str(lid), "token": token, "expires_at": exp,
            "path": f"/v1/shared/{token}"}


@router.get("/v1/matches/{match_id}/share-links")
def list_shares(match_id: uuid.UUID, request: Request, p: Principal = Depends(admin_only)):
    with request.app.state.db.tx() as conn:
        get_match_or_404(conn, p, match_id)
        rows = conn.execute("select id, created_at, expires_at, revoked_at from core.share_link"
                            " where match_id=%s order by created_at desc", [match_id]).fetchall()
    return {"items": [{**r, "id": str(r["id"])} for r in rows]}


@router.delete("/v1/share-links/{link_id}")
def revoke_share(link_id: uuid.UUID, request: Request, p: Principal = Depends(admin_only)):
    with request.app.state.db.tx() as conn:
        row = conn.execute("update core.share_link set revoked_at=now() where id=%s and revoked_at is null"
                           " returning match_id", [link_id]).fetchone()
        if not row:
            raise ApiError(ErrorCode.NOT_FOUND)
        conn.execute("delete from core.session where share_link_id=%s", [link_id])
        conn.execute("insert into core.audit_log (actor, action, match_id) values (%s,'share.revoke',%s)",
                     [p.subject, row["match_id"]])
    return {"revoked": str(link_id)}


@router.get("/v1/shared/{token}")
def exchange(token: str, request: Request):
    """Exchange the share link token for an HttpOnly cookie and redirect to a clean URL (the token leaves the URL)."""
    s = request.app.state.settings
    with request.app.state.db.tx() as conn:
        link = conn.execute("select id, match_id from core.share_link where token_hash=%s and revoked_at is null"
                            " and expires_at > now()", [hash_token(token)]).fetchone()
        if not link:
            raise ApiError(ErrorCode.LINK_INVALID)
        sid, exp = create_session(conn, s, Principal("share", link["match_id"], link["id"]))
    resp = RedirectResponse(f"{s.frontend_url}/matches/{link['match_id']}", status_code=303)
    set_session_cookie(resp, s, sid, exp)
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


_MEDIA = re.compile(r"^/media/(runs|matches)/([0-9a-f-]{36})/")


@router.get("/internal/media-auth")
def media_auth(request: Request):
    """For Caddy forward_auth: 200 if the cookie grants access to the match that owns the file."""
    p = resolve_principal(request)
    if p is None:
        return Response(status_code=401)
    uri = request.headers.get("x-forwarded-uri", "")
    m = _MEDIA.match(uri.split("?")[0])
    if not m or ".." in uri:
        return Response(status_code=403)
    kind, ident = m.groups()
    if kind == "matches":
        match_id = ident
    else:
        with request.app.state.db.tx() as conn:
            row = conn.execute("select match_id from perception.run where id=%s", [ident]).fetchone()
        if not row:
            return Response(status_code=403)
        match_id = str(row["match_id"])
    if not p.can_access(match_id):
        return Response(status_code=403)
    # the bucket is private: the proxy forwards the file request with this short-lived signature
    key = unquote(uri.split("?")[0])[len("/media/"):]
    if ".." in key.split("/") or not key.startswith(f"{kind}/{ident}/"):  # encoded traversal
        return Response(status_code=403)
    query = request.app.state.s3.presign_get_query(key, ttl=60)
    return Response(status_code=200, headers={"X-Af-Signed-Query": query})

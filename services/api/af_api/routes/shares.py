from __future__ import annotations

import re
import uuid
from datetime import timedelta
from urllib.parse import unquote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response
from pydantic import BaseModel, Field

from af_api import schemas
from af_api.errors import ApiError
from af_api.idempotency import run_idempotent
from af_api.observe import note
from af_api.repo import audit, consent, matches, runs, sessions, shares
from af_api.routes.matches import get_match_or_404
from af_api.routing import RepeatingRoute
from af_api.security import (
    Principal,
    admin_only,
    create_session,
    now,
    resolve_principal,
    resolve_principals,
    set_session_cookie,
)
from af_common.ids import new_id
from af_common.tokens import derived_token, generate_token, hash_token
from af_contracts import ErrorCode

router = APIRouter(tags=["share"], route_class=RepeatingRoute)


class ShareIn(BaseModel):
    days: int | None = Field(default=None, ge=1, le=365)


@router.post("/v1/matches/{match_id}/share-links", status_code=201, response_model=schemas.ShareCreated)
def create_share(match_id: uuid.UUID, body: ShareIn, request: Request, p: Principal = Depends(admin_only)):
    """The answer is stored for the Idempotency-Key without the token, which is never written anywhere: a repeated request
    gets it computed again."""
    s = request.app.state.settings
    secret = s.share_link_secret.get_secret_value()
    token = None

    def do():
        nonlocal token
        lid = new_id()
        token = derived_token(secret, lid.bytes) if secret else generate_token()
        exp = now() + timedelta(days=body.days or s.share_link_default_days)
        # the same lock as in core.withdraw_consent: a link is either closed by it or refused after it
        matches.lock_shared(conn, match_id)
        if "processing" not in consent.valid_scope(conn, match_id):  # a link shows the video to other people
            raise ApiError(ErrorCode.CONSENT_REQUIRED, {"scope": "processing"})
        shares.add(conn, lid, match_id, token_hash=hash_token(token), created_by=p.subject, expires_at=exp)
        audit.record(conn, p.subject, "share.create", match_id, link_id=lid)
        return 201, {"id": str(lid), "expires_at": exp.isoformat()}

    with request.app.state.db.tx() as conn:
        get_match_or_404(conn, p, match_id)
        _, link = run_idempotent(request, conn, p, f"POST /matches/{match_id}/share-links", body.model_dump(), do)
        if token is None:  # a repeated request
            token = derived_token(secret, uuid.UUID(link["id"]).bytes)
            if not shares.has_token(conn, link["id"], hash_token(token)):  # AF_SHARE_LINK_SECRET is empty or was changed
                raise ApiError(ErrorCode.CONFLICT, {"reason": "token_cannot_be_shown_again", "link_id": link["id"]})
    return {**link, "token": token, "path": f"/v1/shared/{token}"}


@router.get("/v1/matches/{match_id}/share-links", response_model=schemas.ShareList)
def list_shares(match_id: uuid.UUID, request: Request, p: Principal = Depends(admin_only)):
    with request.app.state.db.tx() as conn:
        get_match_or_404(conn, p, match_id)
        rows = shares.of_match(conn, match_id)
    return {"items": [{**r, "id": str(r["id"])} for r in rows]}


@router.delete("/v1/share-links/{link_id}", response_model=schemas.ShareRevoked)
def revoke_share(link_id: uuid.UUID, request: Request, p: Principal = Depends(admin_only)):
    with request.app.state.db.tx() as conn:
        match_id = shares.revoke(conn, link_id)
        if not match_id:
            raise ApiError(ErrorCode.NOT_FOUND)
        sessions.delete_of_link(conn, link_id)
        audit.record(conn, p.subject, "share.revoke", match_id, link_id=link_id)
    return {"revoked": str(link_id)}


@router.get("/v1/shared/{token}", status_code=303, response_class=RedirectResponse)
def exchange(token: str, request: Request):
    """Exchange the share link token for an HttpOnly cookie and redirect to a clean URL (the token leaves the URL)."""
    s = request.app.state.settings
    known = {q.share_link_id for q in resolve_principals(request)}
    session = None
    with request.app.state.db.tx() as conn:
        link = shares.by_token(conn, hash_token(token))
        if not link:
            raise ApiError(ErrorCode.LINK_INVALID)
        guest = Principal("share", link["match_id"], link["id"])
        if link["id"] not in known:  # the same link opened again keeps its session
            session = create_session(conn, s, guest)
    resp = RedirectResponse(f"{s.frontend_url}/matches/{link['match_id']}", status_code=303)
    if session:
        set_session_cookie(resp, s, guest, *session)
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


_MEDIA = re.compile(r"^/media/(runs|matches)/([0-9a-f-]{36})/")
# What the report shows (see /media): the video and the 2D viewer. Everything else under runs/ is internal data of the
# stages, and matches/ holds the original upload. The run may be an older one: a stage from the cache keeps its files there.
_FOR_GUESTS = re.compile(r"runs/[0-9a-f-]{36}/(proxy/a\d+/proxy\.mp4|viewer_chunks/a\d+/viewer/\w+\.json)", re.ASCII)


def _refused(request: Request, status: int, reason: str) -> Response:
    note(request, reason=reason, uri=request.headers.get("x-forwarded-uri", "").split("?")[0])
    return Response(status_code=status)


@router.get("/internal/media-auth", include_in_schema=False)
def media_auth(request: Request):
    """For Caddy forward_auth: 200 if the cookie grants access to the match that owns the file.

    The bucket is private. The answer carries signed headers for exactly this object and method; the proxy adds them
    to its own request to the storage. The browser never sees them."""
    method = request.headers.get("x-forwarded-method", "GET")
    if method not in ("GET", "HEAD"):
        return _refused(request, 403, "files are read only")
    p = resolve_principal(request)
    if p is None:
        return _refused(request, 401, "no valid session")
    uri = request.headers.get("x-forwarded-uri", "")
    m = _MEDIA.match(uri.split("?")[0])
    if not m or ".." in uri:
        return _refused(request, 403, "not a path of a media file")
    kind, ident = m.groups()
    if kind == "matches":
        match_id = ident
    else:
        with request.app.state.db.tx() as conn:
            run = runs.get(conn, ident)
        if not run:
            return _refused(request, 403, "unknown run")
        match_id = str(run["match_id"])
    if not p.can_access(match_id):
        return _refused(request, 403, "another match")
    key = unquote(uri.split("?")[0])[len("/media/"):]
    if ".." in key.split("/") or not key.startswith(f"{kind}/{ident}/"):  # encoded traversal
        return _refused(request, 403, "not a path of a media file")
    if not p.is_admin and not _FOR_GUESTS.fullmatch(key):
        return _refused(request, 403, "not a part of the report")
    signed = request.app.state.s3.sign_media_headers(key, method)
    return Response(status_code=200, headers={
        "X-Af-Authorization": signed["Authorization"], "X-Af-Date": signed["X-Amz-Date"],
        "X-Af-Content-Sha256": signed["X-Amz-Content-SHA256"]})

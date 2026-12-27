"""Principal (who makes the request), server-side sessions, CSRF."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from fastapi import Request
from fastapi.responses import Response

from af_api.errors import ApiError
from af_api.repo import sessions
from af_common.settings import Settings
from af_common.tokens import generate_token, hash_token, verify_token
from af_contracts import ErrorCode

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
CSRF_HEADER = "x-af-csrf"


@dataclass(frozen=True)
class Principal:
    kind: str  # admin | share
    match_id: uuid.UUID | None = None
    share_link_id: uuid.UUID | None = None

    @property
    def is_admin(self) -> bool:
        return self.kind == "admin"

    @property
    def subject(self) -> str:
        return "admin" if self.is_admin else f"share:{self.share_link_id}"

    def can_access(self, match_id: uuid.UUID | str) -> bool:
        return self.is_admin or str(self.match_id) == str(match_id)

    @property
    def scope(self) -> str:
        """Value of app.match_ids for read.*: '*' only for the admin."""
        return "*" if self.is_admin else str(self.match_id)

    def scope_for(self, match_id: uuid.UUID | str) -> str:
        """Value of app.match_ids for the read.* views of one match. The admin gets that match only, so a request does not
        join all matches (177 ms instead of 9 ms with 600 matches). A guest always keeps the match of the link: the id in
        the path is never the scope."""
        return str(match_id) if self.is_admin else str(self.match_id)


def now() -> datetime:
    return datetime.now(UTC)


def create_session(conn, settings: Settings, principal: Principal) -> tuple[str, datetime]:
    sid = generate_token()
    ttl = settings.session_ttl_seconds if principal.is_admin else settings.share_session_ttl_seconds
    expires = now() + timedelta(seconds=ttl)
    sessions.add(conn, hash_token(sid), kind=principal.kind, match_id=principal.match_id,
                 share_link_id=principal.share_link_id, expires_at=expires)
    return sid, expires


def set_session_cookie(resp: Response, settings: Settings, principal: Principal, sid: str, expires: datetime) -> None:
    name = settings.cookie_name if principal.is_admin else settings.share_cookie_name
    resp.set_cookie(name, sid, httponly=True, secure=settings.cookie_secure, samesite=settings.cookie_samesite, path="/",
                    max_age=int((expires - now()).total_seconds()))


def session_ids(request: Request) -> list[str]:
    s: Settings = request.app.state.settings
    return [sid for name in (s.cookie_name, s.share_cookie_name) if (sid := request.cookies.get(name))]


def resolve_principals(request: Request) -> list[Principal]:
    """Everybody this browser is known as, the strongest first. The admin who opened a share link has two sessions;
    what a session allows is written in the database, the name of the cookie means nothing."""
    settings: Settings = request.app.state.settings
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return [Principal("admin")] if verify_token(auth[7:].strip(), settings.admin_token_hash) else []
    sids = session_ids(request)
    if not sids:
        return []
    with request.app.state.db.tx() as conn:
        rows = sessions.valid(conn, [hash_token(sid) for sid in sids])
    return [Principal(r["kind"], r["match_id"], r["share_link_id"]) for r in rows]


def resolve_principal(request: Request) -> Principal | None:
    return next(iter(resolve_principals(request)), None)


def current_principal(request: Request) -> Principal:
    p = resolve_principal(request)
    if p is None:
        raise ApiError(ErrorCode.UNAUTHENTICATED)
    return p


def admin_only(request: Request) -> Principal:
    p = current_principal(request)
    if not p.is_admin:
        raise ApiError(ErrorCode.FORBIDDEN)
    return p


def csrf_ok(request: Request) -> bool:
    """Unsafe methods without a Bearer token must send their own header (together with SameSite=Strict and JSON)."""
    if request.method in SAFE_METHODS:
        return True
    if request.headers.get("authorization", "").lower().startswith("bearer "):
        return True
    return request.headers.get(CSRF_HEADER) == "1"

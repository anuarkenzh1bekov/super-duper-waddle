"""Principal (who makes the request), server-side sessions, CSRF."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from fastapi import Request
from fastapi.responses import Response

from af_api.errors import ApiError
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


def now() -> datetime:
    return datetime.now(UTC)


def create_session(conn, settings: Settings, principal: Principal) -> tuple[str, datetime]:
    sid = generate_token()
    ttl = settings.session_ttl_seconds if principal.is_admin else settings.share_session_ttl_seconds
    expires = now() + timedelta(seconds=ttl)
    conn.execute(
        "insert into core.session (id_hash, kind, match_id, share_link_id, expires_at)"
        " values (%s,%s,%s,%s,%s)",
        [hash_token(sid), principal.kind, principal.match_id, principal.share_link_id, expires])
    return sid, expires


def set_session_cookie(resp: Response, settings: Settings, sid: str, expires: datetime) -> None:
    resp.set_cookie(settings.cookie_name, sid, httponly=True, secure=settings.cookie_secure,
                    samesite=settings.cookie_samesite, path="/",
                    max_age=int((expires - now()).total_seconds()))


def resolve_principal(request: Request) -> Principal | None:
    settings: Settings = request.app.state.settings
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        if verify_token(auth[7:].strip(), settings.admin_token_hash):
            return Principal("admin")
        return None
    sid = request.cookies.get(settings.cookie_name)
    if not sid:
        return None
    with request.app.state.db.tx() as conn:
        row = conn.execute(
            "select s.kind, s.match_id, s.share_link_id from core.session s"
            " left join core.share_link l on l.id = s.share_link_id"
            " where s.id_hash=%s and s.expires_at > now()"
            "   and (s.kind='admin' or (l.revoked_at is null and l.expires_at > now()))",
            [hash_token(sid)]).fetchone()
    if not row:
        return None
    return Principal(row["kind"], row["match_id"], row["share_link_id"])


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

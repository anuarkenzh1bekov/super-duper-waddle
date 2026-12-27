"""Share links. The database keeps only a hash of the token."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from af_common.db import Conn, Row


def add(conn: Conn, link_id: UUID, match_id: UUID, *, token_hash: str, created_by: str, expires_at: datetime) -> None:
    conn.execute("insert into core.share_link (id, match_id, token_hash, created_by, expires_at)"
                 " values (%s,%s,%s,%s,%s)", [link_id, match_id, token_hash, created_by, expires_at])


def has_token(conn: Conn, link_id: UUID | str, token_hash: str) -> bool:
    return conn.execute("select 1 from core.share_link where id=%s and token_hash=%s",
                        [link_id, token_hash]).fetchone() is not None


def of_match(conn: Conn, match_id: UUID) -> list[Row]:
    return conn.execute("select id, created_at, expires_at, revoked_at from core.share_link"
                        " where match_id=%s order by created_at desc", [match_id]).fetchall()


def revoke(conn: Conn, link_id: UUID) -> UUID | None:
    """The match of the link, or None if there is no such link or it is revoked already."""
    row = conn.execute("update core.share_link set revoked_at=now() where id=%s and revoked_at is null"
                       " returning match_id", [link_id]).fetchone()
    return row["match_id"] if row else None


def by_token(conn: Conn, token_hash: str) -> Row | None:
    """Only a link that still works."""
    return conn.execute("select id, match_id from core.share_link where token_hash=%s and revoked_at is null"
                        " and expires_at > now()", [token_hash]).fetchone()

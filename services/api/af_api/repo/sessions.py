"""Sessions of the admin and of the guests of share links. Only hashes of the ids are stored."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from af_common.db import Conn, Row


def add(conn: Conn, id_hash: str, *, kind: str, match_id: UUID | None, share_link_id: UUID | None,
        expires_at: datetime) -> None:
    conn.execute("insert into core.session (id_hash, kind, match_id, share_link_id, expires_at)"
                 " values (%s,%s,%s,%s,%s)", [id_hash, kind, match_id, share_link_id, expires_at])


def valid(conn: Conn, id_hashes: list[str]) -> list[Row]:
    """The admin first. A guest session is valid only as long as its link is."""
    return conn.execute(
        "select s.kind, s.match_id, s.share_link_id from core.session s"
        " left join core.share_link l on l.id = s.share_link_id"
        " where s.id_hash = any(%s) and s.expires_at > now()"
        "   and (s.kind='admin' or (l.revoked_at is null and l.expires_at > now()))"
        " order by s.kind='admin' desc, s.created_at desc", [id_hashes]).fetchall()


def delete(conn: Conn, id_hashes: list[str]) -> None:
    conn.execute("delete from core.session where id_hash = any(%s)", [id_hashes])


def delete_of_link(conn: Conn, link_id: UUID) -> None:
    conn.execute("delete from core.session where share_link_id=%s", [link_id])

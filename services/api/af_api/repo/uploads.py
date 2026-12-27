from __future__ import annotations

from datetime import datetime
from uuid import UUID

from af_common.db import Conn, Row, one


def get(conn: Conn, upload_id: UUID, *, lock: bool = False) -> Row | None:
    return conn.execute("select * from core.upload_session where id=%s" + (" for update" if lock else ""),
                        [upload_id]).fetchone()


def match_has_video(conn: Conn, match_id: UUID) -> bool:
    """A video that was not rejected, or an upload that is still open."""
    return conn.execute(
        "select 1 from core.video_asset where match_id=%s and status <> 'rejected'"
        " union all select 1 from core.upload_session where match_id=%s and status='open'"
        " and expires_at > now() limit 1", [match_id, match_id]).fetchone() is not None


def video_status(conn: Conn, asset_id: UUID) -> str:
    return one(conn.execute("select status from core.video_asset where id=%s", [asset_id]))["status"]


def add(conn: Conn, upload_id: UUID, match_id: UUID, *, s3_key: str, s3_upload_id: str, filename: str,
        content_type: str, size_bytes: int, part_size_bytes: int, expires_at: datetime) -> None:
    conn.execute(
        "insert into core.upload_session (id, match_id, s3_key, s3_upload_id, filename, content_type,"
        " size_bytes, part_size_bytes, expires_at) values (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        [upload_id, match_id, s3_key, s3_upload_id, filename, content_type, size_bytes, part_size_bytes, expires_at])


def claim(conn: Conn, upload_id: UUID) -> None:
    """This request joins the parts now; another one has to wait."""
    conn.execute("update core.upload_session set completing_at=now() where id=%s", [upload_id])


def release(conn: Conn, upload_id: UUID) -> None:
    conn.execute("update core.upload_session set completing_at=null where id=%s", [upload_id])


def abort(conn: Conn, upload_id: UUID) -> None:
    conn.execute("update core.upload_session set status='aborted' where id=%s", [upload_id])


def register_video(conn: Conn, upload: Row, asset_id: UUID, etag: str) -> None:
    """The next video of the match, waiting for validation; the upload is over. The caller holds the lock of the upload."""
    seq = one(conn.execute("select coalesce(max(seq_no),0)+1 as n from core.video_asset where match_id=%s",
                           [upload["match_id"]]))["n"]
    conn.execute(
        "insert into core.video_asset (id, match_id, seq_no, s3_key, size_bytes, etag, status)"
        " values (%s,%s,%s,%s,%s,%s,'validating')",
        [asset_id, upload["match_id"], seq, upload["s3_key"], upload["size_bytes"], etag])
    conn.execute("update core.upload_session set status='completed', asset_id=%s where id=%s", [asset_id, upload["id"]])

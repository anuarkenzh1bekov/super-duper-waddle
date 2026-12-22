from __future__ import annotations

import logging
import math
import uuid
from datetime import UTC, datetime, timedelta

from botocore.exceptions import ClientError
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from af_api.errors import ApiError
from af_api.idempotency import run_idempotent
from af_api.ratelimit import upload_limit
from af_api.routes.matches import get_match_or_404
from af_api.security import Principal, admin_only
from af_common.ids import new_id
from af_contracts import ErrorCode

router = APIRouter(prefix="/v1", tags=["uploads"])
MAX_PARTS = 10_000


class UploadIn(BaseModel):
    filename: str = Field(min_length=1, max_length=255)
    size_bytes: int = Field(gt=0)
    content_type: str = Field(default="video/mp4", max_length=100)


class PartsIn(BaseModel):
    part_numbers: list[int] = Field(min_length=1, max_length=100)


class PartDone(BaseModel):
    part_number: int = Field(ge=1, le=MAX_PARTS)
    etag: str = Field(min_length=1, max_length=200)


class CompleteIn(BaseModel):
    parts: list[PartDone] = Field(min_length=1, max_length=MAX_PARTS)


def _session(conn, upload_id: uuid.UUID, lock: bool = False):
    row = conn.execute("select * from core.upload_session where id=%s" + (" for update" if lock else ""),
                       [upload_id]).fetchone()
    if not row:
        raise ApiError(ErrorCode.NOT_FOUND)
    return row


@router.post("/matches/{match_id}/uploads", status_code=201)
def create_upload(match_id: uuid.UUID, body: UploadIn, request: Request, p: Principal = Depends(admin_only),
                  _limit: None = Depends(upload_limit)):
    s = request.app.state.settings
    if body.size_bytes > s.max_upload_bytes:
        raise ApiError(ErrorCode.UPLOAD_TOO_LARGE, {"max_bytes": s.max_upload_bytes})
    db, s3 = request.app.state.db, request.app.state.s3

    created: list[tuple[str, str]] = []  # (key, upload id) of multiparts opened by this request

    try:
        status, resp = _create_upload(request, body, match_id, p, db, s3, s, created)
    except BaseException:
        # the DB transaction rolled back, so nothing refers to the S3 multipart: abort it instead of leaking it
        for key, uid in created:
            try:
                s3.abort_multipart(key, uid)
            except Exception:  # noqa: BLE001 - best effort; the bucket lifecycle rule is the safety net
                logging.getLogger("af.api").warning("could not abort orphan multipart", exc_info=True)
        raise
    return JSONResponse(resp, status_code=status)


def _create_upload(request, body, match_id, p, db, s3, s, created):
    with db.tx() as conn:
        get_match_or_404(conn, p, match_id)

        def do():
            # MVP allows one video per match: a new upload is impossible once a file is accepted or a session is open
            busy = conn.execute(
                "select 1 from core.video_asset where match_id=%s and status <> 'rejected'"
                " union all select 1 from core.upload_session where match_id=%s and status='open'"
                " and expires_at > now() limit 1", [match_id, match_id]).fetchone()
            if busy:
                raise ApiError(ErrorCode.CONFLICT, {"reason": "video_already_present"})
            uid = new_id()
            part = max(s.upload_part_bytes, math.ceil(body.size_bytes / MAX_PARTS))
            key = f"matches/{match_id}/video/{uid}.bin"
            upload_id = s3.create_multipart(key, body.content_type)
            created.append((key, upload_id))
            conn.execute(
                "insert into core.upload_session (id, match_id, s3_key, s3_upload_id, filename, content_type,"
                " size_bytes, part_size_bytes, expires_at) values (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                [uid, match_id, key, upload_id, body.filename, body.content_type, body.size_bytes, part,
                 datetime.now(UTC) + timedelta(hours=s.upload_session_ttl_hours)])
            return 201, {"upload_id": str(uid), "part_size_bytes": part,
                         "n_parts": math.ceil(body.size_bytes / part)}

        return run_idempotent(request, conn, p, f"POST /matches/{match_id}/uploads", body.model_dump(), do)


@router.post("/uploads/{upload_id}/parts")
def presign_parts(upload_id: uuid.UUID, body: PartsIn, request: Request, p: Principal = Depends(admin_only)):
    with request.app.state.db.tx() as conn:
        u = _session(conn, upload_id)
    n_parts = math.ceil(u["size_bytes"] / u["part_size_bytes"])
    if u["status"] != "open" or u["expires_at"] < datetime.now(UTC):
        raise ApiError(ErrorCode.UPLOAD_STATE, {"status": u["status"]})
    if any(n < 1 or n > n_parts for n in body.part_numbers):
        raise ApiError(ErrorCode.VALIDATION, {"field": "part_numbers", "max": n_parts})
    s3 = request.app.state.s3
    return {"urls": {str(n): s3.presign_part(u["s3_key"], u["s3_upload_id"], n) for n in body.part_numbers}}


@router.get("/uploads/{upload_id}")
def upload_status(upload_id: uuid.UUID, request: Request, p: Principal = Depends(admin_only)):
    with request.app.state.db.tx() as conn:
        u = _session(conn, upload_id)
    parts = []
    if u["status"] == "open":
        parts = [{"part_number": x["PartNumber"], "etag": x["ETag"], "size": x["Size"]}
                 for x in request.app.state.s3.list_parts(u["s3_key"], u["s3_upload_id"])]
    return {"status": u["status"], "size_bytes": u["size_bytes"], "part_size_bytes": u["part_size_bytes"],
            "parts": parts, "asset_id": str(u["asset_id"]) if u["asset_id"] else None}


@router.post("/uploads/{upload_id}/complete")
def complete_upload(upload_id: uuid.UUID, body: CompleteIn, request: Request, p: Principal = Depends(admin_only)):
    db, s3 = request.app.state.db, request.app.state.s3
    with db.tx() as conn:
        u = _session(conn, upload_id, lock=True)
        if u["status"] == "completed":  # repeated request
            return {"asset_id": str(u["asset_id"]), "status": "validating"}
        if u["status"] != "open":
            raise ApiError(ErrorCode.UPLOAD_STATE, {"status": u["status"]})
        parts = sorted(({"part_number": x.part_number, "etag": x.etag} for x in body.parts),
                       key=lambda x: x["part_number"])
        try:
            s3.complete_multipart(u["s3_key"], u["s3_upload_id"], parts)
        except ClientError as e:
            if s3.head(u["s3_key"]) is None:  # parts did not match and the object is missing
                raise ApiError(ErrorCode.UPLOAD_STATE, {"reason": "complete_failed"}) from e
        head = s3.head(u["s3_key"])
        if head is None or head["size"] != u["size_bytes"]:
            raise ApiError(ErrorCode.UPLOAD_STATE, {"reason": "size_mismatch"})
        seq = conn.execute("select coalesce(max(seq_no),0)+1 as n from core.video_asset where match_id=%s",
                           [u["match_id"]]).fetchone()["n"]
        aid = new_id()
        conn.execute(
            "insert into core.video_asset (id, match_id, seq_no, s3_key, size_bytes, etag, status)"
            " values (%s,%s,%s,%s,%s,%s,'validating')",
            [aid, u["match_id"], seq, u["s3_key"], u["size_bytes"], head["etag"]])
        conn.execute("update core.upload_session set status='completed', asset_id=%s where id=%s", [aid, upload_id])
    try:  # after commit; on failure the file stays in validating, the scheduler picks it up
        request.app.state.tasks.validate_video(str(aid))
    except Exception:  # noqa: BLE001
        logging.getLogger("af.api").exception("could not enqueue validation")
    return {"asset_id": str(aid), "status": "validating"}


@router.post("/uploads/{upload_id}/abort")
def abort_upload(upload_id: uuid.UUID, request: Request, p: Principal = Depends(admin_only)):
    with request.app.state.db.tx() as conn:
        u = _session(conn, upload_id, lock=True)
        if u["status"] != "open":
            raise ApiError(ErrorCode.UPLOAD_STATE, {"status": u["status"]})
        request.app.state.s3.abort_multipart(u["s3_key"], u["s3_upload_id"])
        conn.execute("update core.upload_session set status='aborted' where id=%s", [upload_id])
    return {"status": "aborted"}

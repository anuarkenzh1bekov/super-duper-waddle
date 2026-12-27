from __future__ import annotations

import logging
import math
import uuid
from datetime import UTC, datetime, timedelta

import psycopg
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from af_api import schemas
from af_api.errors import ApiError
from af_api.idempotency import run_idempotent, stored_answer
from af_api.ratelimit import upload_limit
from af_api.repo import audit, consent, matches, uploads
from af_api.routes.matches import get_match_or_404
from af_api.routing import RepeatingRoute
from af_api.security import Principal, admin_only
from af_common.ids import new_id
from af_common.s3 import JOIN_SECONDS
from af_contracts import ErrorCode

router = APIRouter(prefix="/v1", tags=["uploads"], route_class=RepeatingRoute)
MAX_PARTS = 10_000
# The store repeats the type to everybody who reads the object, so a client cannot choose any: a file that claims to be a
# playlist or a page would be treated as one.
VIDEO_TYPES = frozenset({"video/mp4", "video/quicktime", "video/webm", "video/x-matroska", "video/mp2t", "video/x-msvideo"})
# A claim older than this belongs to a request that died. It must outlast the slowest join of the storage, and it is the
# same 15 minutes that core.cleanup_expired waits before it releases a claim.
COMPLETING = timedelta(seconds=JOIN_SECONDS + 300)

log = logging.getLogger("af.api")


class UploadIn(BaseModel):
    filename: str = Field(min_length=1, max_length=255)
    size_bytes: int = Field(gt=0)
    content_type: str = Field(default="video/mp4", max_length=100)  # a hint; what the file is, is checked later


class PartsIn(BaseModel):
    part_numbers: list[int] = Field(min_length=1, max_length=100)


class PartDone(BaseModel):
    part_number: int = Field(ge=1, le=MAX_PARTS)
    etag: str = Field(min_length=1, max_length=200)


class CompleteIn(BaseModel):
    parts: list[PartDone] = Field(min_length=1, max_length=MAX_PARTS)


def _session(conn, upload_id: uuid.UUID, lock: bool = False):
    row = uploads.get(conn, upload_id, lock=lock)
    if not row:
        raise ApiError(ErrorCode.NOT_FOUND)
    return row


def _missing_scope(conn, match_id: uuid.UUID) -> str | None:
    """Starting and completing an upload need the consent for filming, and a video may be added only once."""
    return None if "filming" in consent.valid_scope(conn, match_id) else "filming"


def _abort_multipart(s3, key: str, upload_id: str) -> None:
    try:
        s3.abort_multipart(key, upload_id)
    except Exception:  # best effort; MinIO removes old parts itself (MINIO_API_STALE_UPLOADS_EXPIRY)
        log.warning("parts of a failed upload were left; the storage removes them later", exc_info=True)


@router.post("/matches/{match_id}/uploads", status_code=201, response_model=schemas.UploadCreated)
def create_upload(match_id: uuid.UUID, body: UploadIn, request: Request, p: Principal = Depends(admin_only),
                  _limit: None = Depends(upload_limit)):
    """The storage call is made outside of any lock: it can take seconds, and the match lock and the idempotency lock
    must not wait for it. The checks are made again under the lock, so a loser aborts its own multipart."""
    s = request.app.state.settings
    if body.size_bytes > s.max_upload_bytes:
        raise ApiError(ErrorCode.UPLOAD_TOO_LARGE, {"max_bytes": s.max_upload_bytes})
    db, s3 = request.app.state.db, request.app.state.s3
    endpoint = f"POST /matches/{match_id}/uploads"

    with db.tx() as conn:
        get_match_or_404(conn, p, match_id)
        # The stored answer is read last: when the first request with this key commits between these statements, its video is
        # seen only together with its answer, and the repeated request gets that instead of "there is a video already".
        reason, has_video = _missing_scope(conn, match_id), uploads.match_has_video(conn, match_id)
        stored = stored_answer(request, conn, p, endpoint, body.model_dump())
        if stored is None and reason:
            raise ApiError(ErrorCode.CONSENT_REQUIRED, {"scope": reason})
        if stored is None and has_video:
            raise ApiError(ErrorCode.CONFLICT, {"reason": "video_already_present"})
    if stored is not None:
        return JSONResponse(stored[1], status_code=stored[0])

    uid = new_id()
    part = max(s.upload_part_bytes, math.ceil(body.size_bytes / MAX_PARTS))
    key = f"matches/{match_id}/video/{uid}.bin"
    content_type = body.content_type if body.content_type in VIDEO_TYPES else "application/octet-stream"
    upload_id = s3.create_multipart(key, content_type)
    made = False  # True once this request's own session is stored; otherwise the multipart is ours to abort

    def do():
        nonlocal made
        if reason := _missing_scope(conn, match_id):  # checked again: a withdrawal may have come in meanwhile
            raise ApiError(ErrorCode.CONSENT_REQUIRED, {"scope": reason})
        if uploads.match_has_video(conn, match_id):
            raise ApiError(ErrorCode.CONFLICT, {"reason": "video_already_present"})
        made = True
        uploads.add(conn, uid, match_id, s3_key=key, s3_upload_id=upload_id, filename=body.filename,
                    content_type=content_type, size_bytes=body.size_bytes, part_size_bytes=part,
                    expires_at=datetime.now(UTC) + timedelta(hours=s.upload_session_ttl_hours))
        audit.record(conn, p.subject, "upload.start", match_id, upload_id=uid, size_bytes=body.size_bytes)
        return 201, {"upload_id": str(uid), "part_size_bytes": part, "n_parts": math.ceil(body.size_bytes / part)}

    try:
        with db.tx() as conn:
            matches.lock_for_write(conn, match_id)  # uploads of one match one after another
            get_match_or_404(conn, p, match_id)
            status, resp = run_idempotent(request, conn, p, endpoint, body.model_dump(), do)
    except BaseException:
        _abort_multipart(s3, key, upload_id)
        raise
    if not made:  # a repeated key got the first answer, or the request was refused in the end
        _abort_multipart(s3, key, upload_id)
    return JSONResponse(resp, status_code=status)


@router.post("/uploads/{upload_id}/parts", response_model=schemas.PartUrls)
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


@router.get("/uploads/{upload_id}", response_model=schemas.UploadOut)
def upload_status(upload_id: uuid.UUID, request: Request, p: Principal = Depends(admin_only)):
    """What has arrived so far: the browser continues an interrupted upload from here."""
    with request.app.state.db.tx() as conn:
        u = _session(conn, upload_id)
    parts = request.app.state.s3.list_parts(u["s3_key"], u["s3_upload_id"]) if u["status"] == "open" else []
    return {"status": u["status"], "size_bytes": u["size_bytes"], "part_size_bytes": u["part_size_bytes"],
            "parts": parts, "asset_id": u["asset_id"]}


@router.post("/uploads/{upload_id}/complete", response_model=schemas.UploadCompleted)
def complete_upload(upload_id: uuid.UUID, body: CompleteIn, request: Request, p: Principal = Depends(admin_only)):
    """Join the parts and register the video. Joining may take minutes for a large file, so it is done between two
    short transactions: the first one claims the session, the second one records the result. Consent is checked before
    the join and again under the match lock before the video is registered: a withdrawal in between leaves no file."""
    db, s3 = request.app.state.db, request.app.state.s3
    with db.tx() as conn:
        u = _session(conn, upload_id, lock=True)
        if u["status"] == "completed":  # repeated request
            return {"asset_id": u["asset_id"], "status": uploads.video_status(conn, u["asset_id"])}
        _require_open(u)
        reason = _missing_scope(conn, u["match_id"])
        if reason:
            uploads.abort(conn, upload_id)  # committed below, before the error is raised
        else:
            uploads.claim(conn, upload_id)
    if reason:
        _abort_multipart(s3, u["s3_key"], u["s3_upload_id"])
        raise ApiError(ErrorCode.CONSENT_REQUIRED, {"scope": reason})

    keep_object = False
    try:
        _join_parts(s3, u, body)
        head = s3.head(u["s3_key"])
        if head is None or head["size"] != u["size_bytes"]:
            with db.tx() as conn:
                uploads.abort(conn, upload_id)
            raise ApiError(ErrorCode.UPLOAD_STATE, {"reason": "size_mismatch", "expected": u["size_bytes"],
                                                    "received": head["size"] if head else None})
        aid, reason = _register_video(db, u, head, p.subject)
        if reason:  # the joined file is removed in the finally block: it must not become a video
            raise ApiError(ErrorCode.CONSENT_REQUIRED, {"scope": reason})
        keep_object = True
    except _PartsRejected as e:  # nothing was joined: the client may send the right list
        keep_object = True
        _release(db, upload_id)
        raise ApiError(ErrorCode.UPLOAD_STATE, {"reason": "complete_failed"}) from e
    except (psycopg.OperationalError, BotoCoreError, ClientError):  # an outage: the client may try again
        keep_object = True
        _release(db, upload_id)
        raise
    finally:
        if not keep_object:
            _remove_object(s3, u["s3_key"])
    try:  # after commit; on failure the file stays in validating, the scheduler picks it up
        request.app.state.tasks.validate_video(str(aid))
    except Exception:
        log.warning("the validation task was not sent; the scheduler will send it in a few minutes", exc_info=True,
                    extra={"asset_id": str(aid)})
    return {"asset_id": aid, "status": "validating"}


class _PartsRejected(Exception):
    pass


def _require_open(u: dict) -> None:
    if u["status"] != "open":
        raise ApiError(ErrorCode.UPLOAD_STATE, {"status": u["status"]})
    if u["completing_at"] and datetime.now(UTC) - u["completing_at"] < COMPLETING:
        raise ApiError(ErrorCode.UPLOAD_STATE, {"reason": "completing"})
    if u["expires_at"] < datetime.now(UTC):
        raise ApiError(ErrorCode.UPLOAD_STATE, {"status": "expired"})


def _join_parts(s3, u: dict, body: CompleteIn) -> None:
    parts = [{"part_number": x.part_number, "etag": x.etag} for x in sorted(body.parts, key=lambda x: x.part_number)]
    try:
        s3.complete_multipart(u["s3_key"], u["s3_upload_id"], parts)
    except ClientError as e:
        if e.response["Error"]["Code"] not in ("InvalidPart", "InvalidPartOrder", "EntityTooSmall", "NoSuchUpload",
                                               "MalformedXML", "InvalidRequest"):
            raise
        if s3.head(u["s3_key"]) is None:  # otherwise an earlier request joined them and did not get to the database
            raise _PartsRejected(str(e)) from e


def _register_video(db, u: dict, head: dict, actor: str) -> tuple[uuid.UUID | None, str | None]:
    """(asset id, None) when the video was registered; (None, scope) when the consent was taken back meanwhile. In that
    case the session is aborted in a committed transaction, and the caller removes the file."""
    with db.tx() as conn:
        # the lock of the match first, the same one a withdrawal takes: either the withdrawal is seen here or it waits
        matches.lock_for_write(conn, u["match_id"])
        now_u = _session(conn, u["id"], lock=True)  # 404 if the match was deleted in the meantime
        if now_u["status"] == "completed":
            return now_u["asset_id"], None
        if now_u["status"] != "open":
            raise ApiError(ErrorCode.UPLOAD_STATE, {"status": now_u["status"]})
        if reason := _missing_scope(conn, u["match_id"]):
            uploads.abort(conn, u["id"])
            return None, reason
        aid = new_id()
        uploads.register_video(conn, u, aid, head["etag"])
        audit.record(conn, actor, "upload.complete", u["match_id"], upload_id=u["id"], asset_id=aid)
        return aid, None


def _release(db, upload_id: uuid.UUID) -> None:
    try:
        with db.tx() as conn:
            uploads.release(conn, upload_id)
    except Exception:  # the claim expires by itself
        log.warning("the upload stays blocked for %d min", COMPLETING.seconds // 60, exc_info=True)


def _remove_object(s3, key: str) -> None:
    try:
        s3.delete(key)
    except Exception:  # the prefix is removed together with the match
        log.warning("a useless uploaded file was left in the storage", exc_info=True, extra={"key": key})


@router.post("/uploads/{upload_id}/abort", response_model=schemas.Status)
def abort_upload(upload_id: uuid.UUID, request: Request, p: Principal = Depends(admin_only)):
    with request.app.state.db.tx() as conn:
        u = _session(conn, upload_id, lock=True)
        if u["status"] != "open" or (u["completing_at"] and datetime.now(UTC) - u["completing_at"] < COMPLETING):
            raise ApiError(ErrorCode.UPLOAD_STATE, {"status": u["status"]})
        uploads.abort(conn, upload_id)
        audit.record(conn, p.subject, "upload.abort", u["match_id"], upload_id=upload_id)
    try:
        request.app.state.s3.abort_multipart(u["s3_key"], u["s3_upload_id"])
    except (BotoCoreError, ClientError):
        log.warning("parts of a canceled upload were left; the storage removes them later", exc_info=True)
    return {"status": "aborted"}

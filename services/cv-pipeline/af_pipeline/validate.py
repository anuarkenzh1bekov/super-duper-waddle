"""Validates an uploaded video in the worker (status ``validating`` → ``ready`` / ``rejected``).

The uploaded file is untrusted: ffprobe runs without a shell, with an allowlist of protocols
(only https/http to a presigned URL), an allowlist of file formats and a timeout. After a successful check, a match with no runs
gets its first run created automatically.

Only the file itself can cause a rejection. When the storage or ffprobe is not available the file stays in
``validating`` and the scheduler sends the task again. A check that was stopped before its end (time limit, no memory) says
little about the file, so it is repeated, but only a few times.
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

import psycopg
from botocore.exceptions import BotoCoreError, ClientError
from psycopg.types.json import Jsonb

from af_common.db import Conn, Database, one
from af_common.jsonlog import log_context
from af_common.runs import create_run, gate_error_code
from af_common.s3 import S3Client
from af_common.settings import Settings
from af_contracts import RejectCode, WarningCode
from af_pipeline.process import ProcessFailed, run_child
from af_sports import plugin_version

log = logging.getLogger("af.validate")


MAX_STOPPED = 3
# Real containers only. Playlists (hls, dash, concat) are text files with addresses that ffmpeg opens by itself: with them
# an uploaded file could send requests to the internal network. Every other call of ffmpeg on an upload needs this too.
SAFE_INPUT = ("-protocol_whitelist", "https,http,tcp,tls,crypto",
              "-format_whitelist", "mov,matroska,mpegts,avi",
              # In microseconds. A storage that vanishes does not always close the connection, and ffmpeg would wait for its next
              # byte until the time limit of the stage. ffmpeg connects again after this pause, ffprobe reports the network.
              "-rw_timeout", "20000000")
_REFUSED = re.compile(r"HTTP error|Server returned", re.IGNORECASE)  # the storage answered, but not with the file
_NO_MEMORY = re.compile(r"Cannot allocate memory", re.IGNORECASE)

_TAG_TIME = re.compile(r"(\d+):(\d\d):(\d\d(?:\.\d+)?)")


class ProbeUnavailable(Exception):
    """The check could not be done (storage or ffprobe is not available); says nothing about the file."""


class ProbeStopped(Exception):
    """The check did not come to its end: time limit, or killed because the memory ran out. The file may be the reason or not."""


class Prober(Protocol):
    def probe(self, asset: dict[str, Any]) -> dict[str, Any]:
        """duration_ms, fps, width, height, codec, is_vfr, has_video; an exception means the file is unreadable."""


@dataclass
class MockProber:
    """Stub: returns the given characteristics (by default, a normal 1080p match)."""

    result: dict[str, Any] = field(default_factory=lambda: {
        "duration_ms": 600_000, "fps": 25.0, "width": 1920, "height": 1080,
        "codec": "h264", "is_vfr": False, "has_video": True})
    fail: bool = False

    def probe(self, asset: dict[str, Any]) -> dict[str, Any]:
        if self.fail:
            raise RuntimeError("mock: unreadable")
        return dict(self.result)


def video_length_ms(video: dict[str, Any], container: dict[str, Any]) -> int:
    """The length of the picture. The container is as long as its longest stream, and the sound may go on after the picture:
    then the timeline of the match would have a part without video. Matroska keeps the length of a stream in a tag."""
    if video.get("duration"):
        return int(float(video["duration"]) * 1000)
    if m := _TAG_TIME.fullmatch(str((video.get("tags") or {}).get("DURATION", ""))):
        return int((int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3])) * 1000)
    return int(float(container.get("duration", 0)) * 1000)


class FfprobeProber:
    def __init__(self, s3: S3Client, timeout: int = 60) -> None:
        self.s3, self.timeout = s3, timeout

    def probe(self, asset: dict[str, Any]) -> dict[str, Any]:
        try:
            if self.s3.head(asset["s3_key"]) is None:
                raise ValueError("the uploaded object is missing in the storage")
        except (BotoCoreError, ClientError) as e:
            raise ProbeUnavailable("the storage does not answer") from e
        url = self.s3.presign_get(asset["s3_key"], ttl=600)
        out: list[str] = []
        deadline = time.monotonic() + self.timeout

        def in_time() -> None:
            if time.monotonic() > deadline:
                raise ProbeStopped(f"ffprobe did not finish in {self.timeout} s")

        try:
            run_child(["ffprobe", "-v", "error", *SAFE_INPUT, "-print_format", "json", "-show_streams", "-show_format", url],
                      check=in_time, on_line=out.append)
        except OSError as e:
            raise ProbeUnavailable("ffprobe did not start; is ffmpeg installed in this image?") from e
        except ProcessFailed as e:
            if e.network or _REFUSED.search(str(e)):
                raise ProbeUnavailable(f"ffprobe could not download the file: {e}") from e
            if e.returncode < 0 or _NO_MEMORY.search(str(e)):
                raise ProbeStopped(f"ffprobe was stopped: {e}") from e
            raise ValueError(f"ffprobe cannot read the file: {e}") from e
        data = json.loads("\n".join(out))
        # a cover picture is a video stream too, but not the match
        video = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"
                      and not (s.get("disposition") or {}).get("attached_pic")), None)
        if video is None:
            return {"has_video": False}

        def rate(v: str | None) -> float:
            if not v or "/" not in v:
                return 0.0
            a, b = v.split("/")
            return float(a) / float(b) if float(b) else 0.0

        avg, base = rate(video.get("avg_frame_rate")), rate(video.get("r_frame_rate"))
        return {
            "has_video": True, "codec": video.get("codec_name"), "width": video.get("width"),
            "height": video.get("height"), "fps": avg or base,
            "duration_ms": video_length_ms(video, data.get("format", {})),
            "is_vfr": bool(avg and base and abs(avg - base) / base > 0.02),
        }


def decide(probe: dict[str, Any], size_bytes: int, s: Settings) -> tuple[bool, str | None, list[dict]]:
    """Pure decision function: (ok, reject_code, warnings)."""
    if size_bytes > s.max_upload_bytes:
        return False, RejectCode.TOO_LARGE, []
    if not probe.get("has_video"):
        return False, RejectCode.NO_VIDEO_STREAM, []
    dur = (probe.get("duration_ms") or 0) / 1000
    if dur > s.max_video_seconds:
        return False, RejectCode.TOO_LONG, []
    if dur < s.min_video_seconds:
        return False, RejectCode.TOO_SHORT, []
    h = probe.get("height") or 0
    if h < s.min_video_height_reject:
        return False, RejectCode.RESOLUTION_TOO_LOW, []
    warnings: list[dict] = []
    if h < s.min_video_height_warn:
        warnings.append({"code": WarningCode.LOW_RESOLUTION, "params": {"height": h}})
    if probe.get("is_vfr"):
        warnings.append({"code": WarningCode.VARIABLE_FRAME_RATE, "params": {}})
    if (probe.get("fps") or 0) < 20:
        warnings.append({"code": WarningCode.LOW_FPS, "params": {"fps": probe.get("fps")}})
    return True, None, warnings


def validate_asset(db: Database, settings: Settings, prober: Prober, asset_id: str) -> str:
    """Check the file, record the result, and start the first run if needed.

    Returns ready | rejected | retry | missing."""
    with db.tx() as conn:
        asset = conn.execute("select * from core.video_asset where id=%s", [asset_id]).fetchone()
    if asset is None:
        log.info("validation skipped: the video was deleted", extra={"asset_id": str(asset_id)})
        return "missing"
    if asset["status"] != "validating":
        return asset["status"]  # task redelivered
    with log_context(asset_id=asset_id, match_id=asset["match_id"]):
        return _validate(db, settings, prober, asset)


def _validate(db: Database, settings: Settings, prober: Prober, asset: dict[str, Any]) -> str:
    try:
        probe = prober.probe(asset)
        ok, reject, warnings = decide(probe, asset["size_bytes"], settings)
    except ProbeUnavailable:
        log.warning("the video was not checked, the check will be repeated", exc_info=True)
        return "retry"
    except ProbeStopped:
        with db.tx() as conn:
            n = one(conn.execute("select core.note_validation_attempt(%s) as n", [asset["id"]]))["n"] or 0
        if n < MAX_STOPPED:
            log.warning("the check of the video was stopped (%d of %d), it will be repeated", n, MAX_STOPPED, exc_info=True)
            return "retry"
        log.warning("the video is rejected: the check never comes to its end", exc_info=True)
        probe, ok, reject, warnings = {}, False, RejectCode.UNREADABLE, []
    except Exception:  # an untrusted file can break anything
        log.warning("the video is rejected: it cannot be read", exc_info=True)
        probe, ok, reject, warnings = {}, False, RejectCode.UNREADABLE, []

    with db.tx() as conn:
        match_id = one(conn.execute(
            "select core.finish_validation(%s, %s, %s, %s, %s) as m",
            [asset["id"], ok, Jsonb(probe), str(reject) if reject else None, Jsonb(warnings)]))["m"]
        if ok and match_id is not None:
            _start_first_run(conn, settings, match_id)
    log.info("video checked: %s", "ready" if ok else f"rejected, {reject}", extra={"warnings": warnings})
    return "ready" if ok else "rejected"


def _start_first_run(conn: Conn, settings: Settings, match_id: Any) -> None:
    if conn.execute("select 1 from perception.run where match_id=%s limit 1", [match_id]).fetchone():
        return
    try:
        with conn.transaction():  # a refusal must not undo the result of the validation
            create_run(conn, match_id=match_id, plugin_version=plugin_version(),
                       pipeline_version=settings.pipeline_version, max_active=settings.max_active_runs_per_match)
    except psycopg.Error as e:
        code = gate_error_code(e)
        if code is None:
            raise
        log.warning("the first run was not started automatically: %s", code)


def stuck_validation_ids(db: Database, older_than_seconds: int = 300) -> list[str]:
    """Files stuck in ``validating`` longer than the threshold (the validation task was lost)."""
    with db.tx() as conn:
        return [str(r["id"]) for r in conn.execute(
            "select id from core.video_asset where status='validating'"
            " and uploaded_at < now() - make_interval(secs => %s)", [older_than_seconds])]

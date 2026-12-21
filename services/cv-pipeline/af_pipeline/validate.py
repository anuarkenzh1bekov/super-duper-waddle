"""Validates an uploaded video in the worker (status ``validating`` → ``ready`` / ``rejected``).

The uploaded file is untrusted: ffprobe runs without a shell, with an allowlist of protocols
(only https/http to a presigned URL) and a timeout. After a successful check, a match with no runs
gets its first run created automatically.
"""

from __future__ import annotations

import json
import logging
import subprocess
from dataclasses import dataclass, field
from typing import Any, Protocol

from psycopg.types.json import Jsonb

from af_common.db import Database
from af_common.runs import create_run
from af_common.s3 import S3Client
from af_common.settings import Settings
from af_contracts import RejectCode, WarningCode
from af_sports import plugin_version

log = logging.getLogger("af.validate")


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


class FfprobeProber:
    def __init__(self, s3: S3Client, timeout: int = 60) -> None:
        self.s3, self.timeout = s3, timeout

    def probe(self, asset: dict[str, Any]) -> dict[str, Any]:
        url = self.s3.presign_get(asset["s3_key"], ttl=600)
        out = subprocess.run(  # noqa: S603 - arguments passed as a list, no shell
            ["ffprobe", "-v", "error", "-protocol_whitelist", "https,http,tcp,tls,crypto",
             "-print_format", "json", "-show_streams", "-show_format", url],
            capture_output=True, timeout=self.timeout, check=True, text=True).stdout
        data = json.loads(out)
        video = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), None)
        if video is None:
            return {"has_video": False}

        def rate(v: str | None) -> float:
            if not v or "/" not in v:
                return 0.0
            a, b = v.split("/")
            return float(a) / float(b) if float(b) else 0.0

        avg, r = rate(video.get("avg_frame_rate")), rate(video.get("r_frame_rate"))
        return {
            "has_video": True, "codec": video.get("codec_name"), "width": video.get("width"),
            "height": video.get("height"), "fps": avg or r,
            "duration_ms": int(float(data.get("format", {}).get("duration", 0)) * 1000),
            "is_vfr": bool(avg and r and abs(avg - r) / r > 0.02),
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
    """Check the file, record the result, and start the first run if needed. Returns the status."""
    with db.tx() as conn:
        asset = conn.execute("select * from core.video_asset where id=%s", [asset_id]).fetchone()
    if asset is None:
        return "missing"
    if asset["status"] != "validating":
        return asset["status"]  # task redelivered

    try:
        probe = prober.probe(asset)
        ok, reject, warnings = decide(probe, asset["size_bytes"], settings)
    except Exception:  # noqa: BLE001 - an untrusted file can break anything
        log.warning("probe failed", exc_info=True, extra={"asset_id": str(asset_id)})
        probe, ok, reject, warnings = {}, False, RejectCode.UNREADABLE, []

    with db.tx() as conn:
        match_id = conn.execute(
            "select core.finish_validation(%s, %s, %s, %s, %s) as m",
            [asset_id, ok, Jsonb(probe), str(reject) if reject else None, Jsonb(warnings)]).fetchone()["m"]
        if ok and match_id is not None:
            has_runs = conn.execute("select 1 from perception.run where match_id=%s limit 1", [match_id]).fetchone()
            if not has_runs:
                create_run(conn, match_id=match_id, plugin_version=plugin_version(),
                           pipeline_version=settings.pipeline_version,
                           max_active=settings.max_active_runs_per_match)
    return "ready" if ok else "rejected"


def stuck_validation_ids(db: Database, older_than_seconds: int = 300) -> list[str]:
    """Files stuck in ``validating`` longer than the threshold (the validation task was lost)."""
    with db.tx() as conn:
        return [str(r["id"]) for r in conn.execute(
            "select id from core.video_asset where status='validating'"
            " and uploaded_at < now() - make_interval(secs => %s)", [older_than_seconds])]


def sweep_stuck_validations(db: Database, settings: Settings, prober: Prober, older_than_seconds: int = 300) -> int:
    """Validate stuck files in the calling process. Blocking: never call it from the scheduler loop
    (ffprobe can take a minute per file); the scheduler re-enqueues the task instead."""
    ids = stuck_validation_ids(db, older_than_seconds)
    for i in ids:
        validate_asset(db, settings, prober, i)
    return len(ids)

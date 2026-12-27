"""Validates an uploaded video in the worker (status ``validating`` → ``ready`` / ``rejected``).

The uploaded file is untrusted: ffprobe runs without a shell, with an allowlist of protocols
(only https/http to a presigned URL), an allowlist of file formats and a timeout. After a successful check, a match with no runs
gets its first run created automatically.

Only the file itself can cause a rejection. When the storage or ffprobe is not available the file stays in
``validating`` and the scheduler sends the task again. A check that was stopped before its end (time limit, no memory) or that
broke by itself says little about the file, so it is repeated, but only a few times.

The header of a file says how long the video should be. Whether the video is there is seen only at its end: a copy that broke
off keeps the header of the whole one.
"""

from __future__ import annotations

import json
import logging
import math
import re
import time
from collections.abc import Callable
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
ENDS_EARLY_MS = 5_000  # less than this is not worth a warning
# Real containers only. Playlists (hls, dash, concat) are text files with addresses that ffmpeg opens by itself: with them
# an uploaded file could send requests to the internal network. Every other call of ffmpeg on an upload needs this too.
SAFE_INPUT = ("-protocol_whitelist", "https,http,tcp,tls,crypto",
              "-format_whitelist", "mov,matroska,mpegts,avi",
              # In microseconds. A storage that vanishes does not always close the connection, and ffmpeg would wait for its next
              # byte until the time limit of the stage. ffmpeg connects again after this pause, ffprobe reports the network.
              "-rw_timeout", "20000000")
_REFUSED = re.compile(r"HTTP error|Server returned", re.IGNORECASE)  # the storage answered, but not with the file
_NO_MEMORY = re.compile(r"Cannot allocate memory", re.IGNORECASE)
_NO_SPACE = re.compile(r"No space left on device", re.IGNORECASE)
_PROTOCOL = re.compile(r"\[(?:tcp|tls|https?) @")  # said by the part of ffmpeg that talks to the storage
# How ffmpeg 7.1 ends when it cannot open the input or finds no picture in it, and its exit code when most pictures cannot be
# decoded (-max_error_rate).
_BAD_INPUT = re.compile(r"Error opening input(?: files)?: Invalid data|matches no streams", re.IGNORECASE)
_BAD_PICTURES = 69
# The storage refuses a range behind the last byte with 416. ffprobe names only 400, 401, 403 and 404, any other is "4XX".
_PAST_THE_END = re.compile(r"HTTP error 416|Server returned 4XX", re.IGNORECASE)

_TAG_TIME = re.compile(r"(\d+):(\d\d):(\d\d(?:\.\d+)?)")


def missing_ms_allowed(expected_ms: int) -> int:
    """How much earlier than the header says a video may end. Headers are not exact, and a recorder may lose its last seconds."""
    return max(5_000, expected_ms // 50)


def _storage_failed(e: ProcessFailed) -> bool:
    return e.network or any(p.search(str(e)) for p in (_REFUSED, _PROTOCOL))


def blames_the_file(e: ProcessFailed) -> bool:
    """Whether ffprobe gave up because of the file it read, and not because of the storage or the worker."""
    return e.returncode > 0 and not _storage_failed(e) and not any(p.search(str(e)) for p in (_NO_MEMORY, _NO_SPACE))


def cannot_be_converted(e: ProcessFailed) -> bool:
    """The same for ffmpeg, which also writes: a missing encoder or a folder it may not use fails the same way for every video,
    and would reject them all. So here the message has to speak about the input."""
    return blames_the_file(e) and (e.returncode == _BAD_PICTURES or bool(_BAD_INPUT.search(str(e))))


class Unreadable(Exception):
    """The file is not a video that can be read."""


class ProbeUnavailable(Exception):
    """The check could not be done (storage or ffprobe is not available); says nothing about the file."""


class ProbeStopped(Exception):
    """The check did not come to its end: time limit, or killed because the memory ran out. The file may be the reason or not."""


class Prober(Protocol):
    def probe(self, asset: dict[str, Any]) -> dict[str, Any]:
        """duration_ms, fps, width, height, codec, is_vfr, has_video, end_ms (where the picture really ends; None: not known).
        ``Unreadable`` when the file cannot be read."""


@dataclass
class MockProber:
    """Stub: returns the given characteristics (by default, a normal 1080p match)."""

    result: dict[str, Any] = field(default_factory=lambda: {
        "duration_ms": 600_000, "fps": 25.0, "width": 1920, "height": 1080,
        "codec": "h264", "is_vfr": False, "has_video": True})
    fail: bool = False

    def probe(self, asset: dict[str, Any]) -> dict[str, Any]:
        if self.fail:
            raise Unreadable("mock: unreadable")
        return dict(self.result)


def video_length_ms(video: dict[str, Any], container: dict[str, Any]) -> int:
    """The length of the picture. The container is as long as its longest stream, and the sound may go on after the picture:
    then the timeline of the match would have a part without video. Matroska keeps the length of a stream in a tag."""
    if video.get("duration"):
        return int(float(video["duration"]) * 1000)
    if m := _TAG_TIME.fullmatch(str((video.get("tags") or {}).get("DURATION", ""))):
        return int((int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3])) * 1000)
    return int(float(container.get("duration", 0)) * 1000)


def _seconds(value: Any) -> float | None:
    """ffprobe writes "N/A" or nothing for what the file does not say."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


class FfprobeProber:
    def __init__(self, s3: S3Client, timeout: int = 60, end_timeout: int = 60) -> None:
        self.s3, self.timeout, self.end_timeout = s3, timeout, end_timeout

    def _ask_storage(self, key: str) -> None:
        try:
            if self.s3.head(key) is None:
                raise Unreadable("the uploaded object is missing in the storage")
        except (BotoCoreError, ClientError) as e:
            raise ProbeUnavailable("the storage does not answer") from e

    def _ffprobe(self, url: str, *args: str, on_line: Callable[[str], None], timeout: int) -> None:
        deadline = time.monotonic() + timeout

        def in_time() -> None:
            if time.monotonic() > deadline:
                raise ProbeStopped(f"ffprobe did not finish in {timeout} s")

        try:
            run_child(["ffprobe", "-v", "error", *SAFE_INPUT, *args, url], check=in_time, on_line=on_line)
        except OSError as e:
            raise ProbeUnavailable("ffprobe did not start; is ffmpeg installed in this image?") from e

    def probe(self, asset: dict[str, Any]) -> dict[str, Any]:
        self._ask_storage(asset["s3_key"])
        url = self.s3.presign_get(asset["s3_key"], ttl=600)
        out: list[str] = []
        try:
            self._ffprobe(url, "-print_format", "json", "-show_streams", "-show_format", on_line=out.append,
                          timeout=self.timeout)
        except ProcessFailed as e:
            if not e.network and _PAST_THE_END.search(str(e)):
                # the header points behind the last byte, or the storage has too much to do: tried again, but not for ever
                raise ProbeStopped(f"the storage refused a part of the file: {e}") from e
            if _storage_failed(e):
                raise ProbeUnavailable(f"ffprobe could not download the file: {e}") from e
            if not blames_the_file(e):
                raise ProbeStopped(f"ffprobe was stopped: {e}") from e
            raise Unreadable(f"ffprobe cannot read the file: {e}") from e
        try:
            found, start_s = self._facts(json.loads("\n".join(out)))
        except (ValueError, TypeError, AttributeError, OverflowError) as e:  # the values come from an untrusted file
            raise Unreadable("ffprobe says something about the file that makes no sense") from e
        if found["has_video"] and found["duration_ms"] > 0:
            found["end_ms"] = self._end_ms(asset["s3_key"], url, found["duration_ms"], start_s)
        return found

    def _end_ms(self, key: str, url: str, expected_ms: int, start_s: float) -> int | None:
        """Where the picture ends, read from the last part of the file only. 0: there is no picture in that part. None: this
        cannot be said in time (a file without an index has to be read whole); then the stage that converts the video says it.

        ffprobe takes a broken connection for the end of the file, so an end that comes too early is looked for once more."""
        ends: list[int | None] = []
        while len(ends) < 2:
            try:
                ends.append(self._last_picture_ms(url, expected_ms, start_s))
            except ProbeStopped:
                log.info("the end of the video was not reached in time; the file is accepted by its header")
                return None
            if ends[-1] is None or ends[-1] >= expected_ms - missing_ms_allowed(expected_ms):
                return ends[-1]
            self._ask_storage(key)
        if ends[0] != ends[1]:
            raise ProbeUnavailable("the end of the video is not in the same place twice: the connection breaks off")
        return ends[1]

    def _last_picture_ms(self, url: str, expected_ms: int, start_s: float) -> int | None:
        """0 when nothing was found; None when ffprobe cannot answer for this file."""
        last: float | None = None

        def on_line(line: str) -> None:
            nonlocal last
            # an avi has no presentation times
            times = [t for v in line.split(",")[:2] if (t := _seconds(v)) is not None]
            if times and (last is None or times[0] > last):
                last = times[0]

        allowed_s = missing_ms_allowed(expected_ms) / 1000
        since = max(0.0, start_s + expected_ms / 1000 - allowed_s - 1)
        # The end is named, although the file ends long before it: without one ffprobe 7.1 looks at memory it has not set, and
        # says from time to time that a whole video has nothing there. It is a time and not a length ("%+600"): a length is
        # counted from the first packet after the jump, which may land far before "since".
        interval = f"{since:.3f}%{start_s + expected_ms / 1000 + 600:.3f}"
        try:
            self._ffprobe(url, "-select_streams", "V:0", "-read_intervals", interval, "-show_entries",
                          "packet=pts_time,dts_time", "-of", "csv=p=0", on_line=on_line, timeout=self.end_timeout)
        except ProcessFailed as e:
            if _PAST_THE_END.search(str(e)):  # the index points behind the last byte of the file
                return 0
            if _storage_failed(e):
                raise ProbeUnavailable(f"ffprobe could not download the file: {e}") from e
            log.info("the end of the video cannot be looked at, the file is accepted by its header: %s", e)
            return None
        return max(0, round((last - start_s) * 1000)) if last is not None else 0

    @staticmethod
    def _facts(data: dict[str, Any]) -> tuple[dict[str, Any], float]:
        """What the header says, and the time of the first picture (a transport stream does not begin at zero)."""
        # a cover picture is a video stream too, but not the match
        video = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"
                      and not (s.get("disposition") or {}).get("attached_pic")), None)
        if video is None:
            return {"has_video": False}, 0.0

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
        }, _seconds(video.get("start_time")) or 0.0


def decide(probe: dict[str, Any], size_bytes: int, s: Settings) -> tuple[bool, str | None, list[dict]]:
    """Pure decision function: (ok, reject_code, warnings)."""
    if size_bytes > s.max_upload_bytes:
        return False, RejectCode.TOO_LARGE, []
    if not probe.get("has_video"):
        return False, RejectCode.NO_VIDEO_STREAM, []
    dur = (probe.get("duration_ms") or 0) / 1000
    if dur <= 0:  # not "too short": the header is damaged or does not say it
        return False, RejectCode.UNREADABLE, []
    if dur > s.max_video_seconds:
        return False, RejectCode.TOO_LONG, []
    if dur < s.min_video_seconds:
        return False, RejectCode.TOO_SHORT, []
    h = probe.get("height") or 0
    if h < s.min_video_height_reject:
        return False, RejectCode.RESOLUTION_TOO_LOW, []
    warnings: list[dict] = []
    if probe.get("end_ms") is not None:
        missing = probe["duration_ms"] - probe["end_ms"]
        if missing > missing_ms_allowed(probe["duration_ms"]):
            return False, RejectCode.INCOMPLETE, []
        if missing > ENDS_EARLY_MS:
            warnings.append({"code": WarningCode.ENDS_EARLY, "params": {"missing_ms": missing}})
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
    probe: dict[str, Any] = {}
    ok, warnings = False, list[dict]()
    reject: str | None
    try:
        probe = prober.probe(asset)
        ok, reject, warnings = decide(probe, asset["size_bytes"], settings)
    except ProbeUnavailable:
        log.warning("the video was not checked, the check will be repeated", exc_info=True)
        return "retry"
    except Unreadable:
        log.warning("the video is rejected: it cannot be read", exc_info=True)
        reject = RejectCode.UNREADABLE
    except Exception as e:  # ProbeStopped, or an error of this program: the file is not blamed for it at once
        with db.tx() as conn:
            n = one(conn.execute("select core.note_validation_attempt(%s) as n", [asset["id"]]))["n"] or 0
        stopped = isinstance(e, ProbeStopped)
        if n < MAX_STOPPED:
            log.log(logging.WARNING if stopped else logging.ERROR, "the check of the video %s (%d of %d), it will be repeated",
                    "was stopped" if stopped else "broke", n, MAX_STOPPED, exc_info=True)
            return "retry"
        log.log(logging.WARNING if stopped else logging.ERROR, "the video is rejected: the check never comes to its end",
                exc_info=True)
        reject = RejectCode.UNREADABLE if stopped else RejectCode.CHECK_FAILED
    if ok and probe.get("end_ms"):
        # the time line of the match ends with its last picture, whatever the header says
        probe = {**probe, "duration_ms": min(probe["duration_ms"], probe["end_ms"] + _frame_ms(probe))}

    with db.tx() as conn:
        match_id = one(conn.execute(
            "select core.finish_validation(%s, %s, %s, %s, %s) as m",
            [asset["id"], ok, Jsonb(probe), str(reject) if reject else None, Jsonb(warnings)]))["m"]
        if ok and match_id is not None:
            _start_first_run(conn, settings, match_id, asset["id"])
    log.info("video checked: %s", "ready" if ok else f"rejected, {reject}", extra={"warnings": warnings})
    return "ready" if ok else "rejected"


def _frame_ms(probe: dict[str, Any]) -> int:
    """``end_ms`` is when the last picture appears; it stays for as long as every other one."""
    return round(1000 / probe["fps"]) if probe.get("fps") else 0


def _start_first_run(conn: Conn, settings: Settings, match_id: Any, asset_id: Any) -> None:
    """The first run of this video. Runs of an earlier video of the match, which was rejected, do not count."""
    if conn.execute("select 1 from perception.run where match_id=%s and %s = any(video_asset_ids) limit 1",
                    [match_id, asset_id]).fetchone():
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

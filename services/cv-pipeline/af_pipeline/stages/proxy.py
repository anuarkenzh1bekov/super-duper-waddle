"""The first real stage: the 720p video of the report, made by ffmpeg from the uploaded file.

The file is untrusted, so ffmpeg gets the same restrictions as ffprobe (``SAFE_INPUT``). It reads the source from the storage by
a signed address: a match can be larger than the disk of the worker.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from af_common.db import Conn
from af_common.hashing import canonical_json
from af_contracts import Gate, RejectCode, WarningCode
from af_pipeline.process import ProcessFailed
from af_pipeline.stages.base import PermanentStageError, StageContext, StageImpl, StageResult, UnusableVideo
from af_pipeline.validate import ENDS_EARLY_MS, SAFE_INPUT, cannot_be_converted, missing_ms_allowed

HEIGHT = 720
MAX_FPS = 30
_OUT_TIME = re.compile(r"out_time_us=(\d+)")


def command(url: str, out: Path, fps: float) -> list[str]:
    return [
        "ffmpeg", "-nostdin", "-v", "error", "-progress", "pipe:1", "-nostats",
        *SAFE_INPUT, "-reconnect", "1", "-reconnect_on_network_error", "1", "-reconnect_delay_max", "10", "-i", url,
        # only the picture (V: not a cover image): the sound of a children's match is what people beside the pitch say, and nothing uses it
        "-map", "0:V:0", "-an", "-sn", "-dn",
        "-map_metadata", "-1", "-map_chapters", "-1",  # a phone writes the place and its owner into the file
        "-vf", f"scale=-2:trunc(min({HEIGHT}\\,ih)/2)*2", "-fps_mode", "cfr", "-r", f"{min(fps or 25.0, MAX_FPS):.6g}",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "26", "-pix_fmt", "yuv420p",
        "-force_key_frames", "expr:gte(t,n_forced*2)",  # a jump to a moment lands within two seconds of it
        "-movflags", "+faststart", "-y", str(out),
    ]


class FfmpegProxy(StageImpl):
    name = "proxy"
    version = "ffmpeg-2"  # 2: the real length of a video that ends early
    config_keys = ("analysis_fps",)
    synthetic = False

    def __init__(self, source_url: Callable[[str, int], str]) -> None:
        """``source_url(key, seconds)`` gives an address of the stored file that is valid for this long."""
        self.source_url = source_url

    def external_inputs(self, conn: Conn, run: Mapping[str, Any]) -> dict[str, Any]:
        # probe.json has only the size and the length: two videos may well have the same ones
        return {"source": (run.get("config") or {}).get("source")}

    def execute(self, ctx: StageContext) -> StageResult:
        if len(ctx.assets) != 1:
            raise PermanentStageError(f"the proxy is made of one video, this run has {len(ctx.assets)}")
        asset = ctx.assets[0]
        expected = ctx.read_json("probe", "probe.json")["duration_ms"]
        out, done = ctx.workdir / "proxy.mp4", 0

        def on_line(line: str) -> None:
            nonlocal done
            if m := _OUT_TIME.search(line):
                done = int(m[1]) // 1000
                ctx.progress(done / max(expected, 1))

        ttl = int(ctx.settings.stage_timeout(self.name)) + 60
        try:
            ctx.run_process(command(self.source_url(asset["s3_key"], ttl), out, float(asset.get("fps") or 0)), on_line=on_line)
        except ProcessFailed as e:
            self._ask_storage(ctx, asset["s3_key"])
            if cannot_be_converted(e):
                raise UnusableVideo(str(e), RejectCode.UNREADABLE) from e
            raise
        missing = expected - done
        if missing > missing_ms_allowed(expected):
            # ffmpeg takes a broken connection for the end of the file and reports success
            self._ask_storage(ctx, asset["s3_key"])
            raise UnusableVideo(f"the video ends at {done} ms instead of {expected} ms", RejectCode.INCOMPLETE, done)
        length, warnings = expected, []
        if missing > ENDS_EARLY_MS:  # the check of the upload did not get as far as the end of this file
            length = done
            warnings.append({"code": WarningCode.ENDS_EARLY.value, "params": {"missing_ms": missing}})
        fps = int(ctx.cfg("analysis_fps"))
        timebase = {"analysis_fps": fps, "duration_ms": length, "n_frames": length * fps // 1000, "cfr": True}
        return StageResult(files={"timebase.json": canonical_json(timebase), "proxy.mp4": out}, warnings=warnings,
                           gate=Gate.WARNING if warnings else Gate.OK)

    @staticmethod
    def _ask_storage(ctx: StageContext, key: str) -> None:
        """ffmpeg read the source by itself and does not always say what went wrong. If the storage does not answer now, its
        own error is raised, and the stage waits (see outage) instead of losing an attempt."""
        if not ctx.store.exists(key):
            raise PermanentStageError("the uploaded video is not in the storage any more")

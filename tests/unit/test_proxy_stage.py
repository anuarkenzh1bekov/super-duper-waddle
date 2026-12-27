"""The 720p video with a real ffmpeg. Skipped where ffmpeg is not installed; CI runs this file inside the image."""

import http.server
import json
import random
import shutil
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from af_common.hashing import canonical_json
from af_common.settings import Settings
from af_contracts import STAGES, Gate, RejectCode, WarningCode
from af_pipeline import process, validate
from af_pipeline.runtime import real_stages
from af_pipeline.stages import registry
from af_pipeline.stages.base import Fenced, PermanentStageError, StageContext, StageInput, UnusableVideo
from af_pipeline.stages.proxy import FfmpegProxy, command
from af_pipeline.store import LocalStore
from af_pipeline.validate import FfprobeProber, ProbeStopped, ProbeUnavailable, Unreadable, decide

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")


def test_the_real_stage_is_used_only_when_it_is_switched_on():
    s3 = SimpleNamespace(presign_get=lambda key, ttl: "")
    assert real_stages(Settings(proxy_stage="mock"), s3) == ()
    reg = registry(True, real_stages(Settings(proxy_stage="ffmpeg"), s3))
    assert isinstance(reg["proxy"], FfmpegProxy) and set(reg) == set(STAGES)
    assert not reg["proxy"].synthetic and reg["detect"].synthetic  # one real stage does not make the numbers real
    with pytest.raises(RuntimeError, match="AF_VIDEO_PROBE"):
        real_stages(Settings(proxy_stage="ffmpeg", video_probe="mock"), s3)


def test_another_video_with_the_same_length_and_size_is_another_input():
    impl = FfmpegProxy(lambda key, ttl: "")
    assert impl.external_inputs(None, {"config": {"source": "a"}}) != impl.external_inputs(None, {"config": {"source": "b"}})


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    """A small file server that understands Range, like the storage."""
    root = tmp_path_factory.mktemp("site")

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            data = (root / self.path.strip("/").split("?")[0]).read_bytes()
            start = int((self.headers.get("Range") or "bytes=0-")[6:].split("-")[0])
            if start >= len(data):
                self.send_response(416)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(206)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
            self.send_header("Content-Length", str(len(data) - start))
            self.end_headers()
            try:
                self.wfile.write(data[start:])
            except OSError:
                pass

        def log_message(self, *a):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield SimpleNamespace(root=root, url=lambda key, ttl: f"http://127.0.0.1:{server.server_port}/{key}?X-Amz-Signature=s3cr3t")
    server.shutdown()


def make(path, *args):
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args, str(path)], check=True)


def context(tmp_path, key, *, duration_ms, fps, cancel=None, progress=None):
    store = LocalStore(tmp_path / "store")
    store.put("probe/probe.json", canonical_json({"duration_ms": duration_ms}))
    store.put(key, b"the video itself is served by the site")
    return StageContext(db=None, store=store, settings=Settings(), run={"id": "r"}, match={"id": "m", "sport": "football"},
                        assets=[{"s3_key": key, "fps": fps}], config={"analysis_fps": 10}, stage="proxy", attempt=1,
                        stage_run_id="s", deps={"probe": StageInput("probe", "probe/", "h")},
                        cancel=cancel or threading.Event(), progress_cb=progress, declared_keys=FfmpegProxy.config_keys)


@needs_ffmpeg
def test_the_video_becomes_720p_with_a_constant_rate_and_without_sound_and_place(tmp_path, site):
    make(site.root / "phone.mp4", "-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=50", "-f", "lavfi", "-i", "sine",
         "-t", "6", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-metadata", "location=+43.2389-076.8897/")
    seen = []
    ctx = context(tmp_path, "phone.mp4", duration_ms=6000, fps=50.0, progress=seen.append)
    result = FfmpegProxy(site.url).execute(ctx)
    info = json.loads(subprocess.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", "-show_format",
                                      str(result.files["proxy.mp4"])], capture_output=True, text=True, check=True).stdout)
    (video,) = info["streams"]  # one stream: no sound
    assert (video["width"], video["height"], video["avg_frame_rate"], video["codec_name"]) == (1280, 720, "30/1", "h264")
    assert abs(float(info["format"]["duration"]) - 6) < 0.2
    assert "43.2389" not in json.dumps(info) and b"43.2389" not in result.files["proxy.mp4"].read_bytes()
    assert json.loads(result.files["timebase.json"]) == {"analysis_fps": 10, "cfr": True, "duration_ms": 6000, "n_frames": 60}
    assert seen and seen == sorted(seen) and seen[-1] > 0.9


@needs_ffmpeg
def test_a_small_video_with_odd_sides_is_not_enlarged(tmp_path, site):
    make(site.root / "odd.mkv", "-f", "lavfi", "-i", "testsrc2=size=642x482:rate=25", "-t", "2", "-vf",
         "crop=641:481:0:0:exact=1,format=yuv444p", "-c:v", "libx264", "-preset", "ultrafast")
    out = FfmpegProxy(site.url).execute(context(tmp_path, "odd.mkv", duration_ms=2000, fps=25.0)).files["proxy.mp4"]
    size = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=height,pix_fmt", "-of", "csv=p=0", str(out)],
                          capture_output=True, text=True, check=True).stdout.strip()
    assert size == "480,yuv420p"


@needs_ffmpeg
@pytest.mark.parametrize("name", ["loud.mp4", "loud.mkv"])
def test_sound_that_is_longer_than_the_picture_is_not_a_broken_file(tmp_path, site, name):
    make(site.root / name, "-f", "lavfi", "-i", "sine=duration=20", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25:duration=4",
         "-c:v", "libx264", "-preset", "ultrafast")
    s3 = SimpleNamespace(head=lambda key: {"size": 1}, presign_get=site.url)
    probe = FfprobeProber(s3).probe({"s3_key": name})
    assert abs(probe["duration_ms"] - 4000) < 100
    result = FfmpegProxy(site.url).execute(context(tmp_path, name, duration_ms=probe["duration_ms"], fps=probe["fps"]))
    assert result.files["proxy.mp4"].stat().st_size > 1000


@needs_ffmpeg
def test_a_source_that_breaks_off_is_a_failure_and_not_a_short_video(tmp_path, site):
    make(site.root / "short.mp4", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25", "-t", "3", "-c:v", "libx264",
         "-preset", "ultrafast")
    with pytest.raises(UnusableVideo, match="ends at") as e:
        FfmpegProxy(site.url).execute(context(tmp_path, "short.mp4", duration_ms=60_000, fps=25.0))
    assert e.value.reject_code == RejectCode.INCOMPLETE


@needs_ffmpeg
def test_a_playlist_is_refused_and_the_signed_address_is_not_in_the_error(tmp_path, site):
    (site.root / "list.mp4").write_text("#EXTM3U\n#EXTINF:5,\nhttp://127.0.0.1:9/internal\n#EXT-X-ENDLIST\n")
    with pytest.raises(UnusableVideo) as e:
        FfmpegProxy(site.url).execute(context(tmp_path, "list.mp4", duration_ms=5000, fps=25.0))
    assert "s3cr3t" not in str(e.value) and e.value.reject_code == RejectCode.UNREADABLE


@needs_ffmpeg
def test_a_cancelled_run_stops_ffmpeg(tmp_path, site):
    make(site.root / "long.mp4", "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=25", "-t", "40", "-c:v", "libx264",
         "-preset", "ultrafast")
    cancel = threading.Event()
    ctx = context(tmp_path, "long.mp4", duration_ms=40_000, fps=25.0, cancel=cancel, progress=lambda f: cancel.set())
    with pytest.raises(Fenced):
        FfmpegProxy(site.url).execute(ctx)


@needs_ffmpeg
def test_a_storage_that_goes_away_is_an_outage_and_not_a_bad_video(tmp_path, site, monkeypatch):
    """ffmpeg reads the source by itself and calls a lost connection the end of the file."""
    from botocore.exceptions import EndpointConnectionError

    from af_pipeline.outage import is_outage

    def away(self, key):
        raise EndpointConnectionError(endpoint_url="http://minio")

    make(site.root / "cut.mp4", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25", "-t", "3", "-c:v", "libx264",
         "-preset", "ultrafast")
    ctx = context(tmp_path, "cut.mp4", duration_ms=60_000, fps=25.0)
    monkeypatch.setattr(LocalStore, "exists", away)
    with pytest.raises(EndpointConnectionError) as e:
        FfmpegProxy(site.url).execute(ctx)
    assert is_outage(e.value)


def test_a_source_that_is_gone_is_not_tried_again(tmp_path):
    ctx = context(tmp_path, "gone.mp4", duration_ms=5000, fps=25.0)
    (tmp_path / "store" / "gone.mp4").unlink()
    with pytest.raises(PermanentStageError, match="not in the storage"):
        FfmpegProxy._ask_storage(ctx, "gone.mp4")


def test_two_videos_in_one_run_are_refused():
    with pytest.raises(PermanentStageError, match="one video"):
        FfmpegProxy(lambda key, ttl: "").execute(SimpleNamespace(assets=[1, 2]))


def test_a_cover_picture_is_not_the_match(monkeypatch):
    """A cover image inside the file is a video stream as well and may come first."""
    streams = [{"codec_type": "video", "codec_name": "mjpeg", "width": 200, "height": 200, "disposition": {"attached_pic": 1}},
               {"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080, "avg_frame_rate": "25/1",
                "r_frame_rate": "25/1", "duration": "60.0", "disposition": {"attached_pic": 0}}]
    answer = json.dumps({"streams": streams, "format": {"duration": "60.0"}})
    monkeypatch.setattr(validate, "run_child", lambda cmd, *, check, on_line: on_line(
        "59.96,59.96" if "-read_intervals" in cmd else answer))
    s3 = SimpleNamespace(head=lambda key: {"size": 1}, presign_get=lambda key, ttl: "http://store/v")
    assert FfprobeProber(s3).probe({"s3_key": "v"})["height"] == 1080
    cmd = command("http://store/v", Path("out.mp4"), 25.0)
    assert cmd[cmd.index("-map") + 1] == "0:V:0"  # V: without cover images


# ------------------------------------------------------------------ the end of the video (see FfprobeProber)
SMALL = Settings(min_video_height_warn=480)  # these files are small to be made quickly
FORMATS = {"front.mp4": ["-movflags", "+faststart"], "back.mp4": [], "ok.mkv": [], "ok.ts": [], "ok.avi": []}


@pytest.fixture(scope="module")
def match_files(site):
    """Two minutes of picture in every container that is accepted, one key picture in two seconds."""
    make(site.root / "back.mp4", "-f", "lavfi", "-i", "testsrc2=size=854x480:rate=25", "-t", "120", "-c:v", "libx264",
         "-preset", "ultrafast", "-g", "50", "-pix_fmt", "yuv420p")
    for name, args in FORMATS.items():
        if name != "back.mp4":
            make(site.root / name, "-i", str(site.root / "back.mp4"), "-c", "copy", *args)
    return site


def prober(site, **kw):
    return FfprobeProber(SimpleNamespace(head=lambda key: {"size": 1}, presign_get=site.url), **kw)


def cut(site, name, share):
    data = (site.root / name).read_bytes()
    out = f"cut{int(share * 100)}-{name}"
    (site.root / out).write_bytes(data[: int(len(data) * share)])
    return out


@needs_ffmpeg
@pytest.mark.parametrize("name", FORMATS)
def test_the_end_of_a_whole_video_is_found_in_every_container(match_files, name):
    found = prober(match_files).probe({"s3_key": name})
    assert abs(found["duration_ms"] - 120_000) < 300 and abs(found["end_ms"] - 119_960) < 300, found
    ok, reject, warnings = decide(found, 1000, SMALL)
    assert ok and reject is None and WarningCode.ENDS_EARLY not in [w["code"] for w in warnings]


@needs_ffmpeg
@pytest.mark.parametrize("share", [0.02, 0.5, 0.9])
@pytest.mark.parametrize("name", ["front.mp4", "ok.mkv"])
def test_a_copy_that_broke_off_is_not_a_whole_match(match_files, name, share):
    """The header of both still promises two minutes. Before, the video was accepted and every run of it failed."""
    found = prober(match_files).probe({"s3_key": cut(match_files, name, share)})
    assert abs(found["duration_ms"] - 120_000) < 300
    assert decide(found, 1000, SMALL)[:2] == (False, RejectCode.INCOMPLETE)


@needs_ffmpeg
@pytest.mark.parametrize("pattern", ["1", "85"])
@pytest.mark.parametrize("name", FORMATS)
def test_the_end_does_not_depend_on_what_was_in_the_memory_before(match_files, monkeypatch, name, pattern):
    """ffprobe 7.1 uses memory it has not set when an interval has no end. glibc fills new memory with this pattern, and then it
    found nothing at the end of any whole video: a good match would have been rejected, from time to time."""
    monkeypatch.setenv("MALLOC_PERTURB_", pattern)
    monkeypatch.setattr(process, "INHERITED", (*process.INHERITED, "MALLOC_PERTURB_"))
    assert abs(prober(match_files).probe({"s3_key": name})["end_ms"] - 119_960) < 300


@needs_ffmpeg
@pytest.mark.parametrize("name, args", [
    ("long.mp4", []), ("parts.mp4", ["-movflags", "frag_keyframe+empty_moov"]), ("long.mkv", []), ("long.ts", []), ("long.avi", [])])
def test_the_end_of_a_long_video_is_not_where_the_look_at_it_began(site, name, args):
    """Longer than any limit of the interval: a jump that lands too early must not make the video end there."""
    make(site.root / name, "-f", "lavfi", "-i", "color=gray:size=160x120:rate=1", "-t", "1500", "-c:v", "libx264",
         "-preset", "ultrafast", "-g", "2", "-pix_fmt", "yuv420p", *args)
    found = prober(site).probe({"s3_key": name})
    assert abs(found["duration_ms"] - 1_500_000) < 2000 and abs(found["end_ms"] - 1_499_000) < 2000, found


def test_the_interval_is_named_by_its_times_and_not_by_a_length(monkeypatch):
    """A length would be counted from the first packet after the jump, and nobody knows where that is."""
    asked = []
    monkeypatch.setattr(validate, "run_child", lambda cmd, *, check, on_line: asked.append(cmd[cmd.index("-read_intervals") + 1]))
    prober(SimpleNamespace(url=None))._last_picture_ms("http://store/v", 5_400_000, 1.4)
    assert asked == ["5292.400%6001.400"]


@pytest.mark.parametrize("last, start_s, ms", [("64.960000", 0.0, 64_960), ("66.360000", 1.4, 64_960), ("0.040000", 0.0, 40)])
def test_the_end_does_not_lose_a_millisecond(monkeypatch, last, start_s, ms):
    """64.96 * 1000 is 64959.99...: cut to a whole number, the time line of the match was one picture shorter."""
    monkeypatch.setattr(validate, "run_child", lambda cmd, *, check, on_line: on_line(f"{last},{last}"))
    assert prober(SimpleNamespace(url=None))._last_picture_ms("http://store/v", 65_000, start_s) == ms


@needs_ffmpeg
def test_two_attempts_find_the_same_end_of_a_copy_that_broke_off(tmp_path, match_files):
    name, seen = cut(match_files, "front.mp4", 0.5), []
    for i in range(2):
        with pytest.raises(UnusableVideo) as e:
            FfmpegProxy(match_files.url).execute(context(tmp_path / str(i), name, duration_ms=120_000, fps=25.0))
        seen.append(e.value)
    assert seen[1].confirms(seen[0].finding()) and 30_000 < seen[0].ends_at_ms < 90_000


def test_only_the_same_finding_twice_speaks_against_the_file():
    def end(ms):
        return UnusableVideo("", RejectCode.INCOMPLETE, ms)

    unreadable = UnusableVideo("", RejectCode.UNREADABLE)
    assert end(5000).confirms(end(5400).finding()) and unreadable.confirms(unreadable.finding())
    assert not end(5000).confirms(end(9000).finding()) and not end(5000).confirms(unreadable.finding())
    assert not unreadable.confirms(end(5000).finding()) and not unreadable.confirms(None)


@pytest.mark.parametrize("message, code, file", [
    ("[in#0 @ 0x5] Error opening input: Invalid data found when processing input", 183, True), ("", -9, False),
    ("[tls @ 0x5] unexpected eof while reading", 1, False), ("Cannot allocate memory", 1, False),
    ("out.mp4: No space left on device", 1, False), ("Server returned 403 Forbidden (access denied)", 1, False),
])
def test_only_an_error_about_the_data_blames_the_file(message, code, file):
    assert validate.blames_the_file(process.ProcessFailed(message, code)) is file


@pytest.mark.parametrize("message, outcome", [
    ("[tls @ 0x5] unexpected eof while reading", ProbeUnavailable), ("Server returned 403 Forbidden", ProbeUnavailable),
    ("Server returned 4XX Client Error, but not one of 40{0,1,3,4}", ProbeStopped),  # counted: it may be so every time
    ("Cannot allocate memory", ProbeStopped), ("v: Invalid data found when processing input", Unreadable)])
def test_an_error_of_the_storage_is_not_taken_for_an_unreadable_file(monkeypatch, message, outcome):
    def broken(cmd, **kw):
        raise process.ProcessFailed(message, 1)

    monkeypatch.setattr(validate, "run_child", broken)
    with pytest.raises(outcome):
        prober(SimpleNamespace(url=lambda key, ttl: "http://store/v")).probe({"s3_key": "v"})


@pytest.mark.parametrize("message, file", [
    ("[aost#0:0 @ 0x5] Unknown encoder 'libx264'\nError opening output files: Encoder not found", False),
    ("Error opening output /work/proxy.mp4: Permission denied", False),
    # pictures that cannot be decoded are passed over, this is not why ffmpeg gave up
    ("Error submitting packet to decoder: Invalid data found when processing input\nResource temporarily unavailable", False),
    ("Stream map '' matches no streams.", True)])
def test_a_fault_of_the_worker_does_not_reject_the_videos(tmp_path, message, file):
    """It fails the same way for every video, so two attempts that agree prove nothing."""
    ctx = context(tmp_path, "v.mp4", duration_ms=5000, fps=25.0)

    def broken(*a, **kw):
        raise process.ProcessFailed(message, 1)

    ctx.run_process = broken
    with pytest.raises(UnusableVideo if file else process.ProcessFailed):
        FfmpegProxy(lambda key, ttl: "http://store/v").execute(ctx)


@needs_ffmpeg
def test_a_file_with_noise_instead_of_pictures_cannot_be_converted(tmp_path, match_files):
    data = bytearray((match_files.root / "front.mp4").read_bytes())
    start = data.find(b"mdat") + 8
    data[start:] = random.Random(1).randbytes(len(data) - start)
    (match_files.root / "noise.mp4").write_bytes(data)
    with pytest.raises(UnusableVideo) as e:
        FfmpegProxy(match_files.url).execute(context(tmp_path, "noise.mp4", duration_ms=120_000, fps=25.0))
    assert e.value.reject_code == RejectCode.UNREADABLE


@needs_ffmpeg
def test_a_copy_without_its_index_cannot_be_read(match_files):
    with pytest.raises(Unreadable):
        prober(match_files).probe({"s3_key": cut(match_files, "back.mp4", 0.9)})


@needs_ffmpeg
def test_an_end_that_is_not_reached_in_time_is_left_to_the_next_stage(match_files, monkeypatch):
    real = FfprobeProber._ffprobe

    def slow(self, url, *args, **kw):
        if "-read_intervals" in args:
            raise ProbeStopped("ffprobe did not finish in 60 s")
        return real(self, url, *args, **kw)

    monkeypatch.setattr(FfprobeProber, "_ffprobe", slow)
    found = prober(match_files).probe({"s3_key": "front.mp4"})
    assert found["end_ms"] is None and decide(found, 1000, SMALL)[0]


@pytest.mark.parametrize("ends, outcome", [([119_000], 119_000), ([40_000, 40_000], 40_000), ([40_000, 119_000], 119_000),
                                           ([40_000, 60_000], "again"), ([0, 0], 0), ([None], None)])
def test_an_early_end_counts_only_when_it_is_seen_twice(monkeypatch, ends, outcome):
    """ffprobe calls a connection that breaks off the end of the file and reports success."""
    left = list(ends)
    monkeypatch.setattr(FfprobeProber, "_last_picture_ms", lambda self, *a: left.pop(0))
    p = prober(SimpleNamespace(url=None))
    if outcome == "again":
        with pytest.raises(ProbeUnavailable):
            p._end_ms("k", "http://store/k", 120_000, 0.0)
    else:
        assert p._end_ms("k", "http://store/k", 120_000, 0.0) == outcome
    assert left == []


@needs_ffmpeg
def test_a_video_that_loses_its_last_seconds_gets_its_real_length(tmp_path, match_files, monkeypatch):
    """Here the check of the upload did not see the end, so the stage finds it."""
    monkeypatch.setattr("af_pipeline.stages.proxy.missing_ms_allowed", lambda expected: 40_000)
    monkeypatch.setattr("af_pipeline.stages.proxy.command", lambda src, out, fps: [
        *command(src, out, fps)[:-1], "-t", "100", command(src, out, fps)[-1]])
    result = FfmpegProxy(match_files.url).execute(context(tmp_path, "front.mp4", duration_ms=120_000, fps=25.0))
    timebase = json.loads(result.files["timebase.json"])
    assert abs(timebase["duration_ms"] - 100_000) < 200 and timebase["n_frames"] == timebase["duration_ms"] // 100
    (warning,) = result.warnings
    assert warning["code"] == WarningCode.ENDS_EARLY and abs(warning["params"]["missing_ms"] - 20_000) < 200
    assert result.gate == Gate.WARNING

"""The 720p video with a real ffmpeg. Skipped where ffmpeg is not installed; CI runs this file inside the image."""

import http.server
import json
import shutil
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from af_common.hashing import canonical_json
from af_common.settings import Settings
from af_contracts import STAGES
from af_pipeline import validate
from af_pipeline.process import ProcessFailed
from af_pipeline.runtime import real_stages
from af_pipeline.stages import registry
from af_pipeline.stages.base import Fenced, PermanentStageError, StageContext, StageInput
from af_pipeline.stages.proxy import FfmpegProxy, command
from af_pipeline.store import LocalStore
from af_pipeline.validate import FfprobeProber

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
    """A small file server that understands Range, like the storage. ``cut`` files break off in the middle."""
    root = tmp_path_factory.mktemp("site")

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            data = (root / self.path.strip("/").split("?")[0]).read_bytes()
            start = int((self.headers.get("Range") or "bytes=0-")[6:].split("-")[0])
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
    with pytest.raises(RuntimeError, match="ends at"):
        FfmpegProxy(site.url).execute(context(tmp_path, "short.mp4", duration_ms=60_000, fps=25.0))


@needs_ffmpeg
def test_a_playlist_is_refused_and_the_signed_address_is_not_in_the_error(tmp_path, site):
    (site.root / "list.mp4").write_text("#EXTM3U\n#EXTINF:5,\nhttp://127.0.0.1:9/internal\n#EXT-X-ENDLIST\n")
    with pytest.raises(ProcessFailed) as e:
        FfmpegProxy(site.url).execute(context(tmp_path, "list.mp4", duration_ms=5000, fps=25.0))
    assert "s3cr3t" not in str(e.value)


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
    monkeypatch.setattr(validate, "run_child", lambda cmd, *, check, on_line: [on_line(x) for x in answer.splitlines()])
    s3 = SimpleNamespace(head=lambda key: {"size": 1}, presign_get=lambda key, ttl: "http://store/v")
    assert FfprobeProber(s3).probe({"s3_key": "v"})["height"] == 1080
    cmd = command("http://store/v", Path("out.mp4"), 25.0)
    assert cmd[cmd.index("-map") + 1] == "0:V:0"  # V: without cover images

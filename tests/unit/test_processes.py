"""Entry points of the worker and the scheduler: they must import, be wired correctly and survive a full cycle."""

import http.server
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

import pytest

from af_common.settings import Settings
from af_pipeline import metrics, scheduler


def test_celery_app_limits_and_logging():
    from celery import signals

    from af_pipeline import celery_app

    s = Settings()
    conf = celery_app.app.conf
    assert conf.task_time_limit > s.stage_timeout_seconds
    assert conf.broker_transport_options["visibility_timeout"] > conf.task_time_limit
    assert conf.worker_hijack_root_logger is False and signals.setup_logging.receivers
    assert {"af.run_stage", "af.validate_video"} <= set(celery_app.app.tasks)


def test_celery_limits_follow_the_longest_stage_and_keep_their_order():
    from af_common.settings import get_settings
    from af_pipeline import celery_app

    conf = celery_app.app.conf
    longest = get_settings().longest_stage_timeout
    assert conf.task_soft_time_limit > longest  # the limit of every stage is at most this
    assert conf.task_time_limit > conf.task_soft_time_limit
    assert conf.broker_transport_options["visibility_timeout"] > conf.task_time_limit


def test_outbox_waits_for_the_longest_stage_before_its_second_look(monkeypatch):
    """A worker of a deleted match may write files until its stage is over: the second look follows the limit."""
    from af_pipeline import outbox

    monkeypatch.setattr(outbox, "get_settings", lambda: Settings(stage_timeouts={"detect": 20_000}))
    assert outbox.second_look_seconds() == 20_000 + 3600


@pytest.mark.parametrize("probe,cls", [("mock", "MockProber"), ("ffprobe", "FfprobeProber")])
def test_the_prober_is_chosen_by_its_own_setting(monkeypatch, probe, cls):
    from af_pipeline import celery_app

    rt = type("Rt", (), {"settings": Settings(video_probe=probe), "db": None, "s3": None})()
    seen = []
    monkeypatch.setattr(celery_app, "runtime", lambda: rt)
    monkeypatch.setattr(celery_app, "validate_asset", lambda db, s, prober, aid: seen.append(type(prober).__name__))
    celery_app.validate_video("x")
    assert seen == [cls]


def test_scheduler_main_runs_and_stops(monkeypatch):
    from af_pipeline import celery_app

    ran, stop = [], threading.Event()
    rt = type("Rt", (), {"settings": Settings(pipeline_metrics_port=0)})()
    monkeypatch.setattr(celery_app, "runtime", lambda: rt)

    def jobs(rt_, enqueue_stage, enqueue_validation, interval, progress):
        return [scheduler.Job("one", 0, lambda: (ran.append(1), stop.set() if len(ran) > 2 else None))]

    monkeypatch.setattr(scheduler, "build_jobs", jobs)
    monkeypatch.setattr(scheduler, "cleanup_jobs", lambda rt_: [])
    t = threading.Thread(target=scheduler.main, args=(0.01, stop))
    t.start()
    t.join(5)
    assert not t.is_alive() and len(ran) == 3


def get(url):
    try:
        with urllib.request.urlopen(url, timeout=5) as r:  # a fixed local address
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def test_health_of_the_scheduler_comes_from_its_loop():
    """The thread that serves /metrics answers even when the loop hangs, so it cannot be the health check."""
    now, release = [0.0], threading.Event()
    loop = scheduler.Loop([scheduler.Job("x", 0, lambda: 1 / 0)], clock=lambda: now[0])
    cleanup = threading.Thread(target=release.wait, daemon=True)
    cleanup.start()
    server = metrics.make_server(0, lambda: scheduler.health(loop, cleanup), host="127.0.0.1")
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        loop.step()
        code, body = get(base + "/healthz")
        assert code == 200 and json.loads(body)["failing_jobs"] == ["x"]  # it is tried again, a restart would not help
        now[0] += scheduler.STALLED_SECONDS  # the loop stands still
        assert get(base + "/healthz")[0] == 503
        code, body = get(base + "/metrics")
        assert code == 200 and "af_scheduler_ticks_total" in body
        assert get(base + "/other")[0] == 404
        loop.step()
        assert get(base + "/healthz")[0] == 200
        release.set()
        cleanup.join(5)
        code, body = get(base + "/healthz")
        assert code == 503 and json.loads(body)["cleanup_alive"] is False
    finally:
        server.shutdown()
        server.server_close()


def test_a_slow_removal_of_files_does_not_stop_the_main_loop(monkeypatch):
    from af_pipeline import celery_app

    ran, hanging, release, stop = [], threading.Event(), threading.Event(), threading.Event()
    rt = type("Rt", (), {"settings": Settings(pipeline_metrics_port=0)})()
    monkeypatch.setattr(celery_app, "runtime", lambda: rt)
    monkeypatch.setattr(scheduler, "cleanup_jobs", lambda rt_: [
        scheduler.Job("files", 0, lambda: (hanging.set(), release.wait(20)))])
    monkeypatch.setattr(scheduler, "build_jobs", lambda *a: [
        scheduler.Job("dispatch", 0, lambda: hanging.wait(5) and (ran.append(1), stop.set() if len(ran) > 2 else None))])
    t = threading.Thread(target=scheduler.main, args=(0.01, stop))
    t.start()
    assert stop.wait(5) and hanging.is_set() and len(ran) >= 3
    release.set()
    t.join(5)
    assert not t.is_alive()


class FakeS3:
    def __init__(self, head, url="http://127.0.0.1:9/none"):
        self._head, self._url = head, url

    def head(self, key):
        if isinstance(self._head, Exception):
            raise self._head
        return self._head

    def presign_get(self, key, ttl):
        return self._url


def ffprobe_says(monkeypatch, stderr, code="exit 1"):
    """Instead of ffprobe a shell that writes this to stderr and ends so. Returns the list of the commands that were asked for."""
    from af_pipeline import validate

    seen, real = [], validate.run_child

    def run(cmd, **kw):
        seen.append(cmd)
        return real(["sh", "-c", f'printf "%s\\n" "$1" >&2; {code}', "sh", stderr], **kw)

    monkeypatch.setattr(validate, "run_child", run)
    return seen


def test_ffprobe_network_problem_is_not_the_fault_of_the_file(monkeypatch):
    from botocore.exceptions import EndpointConnectionError

    from af_pipeline.validate import FfprobeProber, ProbeUnavailable, Unreadable

    ffprobe_says(monkeypatch, "[tcp @ 0x5] Connection to tcp://127.0.0.1:9 failed: Connection refused")
    with pytest.raises(ProbeUnavailable, match="does not answer"):
        FfprobeProber(FakeS3(EndpointConnectionError(endpoint_url="http://minio"))).probe({"s3_key": "k"})
    with pytest.raises(ProbeUnavailable, match="could not download"):
        FfprobeProber(FakeS3({"size": 1})).probe({"s3_key": "k"})
    with pytest.raises(Unreadable, match="missing in the storage"):
        FfprobeProber(FakeS3(None)).probe({"s3_key": "k"})


@pytest.mark.skipif(shutil.which("ffprobe") is None, reason="ffprobe is not installed here; it is part of the image")
def test_messages_of_the_real_ffprobe_are_understood():
    from af_pipeline.validate import FfprobeProber, ProbeUnavailable

    with pytest.raises(ProbeUnavailable, match="could not download"):
        FfprobeProber(FakeS3({"size": 1})).probe({"s3_key": "k"})


def test_a_storage_that_goes_silent_does_not_hold_ffmpeg(monkeypatch):
    """Seen on the real stack: MinIO was stopped while ffmpeg was reading, the connection stayed open, and the stage waited for
    the next byte until its limit of two hours. Checked on the arguments, because this machine may have no ffmpeg."""
    from pathlib import Path

    from af_pipeline.stages.proxy import command
    from af_pipeline.validate import FfprobeProber

    seen = ffprobe_says(monkeypatch, "[in#0 @ 0x1] Error opening input: Connection timed out")
    with pytest.raises(Exception, match="could not download"):  # the network, not the file
        FfprobeProber(FakeS3({"size": 1})).probe({"s3_key": "k"})
    ffmpeg = command("http://store/v", Path("out.mp4"), 25.0)
    for cmd, address in ((ffmpeg, ffmpeg.index("-i")), (seen[0], len(seen[0]) - 1)):
        at = cmd.index("-rw_timeout")
        assert at < address  # an option of the input
        assert 5e6 <= int(cmd[at + 1]) <= FfprobeProber(FakeS3({})).timeout * 1e6 / 2  # reported before the check itself is stopped


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed here; it is part of the image")
def test_ffmpeg_goes_on_when_a_silent_storage_answers_again(tmp_path):
    from af_pipeline.stages.proxy import command

    source = tmp_path / "in.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25", "-t", "20", "-c:v", "libx264",
                    "-preset", "ultrafast", "-crf", "10", str(source)], check=True)
    data, asked, stop = source.read_bytes(), [], threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            start = int(self.headers.get("Range", "bytes=0-").removeprefix("bytes=").split("-")[0])
            asked.append(start)
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
            self.send_header("Content-Length", str(len(data) - start))
            self.end_headers()
            if len(asked) == 1:  # half of the file, then nothing, and the connection stays open
                self.wfile.write(data[:len(data) // 2])
                stop.wait(30)
            else:
                self.wfile.write(data[start:])

        def log_message(self, *a):
            pass

    store = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=store.serve_forever, daemon=True).start()
    cmd = command(f"http://127.0.0.1:{store.server_address[1]}/v", tmp_path / "out.mp4", 25.0)
    cmd[cmd.index("-rw_timeout") + 1] = "1000000"
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
    finally:
        stop.set()
        store.shutdown()
        store.server_close()
    assert done.returncode == 0, done.stderr
    reached = [int(line.split("=")[1]) for line in done.stdout.splitlines() if line.startswith("out_time_us=") and line[12:].isdigit()]
    assert len(asked) > 1 and reached[-1] >= 19_000_000  # the whole video and not only the half that came at first


def test_a_missing_ffprobe_is_not_the_fault_of_the_file(tmp_path, monkeypatch):
    """The program is started by setpriv where there is one, and then it is setpriv that does not find it."""
    from af_pipeline.process import run_child
    from af_pipeline.validate import FfprobeProber, ProbeUnavailable

    with pytest.raises(FileNotFoundError):
        run_child(["a-program-that-is-not-installed"], check=lambda: None)
    if setpriv := shutil.which("setpriv"):
        (tmp_path / "setpriv").symlink_to(setpriv)
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(ProbeUnavailable, match="did not start"):
        FfprobeProber(FakeS3({"size": 1})).probe({"s3_key": "k"})


def test_ffprobe_opens_only_real_containers(monkeypatch):
    """Checked on the arguments, because this machine may have no ffprobe."""
    from af_pipeline.validate import FfprobeProber, Unreadable

    seen = ffprobe_says(monkeypatch, "[in#0 @ 0x1] Format not on whitelist 'mov,matroska,mpegts,avi'")
    with pytest.raises(Unreadable, match="cannot read the file"):  # a bad file, not a reason to try again
        FfprobeProber(FakeS3({"size": 1})).probe({"s3_key": "k"})
    formats = seen[0][seen[0].index("-format_whitelist") + 1].split(",")
    assert not {"hls", "dash", "concat", "applehttp", "image2", "sdp"} & set(formats)
    assert seen[0].index("-format_whitelist") < len(seen[0]) - 1 and seen[0][-1].startswith("http://")


@pytest.mark.skipif(shutil.which("ffprobe") is None, reason="ffprobe is not installed here; it is part of the image")
@pytest.mark.parametrize("content_type", ["video/mp4", "application/vnd.apple.mpegurl", "application/dash+xml"])
@pytest.mark.parametrize("body", [
    "#EXTM3U\n#EXT-X-TARGETDURATION:10\n#EXTINF:10,\n{inner}/a.ts\n#EXT-X-ENDLIST\n",
    "ffconcat version 1.0\nfile {inner}/a.ts\n",
    '<?xml version="1.0"?><MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT9S">'
    '<Period><AdaptationSet mimeType="video/mp4"><Representation id="1" bandwidth="1"><BaseURL>{inner}/a.mp4</BaseURL>'
    "</Representation></AdaptationSet></Period></MPD>",
], ids=["hls", "concat", "dash"])
def test_an_uploaded_playlist_cannot_reach_the_internal_network(content_type, body):
    from af_pipeline.validate import FfprobeProber, Unreadable

    inner_hits = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            data = b"internal" if self.server is inner else body.format(inner=address(inner)).encode()
            if self.server is inner:
                inner_hits.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_HEAD = do_GET

        def log_message(self, *a):
            pass

    def address(server):
        return f"http://127.0.0.1:{server.server_address[1]}"

    inner, store = (http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) for _ in range(2))
    for srv in (inner, store):
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        with pytest.raises(Unreadable, match="cannot read the file"):
            FfprobeProber(FakeS3({"size": 1}, address(store) + "/matches/m/video/u.bin?X-Amz-Signature=x"),
                          timeout=20).probe({"s3_key": "k"})
    finally:
        for srv in (inner, store):
            srv.shutdown()
            srv.server_close()
    assert inner_hits == []


def test_a_child_gets_none_of_the_secrets_of_the_worker(monkeypatch):
    from af_pipeline.process import run_child

    monkeypatch.setenv("AF_S3_SECRET_KEY", "not-for-children")
    seen: list[str] = []
    run_child([sys.executable, "-c", "import os; print(sorted(os.environ))"], check=lambda: None, on_line=seen.append)
    assert "AF_S3_SECRET_KEY" not in seen[0] and "'PATH'" in seen[0]


def test_on_line_gets_the_output_and_a_failure_says_what_stderr_said():
    from af_pipeline.process import ProcessFailed, run_child

    lines: list[str] = []
    with pytest.raises(ProcessFailed, match="code 3: the disk is full"):
        run_child([sys.executable, "-c", "import sys; print('step 1'); print('the disk is full', file=sys.stderr);"
                   " sys.exit(3)"], check=lambda: None, on_line=lines.append)
    assert lines == ["step 1"]


def _alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(") ", 1)[1][0] != "Z"  # a zombie is gone for practical purposes
    except FileNotFoundError:
        return False


def test_cancel_kills_the_whole_group_not_only_the_child():
    """A child of the child (ffmpeg under a wrapper, a model worker) must not stay behind after a cancel."""
    from af_pipeline.process import run_child
    from af_pipeline.stages.base import Fenced

    pids: list[int] = []

    def check() -> None:
        if pids:
            raise Fenced("the attempt is no longer current")

    script = ("import subprocess, sys, time\n"
              "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
              "print(p.pid, flush=True)\n"
              "time.sleep(60)\n")
    with pytest.raises(Fenced):
        run_child([sys.executable, "-c", script], check=check, on_line=lambda line: pids.append(int(line)))
    assert pids and not _alive(pids[0])


def test_ffprobe_gets_none_of_the_secrets_of_the_worker(monkeypatch, tmp_path):
    """The uploaded file is untrusted and ffprobe reads it: it must not be able to read the keys of the worker."""
    from af_pipeline.validate import FfprobeProber, Unreadable

    monkeypatch.setenv("AF_S3_SECRET_KEY", "not-for-ffprobe")
    seen = tmp_path / "env"  # not the text of the error: that is cut, and secrets in it are masked
    ffprobe_says(monkeypatch, "", code=f"env > '{seen}'; exit 1")
    with pytest.raises(Unreadable):
        FfprobeProber(FakeS3({"size": 1})).probe({"s3_key": "k"})
    text = seen.read_text()
    assert "PATH=" in text and "AF_S3_SECRET_KEY" not in text and "not-for-ffprobe" not in text


@pytest.mark.parametrize("stderr, code", [("", "kill -9 $$"), ("Cannot allocate memory", "exit 1"), ("", "sleep 30")],
                         ids=["killed", "no memory", "too slow"])
def test_a_check_that_was_stopped_says_nothing_about_the_file(monkeypatch, stderr, code):
    """Before, a check killed by the system for its memory rejected a good video for ever."""
    from af_pipeline.validate import FfprobeProber, ProbeStopped

    ffprobe_says(monkeypatch, stderr, code)
    start = time.monotonic()
    with pytest.raises(ProbeStopped):
        FfprobeProber(FakeS3({"size": 1}), timeout=1).probe({"s3_key": "k"})
    assert time.monotonic() - start < 10


@pytest.mark.parametrize("stderr", ["HTTP error 503 Service Unavailable", "Server returned 403 Forbidden (access denied)"])
def test_a_storage_that_refuses_is_not_the_fault_of_the_file(monkeypatch, stderr):
    from af_pipeline.validate import FfprobeProber, ProbeUnavailable

    ffprobe_says(monkeypatch, stderr)
    with pytest.raises(ProbeUnavailable):
        FfprobeProber(FakeS3({"size": 1})).probe({"s3_key": "k"})


@pytest.mark.skipif(shutil.which("setpriv") is None, reason="setpriv is a part of the image")
def test_a_child_dies_with_a_worker_that_is_killed(tmp_path):
    """Out of memory or the hard limit of Celery: the worker gets SIGKILL and cannot stop its ffmpeg."""
    import signal
    import sys
    import time

    pid_file = tmp_path / "pid"
    code = ("import sys\nfrom af_pipeline.process import run_child\n"
            "run_child(['sh', '-c', 'echo $$ > ' + sys.argv[1] + '; exec sleep 60'], check=lambda: None)")
    worker = subprocess.Popen([sys.executable, "-c", code, str(pid_file)])
    for _ in range(100):
        if pid_file.exists() and pid_file.read_text().strip():
            break
        time.sleep(0.1)
    child = int(pid_file.read_text())
    assert _alive(child)
    worker.send_signal(signal.SIGKILL)
    worker.wait(5)
    for _ in range(50):
        if not _alive(child):
            return
        time.sleep(0.1)
    raise AssertionError("the child outlived its worker")


def test_a_message_carries_the_limits_of_its_stage(monkeypatch):
    from af_pipeline import celery_app, watchdog

    sent = {}
    monkeypatch.setattr(celery_app.app, "send_task", lambda name, **kw: sent.update(kw))
    celery_app.enqueue_stage("id", "gpu", 90.5)
    assert (sent["queue"], sent["soft_time_limit"], sent["time_limit"]) == ("gpu", 91 + 60, 91 + 120)
    # the process is gone before the watchdog gives its stage to another one
    assert celery_app.HARD_GRACE_SECONDS < watchdog.HANG_GRACE_SECONDS + Settings().heartbeat_timeout_seconds


@pytest.mark.parametrize("video,container,ms", [
    ({"duration": "5.0"}, {"duration": "10.0"}, 5000),  # the sound goes on after the picture
    ({"tags": {"DURATION": "01:30:05.250000000"}}, {"duration": "9999"}, 5405250),  # matroska
    ({}, {"duration": "7.5"}, 7500),
    ({"tags": {"DURATION": "strange"}}, {}, 0),
])
def test_the_length_of_a_match_is_the_length_of_its_picture(video, container, ms):
    from af_pipeline.validate import video_length_ms

    assert video_length_ms(video, container) == ms


@pytest.mark.skipif(os.name != "posix", reason="the workers run on Linux")
def test_the_directory_of_a_killed_worker_is_removed_and_the_one_of_a_live_worker_is_not(tmp_path, monkeypatch):
    from af_pipeline.stages.base import StageContext

    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    gone = subprocess.Popen(["true"])
    gone.wait()
    alive = subprocess.Popen(["sleep", "30"])
    try:
        for pid in (gone.pid, alive.pid):
            (tmp_path / f"af-stage-{pid}-proxy-x").mkdir()
            (tmp_path / f"af-stage-{pid}-proxy-x" / "proxy.mp4").write_bytes(b"video")
        (tmp_path / "somebody-elses").mkdir()
        ctx = StageContext(db=None, store=None, settings=Settings(), run={"id": "r"}, match={"id": "m", "sport": "football"},
                           assets=[], config={}, stage="proxy", attempt=1, stage_run_id="s", deps={}, cancel=threading.Event())
        mine = ctx.workdir
        assert {p.name for p in tmp_path.iterdir()} == {mine.name, f"af-stage-{alive.pid}-proxy-x", "somebody-elses"}
        ctx.cleanup()
        assert not mine.exists()
    finally:
        alive.kill()
        alive.wait()

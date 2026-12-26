"""Entry points of the worker and the scheduler: they must import, be wired correctly and survive a full cycle."""

import shutil
import subprocess
import threading

import pytest

from af_common.settings import Settings
from af_pipeline import scheduler


def test_celery_app_limits_and_logging():
    from celery import signals

    from af_pipeline import celery_app

    s = Settings()
    conf = celery_app.app.conf
    assert conf.task_time_limit > s.stage_timeout_seconds
    assert conf.broker_transport_options["visibility_timeout"] > conf.task_time_limit
    assert conf.worker_hijack_root_logger is False and signals.setup_logging.receivers
    assert {"af.run_stage", "af.validate_video"} <= set(celery_app.app.tasks)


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

    def jobs(rt_, enqueue_stage, enqueue_validation, interval):
        return [scheduler.Job("one", 0, lambda: (ran.append(1), stop.set() if len(ran) > 2 else None))]

    monkeypatch.setattr(scheduler, "build_jobs", jobs)
    t = threading.Thread(target=scheduler.main, args=(0.01, stop))
    t.start()
    t.join(5)
    assert not t.is_alive() and len(ran) == 3


class FakeS3:
    def __init__(self, head):
        self._head = head

    def head(self, key):
        if isinstance(self._head, Exception):
            raise self._head
        return self._head

    def presign_get(self, key, ttl):
        return "http://127.0.0.1:9/none"


def test_ffprobe_network_problem_is_not_the_fault_of_the_file(monkeypatch):
    from botocore.exceptions import EndpointConnectionError

    from af_pipeline.validate import FfprobeProber, ProbeUnavailable

    refused = subprocess.CompletedProcess([], 1, "", "[tcp @ 0x5] Connection to tcp://127.0.0.1:9 failed: Connection refused\n")
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: refused)

    with pytest.raises(ProbeUnavailable, match="does not answer"):
        FfprobeProber(FakeS3(EndpointConnectionError(endpoint_url="http://minio"))).probe({"s3_key": "k"})
    with pytest.raises(ProbeUnavailable, match="could not download"):
        FfprobeProber(FakeS3({"size": 1})).probe({"s3_key": "k"})
    with pytest.raises(ValueError, match="missing in the storage"):
        FfprobeProber(FakeS3(None)).probe({"s3_key": "k"})


@pytest.mark.skipif(shutil.which("ffprobe") is None, reason="ffprobe is not installed here; it is part of the image")
def test_messages_of_the_real_ffprobe_are_understood():
    from af_pipeline.validate import FfprobeProber, ProbeUnavailable

    with pytest.raises(ProbeUnavailable, match="could not download"):
        FfprobeProber(FakeS3({"size": 1})).probe({"s3_key": "k"})

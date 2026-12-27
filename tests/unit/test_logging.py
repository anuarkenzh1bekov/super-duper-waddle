"""Every record must say what went wrong, where and why, and must never leak a secret."""

import io
import json
import logging
import subprocess
import threading

import psycopg
import pytest

from af_common.jsonlog import JsonFormatter, TextFormatter, log_context, redact, setup_logging


def capture(formatter):
    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    handler.setFormatter(formatter)
    log = logging.getLogger("t.logging")
    log.handlers[:], log.propagate = [handler], False
    log.setLevel("DEBUG")
    return log, buf


def boom():
    try:
        {}["missing"]
    except KeyError as e:
        raise RuntimeError("could not read the probe result") from e


def log_failure(log, **extra):
    try:
        boom()
    except RuntimeError:
        log.exception("stage failed", extra=extra)


def test_json_error_has_type_message_place_cause_and_trace():
    log, buf = capture(JsonFormatter())
    log_failure(log, stage="probe")
    rec = json.loads(buf.getvalue())
    err = rec["error"]
    assert (rec["msg"], rec["stage"], rec["level"]) == ("stage failed", "probe", "ERROR")
    assert (err["type"], err["message"]) == ("RuntimeError", "could not read the probe result")
    assert "test_logging.py:" in err["where"] and err["where"].endswith("in boom")
    assert err["causes"] == ["KeyError: 'missing'"]
    assert any("in log_failure" in line for line in err["trace"])


def test_text_error_is_readable_line_by_line():
    log, buf = capture(TextFormatter())
    log_failure(log, stage="probe")
    lines = buf.getvalue().splitlines()
    assert "ERROR" in lines[0] and "stage failed" in lines[0] and "stage=probe" in lines[0]
    assert "what:  RuntimeError: could not read the probe result" in buf.getvalue()
    assert "where: " in buf.getvalue() and "cause: KeyError: 'missing'" in buf.getvalue()
    assert buf.getvalue().count("Traceback (most recent call last)") == 0


def test_library_frames_are_collapsed_but_counted():
    log, buf = capture(JsonFormatter())
    try:
        json.loads("{broken")
    except ValueError:
        log.exception("bad json")
    err = json.loads(buf.getvalue())["error"]
    assert "test_logging.py" in err["where"]  # the place in our code, not inside the json module
    assert any("library frames" in line for line in err["trace"])


def test_known_failures_come_with_a_hint():
    log, buf = capture(JsonFormatter())
    try:
        raise psycopg.OperationalError("connection refused")
    except psycopg.Error:
        log.exception("db")
    assert "Postgres" in json.loads(buf.getvalue())["error"]["hint"]


@pytest.mark.parametrize("raw,secret", [
    ("GET /v1/shared/AbC-123_secret HTTP/1.1", "AbC-123_secret"),
    ("http://m/b?X-Amz-Credential=KEY%2F2026&X-Amz-Signature=deadbeef", "deadbeef"),
    ("http://m/b?X-Amz-Credential=KEY%2F2026&X-Amz-Signature=deadbeef", "KEY%2F2026"),
    ("connect postgresql://api_rw:hunter2@db/af failed", "hunter2"),
    ("cannot connect to redis://:hunter3@redis:6379/0", "hunter3"),
    ("host=db password=hunter2 user=x", "hunter2"),
    ("Authorization: Bearer abc.def-ghi", "abc.def-ghi"),
    ("key sk-ant-api03-abcDEF_123 rejected", "abcDEF_123"),
])
def test_secrets_are_removed_from_messages(raw, secret):
    assert secret not in redact(raw)


def test_secrets_are_removed_from_exceptions_and_fields():
    log, buf = capture(JsonFormatter())
    try:
        raise subprocess.CalledProcessError(1, ["ffprobe", "http://m/x?X-Amz-Signature=deadbeef"])
    except subprocess.CalledProcessError:
        log.exception("probe failed", extra={"api_key": "k-1", "x-service-token": "k-2", "url": "http://a:pw9@h/"})
    out = buf.getvalue()
    assert "deadbeef" not in out and "k-1" not in out and "k-2" not in out and "pw9" not in out


def test_context_fields_are_added_and_removed():
    log, buf = capture(JsonFormatter())
    with log_context(run_id="r1", stage="detect", match_id=None):
        log.info("inside")
    log.info("outside")
    first, second = map(json.loads, buf.getvalue().splitlines())
    assert (first["run_id"], first["stage"]) == ("r1", "detect") and "match_id" not in first
    assert "run_id" not in second


def test_setup_replaces_uvicorn_handlers_and_logs_thread_crashes(capsys):
    root, uv, access = logging.getLogger(), logging.getLogger("uvicorn"), logging.getLogger("uvicorn.access")
    saved = (root.handlers[:], root.level, threading.excepthook)
    uv.handlers[:], uv.propagate = [logging.StreamHandler()], False
    try:
        setup_logging(fmt="json")
        assert uv.handlers == [] and uv.propagate
        assert access.disabled  # the api writes its own access line, without tokens in the path
        t = threading.Thread(target=boom, name="hb")
        t.start()
        t.join()
        rec = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert rec["error"]["type"] == "RuntimeError" and rec["thread_name"] == "hb"
    finally:
        root.handlers[:], root.level, threading.excepthook = saved
        access.disabled = False


def test_unserializable_and_multiline_values_do_not_break_a_record():
    log, buf = capture(TextFormatter())
    log.warning("odd", extra={"value": object(), "text": "a\nb"})
    assert len(buf.getvalue().splitlines()) == 1


def test_text_access_line_does_not_repeat_itself():
    rec = logging.getLogger("af.access").makeRecord("af.access", logging.INFO, "f", 1, "GET /v1/x -> 200", (), None, extra={
        "method": "GET", "path": "/v1/x", "status": 200, "ms": 3, "client": ""})
    line = TextFormatter().format(rec)
    assert line.count("/v1/x") == 1 and "ms=3" in line and "client" not in line and "status" not in line


def test_celery_does_not_repeat_the_lines_of_the_runner():
    setup_logging("INFO")
    for name in ("celery.worker.strategy", "celery.app.trace"):
        assert not logging.getLogger(name).isEnabledFor(logging.INFO)
        assert logging.getLogger(name).isEnabledFor(logging.ERROR)

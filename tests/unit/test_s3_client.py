import pytest
from botocore.exceptions import ClientError

from af_common.s3 import S3Client, StorageError
from af_common.settings import Settings
from af_contracts.overrides import RunOverrides

S = Settings(s3_endpoint_url="http://minio:9000", s3_access_key="k", s3_secret_key="secret-s")


def test_media_headers_are_signed_for_the_internal_host_method_and_key():
    c = S3Client(S)
    h = c.sign_media_headers("runs/abc/proxy/a1/proxy.mp4", "GET")
    assert set(h) == {"Authorization", "X-Amz-Date", "X-Amz-Content-SHA256"}
    assert "SignedHeaders=host;x-amz-content-sha256;x-amz-date" in h["Authorization"]
    assert "secret-s" not in str(h)
    head = c.sign_media_headers("runs/abc/proxy/a1/proxy.mp4", "HEAD")
    assert head["Authorization"] != h["Authorization"]
    with pytest.raises(ValueError):
        c.sign_media_headers("runs/abc/x", "DELETE")


def test_delete_prefix_reports_objects_that_were_not_deleted(monkeypatch):
    c = S3Client(S)
    monkeypatch.setattr(c, "list_keys", lambda p: ["runs/r/a", "runs/r/b"])
    monkeypatch.setattr(c, "_c", type("C", (), {"delete_objects": lambda self, **kw: {
        "Errors": [{"Key": "runs/r/b", "Code": "AccessDenied", "Message": "no"}]}})())
    with pytest.raises(StorageError, match="AccessDenied"):
        c.delete_prefix("runs/r/")


@pytest.mark.parametrize("bad", [
    {"mock": 1}, {"chunk_ms": 0}, {"chunk_ms": 1}, {"chunk_ms": "x"}, {"analysis_fps": 0}, {"bogus": 1},
    {"mock": {"fail": {"stage": "nope"}}}, {"mock": {"calibration": "maybe"}}, {"mock": {"players_per_team": 0}},
    {"mock": {"duration_ms": -5}}, {"source": {"assets": []}},
])
def test_run_overrides_reject_bad_values(bad):
    with pytest.raises(ValueError):
        RunOverrides.model_validate(bad)


def test_run_overrides_keep_only_what_was_set():
    v = {"chunk_ms": 60_000, "mock": {"fail": {"stage": "proxy", "times": 2}}}
    assert RunOverrides.model_validate(v).model_dump(exclude_unset=True) == v


def test_a_service_checks_the_bucket_and_creates_it_only_if_it_is_missing(monkeypatch):
    """In production the bucket is made by minio-init; the services have no right to create or configure it."""
    c = S3Client(S)
    calls = []

    def head(**kw):
        calls.append("head")
        if status:
            raise ClientError({"Error": {"Code": str(status)}, "ResponseMetadata": {"HTTPStatusCode": status}}, "HeadBucket")

    monkeypatch.setattr(c._c, "head_bucket", head)
    monkeypatch.setattr(c._c, "create_bucket", lambda **kw: calls.append("create"))
    monkeypatch.setattr(c._c, "put_bucket_lifecycle_configuration", lambda **kw: calls.append("rule"))
    status = 0
    c.ensure_bucket()
    assert calls == ["head"]
    calls.clear()
    status = 404
    c.ensure_bucket()
    assert calls == ["head", "create", "rule"]
    calls.clear()
    status = 403
    with pytest.raises(StorageError, match="AF_S3_ACCESS_KEY"):
        c.ensure_bucket()
    assert calls == ["head"]


def test_files_are_stored_with_their_type(monkeypatch):
    """The site sends nosniff, so a browser believes the type that was stored."""
    c, sent = S3Client(S), {}
    monkeypatch.setattr(c._c, "put_object", lambda **kw: sent.update({kw["Key"]: kw["ContentType"]}))
    monkeypatch.setattr(c._c, "upload_file", lambda path, bucket, key, ExtraArgs: sent.update({key: ExtraArgs["ContentType"]}))
    for key in ("a/proxy.mp4", "a/index.json", "a/_SUCCESS"):
        c.put_bytes(key, b"x")
    c.put_file("b/clip.MP4", "path")
    c.put_bytes("a/odd.json", b"x", "text/plain")
    assert sent == {"a/proxy.mp4": "video/mp4", "a/index.json": "application/json", "b/clip.MP4": "video/mp4",
                    "a/_SUCCESS": "application/octet-stream", "a/odd.json": "text/plain"}


def test_a_hanging_storage_does_not_hold_the_caller_for_minutes(monkeypatch):
    c = S3Client(S)
    cfg = c._c.meta.config
    assert cfg.connect_timeout <= 5 and cfg.read_timeout * cfg.retries["total_max_attempts"] <= 90
    # joining the parts of a large video is the one call that may take minutes
    seen = []
    monkeypatch.setattr(c._slow, "complete_multipart_upload", lambda **kw: seen.append(kw["Key"]))
    c.complete_multipart("k", "u", [{"part_number": 1, "etag": "e"}])
    assert seen == ["k"] and c._slow.meta.config.read_timeout >= 300

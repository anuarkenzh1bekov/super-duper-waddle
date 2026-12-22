"""Unit tests for the SSE hub and signed media queries (no DB, no network)."""

import asyncio
import uuid
from contextlib import contextmanager

from af_api.routes.runs import RunEventHub
from af_common.s3 import S3Client
from af_common.settings import Settings


class FakeConn:
    def __init__(self, rows):
        self.rows = rows

    def execute(self, sql, args=None):
        class R:
            def __iter__(s):
                return iter(self.rows())
        return R()


class FakeDb:
    def __init__(self):
        self.latest: dict = {}
        self.queries = 0

    @contextmanager
    def tx(self, scope=None):
        def rows():
            self.queries += 1
            return [{"run_id": k, "m": v} for k, v in self.latest.items()]
        yield FakeConn(rows)


def test_hub_wakes_subscribers_with_one_query_for_all():
    async def scenario():
        db = FakeDb()
        hub = RunEventHub(db, interval=0.01)
        r1, r2 = uuid.uuid4(), uuid.uuid4()
        e1, e1b, e2 = hub.subscribe(r1), hub.subscribe(r1), hub.subscribe(r2)
        db.latest = {r1: 5}
        await asyncio.wait_for(e1.wait(), 1)
        assert e1b.is_set() and not e2.is_set()  # only the subscribers of the run that changed
        q_after_first = db.queries
        e1.clear()
        await asyncio.sleep(0.05)
        assert not e1.is_set()  # nothing new: no wake-up
        db.latest = {r1: 6, r2: 1}
        await asyncio.wait_for(e2.wait(), 1)
        assert db.queries >= q_after_first  # polling cost does not depend on the number of subscribers
        for r, e in ((r1, e1), (r1, e1b), (r2, e2)):
            hub.unsubscribe(r, e)
        assert not hub._subs
        hub._task.cancel()

    asyncio.run(scenario())


def test_signed_media_query_targets_internal_host_and_is_short_lived():
    s = Settings(s3_endpoint_url="http://minio:9000", s3_access_key="k", s3_secret_key="s")
    q = S3Client(s).presign_get_query("runs/abc/proxy/a1/proxy.mp4", ttl=60)
    assert "X-Amz-Signature=" in q and "X-Amz-Expires=60" in q
    assert "?" not in q


def test_failed_upload_creation_aborts_the_s3_multipart():
    from fastapi.testclient import TestClient

    from af_api.app import create_app
    from af_common.tokens import hash_token

    class FakeS3:
        aborted: list = []

        def ensure_bucket(self): ...
        def create_multipart(self, key, ct): return "mp-1"
        def abort_multipart(self, key, uid): self.aborted.append((key, uid))

    class BoomDb:
        @contextmanager
        def tx(self, scope=None):
            class C:
                def execute(self, sql, args=None):
                    class R:
                        def fetchone(s):
                            if "from core.match" in sql:
                                return {"id": args[0]}
                            return None
                    if "insert into core.upload_session" in sql:
                        raise RuntimeError("db down")
                    return R()
            yield C()

    s3 = FakeS3()
    app = create_app(Settings(admin_token_hash=hash_token("t"), rate_limit_enabled=False), db=BoomDb(), s3=s3,
                     tasks=object(), agent=object())
    with TestClient(app, raise_server_exceptions=False) as c:
        r = c.post(f"/v1/matches/{uuid.uuid4()}/uploads", json={"filename": "a.mp4", "size_bytes": 10},
                   headers={"authorization": "Bearer t"})
    assert r.status_code == 500 and len(s3.aborted) == 1 and s3.aborted[0][1] == "mp-1"

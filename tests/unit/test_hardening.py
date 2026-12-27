"""Unit tests for the SSE hub and failed uploads (no DB, no network)."""

import asyncio
import uuid
from contextlib import contextmanager

from af_api.routes.runs import RunEventHub
from af_common.settings import Settings


class FakeConn:
    def __init__(self, rows, asked):
        self.rows, self.asked = rows, asked

    def execute(self, sql, args=None):
        self.asked.append(args)

        class R:
            def __iter__(s):
                return iter(self.rows())
        return R()


class FakeDb:
    def __init__(self):
        self.latest: dict = {}
        self.queries: list = []

    @contextmanager
    def tx(self, scope=None):
        def rows():
            return [{"run_id": k, "m": v} for k, v in self.latest.items()]
        yield FakeConn(rows, self.queries)


def test_hub_wakes_subscribers_with_one_query_for_all():
    async def scenario():
        db = FakeDb()
        hub = RunEventHub(db, interval=0.01)
        r1, r2 = uuid.uuid4(), uuid.uuid4()
        e1, e1b, e2 = hub.subscribe(r1), hub.subscribe(r1), hub.subscribe(r2)
        db.latest = {r1: 5}
        await asyncio.wait_for(e1.wait(), 1)
        assert e1b.is_set() and not e2.is_set()  # only the subscribers of the run that changed
        e1.clear()
        await asyncio.sleep(0.05)
        assert not e1.is_set()  # nothing new: no wake-up
        db.latest = {r1: 6, r2: 1}
        await asyncio.wait_for(e2.wait(), 1)
        # one query asks for all watched runs, however many clients watch them
        assert all(sorted(asked) == sorted([r1, r2]) for (asked,) in db.queries)
        for r, e in ((r1, e1), (r1, e1b), (r2, e2)):
            hub.unsubscribe(r, e)
        assert not hub._subs
        hub._task.cancel()

    asyncio.run(scenario())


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
                            if "consent_scope" in sql:
                                return {"s": ["filming", "processing"]}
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

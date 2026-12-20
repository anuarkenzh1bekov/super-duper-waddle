import pytest

from af_pipeline.validate import MockProber, validate_asset
from tests.helpers import make_engine, seed_match
from af_common.ids import new_id
import psycopg

pytestmark = pytest.mark.db


def add_asset(pg, mid):
    aid = new_id()
    with psycopg.connect(pg("api_rw"), autocommit=True) as c:
        c.execute("insert into core.video_asset (id, match_id, s3_key, size_bytes, status) values (%s,%s,'k',1000,'validating')",
                  [aid, mid])
    return aid


def test_valid_video_becomes_ready_and_first_run_starts(pg, tmp_path):
    eng = make_engine(pg, tmp_path)
    mid = seed_match(pg, ready_video=False)
    aid = add_asset(pg, mid)
    assert validate_asset(eng.db, eng.settings, MockProber(), str(aid)) == "ready"
    assert validate_asset(eng.db, eng.settings, MockProber(), str(aid)) == "ready"  # повторная доставка
    with eng.db.tx() as conn:
        assert conn.execute("select count(*) n from perception.run where match_id=%s", [mid]).fetchone()["n"] == 1
        a = conn.execute("select status, width, codec from core.video_asset where id=%s", [aid]).fetchone()
    assert a == {"status": "ready", "width": 1920, "codec": "h264"}
    eng.db.close()


def test_bad_video_is_rejected_with_code_and_no_run(pg, tmp_path):
    eng = make_engine(pg, tmp_path)
    for prober, code in ((MockProber(fail=True), "unreadable_media"),
                         (MockProber(result={"has_video": False}), "no_video_stream")):
        mid = seed_match(pg, ready_video=False)
        aid = add_asset(pg, mid)
        assert validate_asset(eng.db, eng.settings, prober, str(aid)) == "rejected"
        with eng.db.tx() as conn:
            assert conn.execute("select reject_code from core.video_asset where id=%s", [aid]).fetchone()["reject_code"] == code
            assert conn.execute("select count(*) n from perception.run where match_id=%s", [mid]).fetchone()["n"] == 0
    eng.db.close()

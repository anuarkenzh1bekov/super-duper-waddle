import psycopg
import pytest

from af_common.ids import new_id
from af_pipeline.validate import MockProber, validate_asset
from tests.helpers import make_engine, seed_match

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
    assert validate_asset(eng.db, eng.settings, MockProber(), str(aid)) == "ready"  # redelivery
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


def asset_row(eng, aid):
    with eng.db.tx() as conn:
        return conn.execute("select status, reject_code, duration_ms, warnings from core.video_asset where id=%s", [aid]).fetchone()


def test_the_length_of_the_video_is_where_its_picture_ends(pg, tmp_path):
    eng = make_engine(pg, tmp_path)
    whole = {"has_video": True, "duration_ms": 600_000, "width": 1920, "height": 1080, "fps": 25.0, "codec": "h264"}
    got = []
    for end_ms in (599_960, 590_000, 300_000, None):
        aid = add_asset(pg, seed_match(pg, ready_video=False))
        validate_asset(eng.db, eng.settings, MockProber(result={**whole, "end_ms": end_ms}), str(aid))
        a = asset_row(eng, aid)
        got.append((a["status"], a["reject_code"], a["duration_ms"], [w["code"] for w in a["warnings"]]))
    assert got == [("ready", None, 600_000, []), ("ready", None, 590_040, ["video_ends_early"]),
                   ("rejected", "incomplete_file", 600_000, []), ("ready", None, 600_000, [])]
    eng.close()


def test_an_error_of_the_check_itself_is_not_blamed_on_the_file_at_once(pg, tmp_path, caplog):
    """Before, any mistake in this program rejected the video as unreadable, for ever and with one warning in the log."""
    class Mistaken:
        def probe(self, asset):
            raise KeyError("a mistake in this program")

    eng = make_engine(pg, tmp_path)
    aid = add_asset(pg, seed_match(pg, ready_video=False))
    assert [validate_asset(eng.db, eng.settings, Mistaken(), str(aid)) for _ in range(2)] == ["retry", "retry"]
    assert asset_row(eng, aid)["status"] == "validating"
    assert [r.levelname for r in caplog.records if "the check of the video broke" in r.getMessage()] == ["ERROR"] * 2
    assert validate_asset(eng.db, eng.settings, Mistaken(), str(aid)) == "rejected"
    assert asset_row(eng, aid)["reject_code"] == "check_failed"
    eng.close()

from af_common.settings import Settings
from af_contracts import RejectCode, WarningCode
from af_pipeline.validate import decide

S = Settings()
OK = {"has_video": True, "duration_ms": 90 * 60_000, "height": 1080, "fps": 25.0, "is_vfr": False}


def test_ok():
    assert decide(OK, 10**9, S) == (True, None, [])


def test_rejects():
    assert decide({**OK, "has_video": False}, 1, S)[1] == RejectCode.NO_VIDEO_STREAM
    assert decide({**OK, "duration_ms": 10_000}, 1, S)[1] == RejectCode.TOO_SHORT
    assert decide({**OK, "duration_ms": 5 * 3600_000}, 1, S)[1] == RejectCode.TOO_LONG
    assert decide({**OK, "height": 240}, 1, S)[1] == RejectCode.RESOLUTION_TOO_LOW
    assert decide(OK, S.max_upload_bytes + 1, S)[1] == RejectCode.TOO_LARGE


def test_warnings_do_not_block():
    ok, _, w = decide({**OK, "height": 480, "is_vfr": True, "fps": 15}, 1, S)
    assert ok and {x["code"] for x in w} == {WarningCode.LOW_RESOLUTION, WarningCode.VARIABLE_FRAME_RATE,
                                             WarningCode.LOW_FPS}

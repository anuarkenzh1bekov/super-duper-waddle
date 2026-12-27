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


def test_the_end_of_the_picture_decides_whether_the_file_is_whole():
    def ends(missing_ms):
        return decide({**OK, "end_ms": OK["duration_ms"] - missing_ms}, 1, S)

    assert ends(40) == ends(5_000) == (True, None, [])
    assert ends(60_000) == (True, None, [{"code": WarningCode.ENDS_EARLY, "params": {"missing_ms": 60_000}}])
    assert ends(110_000)[1] == ends(OK["duration_ms"])[1] == RejectCode.INCOMPLETE  # more than 2 % of 90 minutes
    assert decide({**OK, "end_ms": None}, 1, S) == (True, None, [])  # not known: left to the stage that reads it all


def test_a_file_that_does_not_say_its_length_is_not_called_short():
    assert decide({**OK, "duration_ms": 0}, 1, S)[1] == RejectCode.UNREADABLE

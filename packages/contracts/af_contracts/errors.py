"""API error codes. Responses carry no localized text, only ``code`` and ``params``."""

from __future__ import annotations

from enum import StrEnum


class ErrorCode(StrEnum):
    BAD_REQUEST = "bad_request"  # not even readable as a request of this api
    METHOD_NOT_ALLOWED = "method_not_allowed"
    UNAUTHENTICATED = "unauthenticated"
    FORBIDDEN = "forbidden"
    NOT_FOUND = "not_found"
    VALIDATION = "validation_error"
    CONSENT_REQUIRED = "consent_required"
    CSRF = "csrf_failed"
    RATE_LIMITED = "rate_limited"
    CONFLICT = "conflict"
    IDEMPOTENCY_MISMATCH = "idempotency_key_reused"
    MATCH_NOT_READY = "match_not_ready"
    UPLOAD_TOO_LARGE = "upload_too_large"
    UPLOAD_STATE = "upload_state_invalid"
    RUN_NOT_ACTIVATABLE = "run_not_activatable"
    NO_INPUT_EXPECTED = "no_input_expected"
    LINK_INVALID = "share_link_invalid"
    AGENT_UNAVAILABLE = "agent_unavailable"
    AGENT_BUSY = "agent_busy"
    SERVICE_UNAVAILABLE = "service_unavailable"
    INTERNAL = "internal_error"


# Reasons a video is rejected (video_asset.reject_code): by the check after the upload, or later by a stage that found out that
# the file is of no use. Either way the match takes another video.
class RejectCode(StrEnum):
    UNREADABLE = "unreadable_media"
    INCOMPLETE = "incomplete_file"  # the header promises more video than the file has: the recording or the copy broke off
    CHECK_FAILED = "check_failed"  # the check itself broke, several times: the reason is in the logs, the file may be good
    NO_VIDEO_STREAM = "no_video_stream"
    TOO_LONG = "too_long"
    TOO_SHORT = "too_short"
    RESOLUTION_TOO_LOW = "resolution_too_low"
    TOO_LARGE = "too_large"


# Quality warnings (they do not block processing)
class WarningCode(StrEnum):
    LOW_RESOLUTION = "low_resolution"
    VARIABLE_FRAME_RATE = "variable_frame_rate"
    LOW_FPS = "low_fps"
    ENDS_EARLY = "video_ends_early"  # a few seconds at the end are missing: params.missing_ms
    CALIBRATION_MANUAL = "calibration_manual"
    LOW_BALL_COVERAGE = "low_ball_coverage"

"""Коды ошибок API. В ответах нет локализованного текста: только ``code`` и ``params``."""

from __future__ import annotations

from enum import StrEnum


class ErrorCode(StrEnum):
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
    INTERNAL = "internal_error"


# Причины отклонения видео при валидации (video_asset.reject_code)
class RejectCode(StrEnum):
    UNREADABLE = "unreadable_media"
    NO_VIDEO_STREAM = "no_video_stream"
    TOO_LONG = "too_long"
    TOO_SHORT = "too_short"
    RESOLUTION_TOO_LOW = "resolution_too_low"
    TOO_LARGE = "too_large"
    UNSUPPORTED_CODEC = "unsupported_codec"


# Предупреждения качества (не блокируют обработку)
class WarningCode(StrEnum):
    LOW_RESOLUTION = "low_resolution"
    VARIABLE_FRAME_RATE = "variable_frame_rate"
    LOW_FPS = "low_fps"
    CALIBRATION_MANUAL = "calibration_manual"
    LOW_BALL_COVERAGE = "low_ball_coverage"

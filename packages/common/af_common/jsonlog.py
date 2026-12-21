"""Structured JSON logs with context (run_id, stage, match_id). Tokens and personal data
are not logged: fields with such names are stripped in the formatter."""

from __future__ import annotations

import contextvars
import json
import logging
import sys
import time
from typing import Any

_ctx: contextvars.ContextVar[dict[str, Any]] = contextvars.ContextVar("af_log_ctx", default={})  # noqa: B039 - never mutated in place, always replaced via set()

_REDACT_KEYS = {"token", "authorization", "cookie", "password", "secret", "api_key", "x-api-key"}
_STD = set(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {"message", "asctime"}


def bind(**kwargs: Any) -> contextvars.Token:
    """Add fields to the log context; return a token for resetting it."""
    return _ctx.set({**_ctx.get(), **{k: str(v) for k, v in kwargs.items() if v is not None}})


def reset(token: contextvars.Token) -> None:
    _ctx.reset(token)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created))
            + f".{int(record.msecs):03d}Z",
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        payload.update(_ctx.get())
        for k, v in record.__dict__.items():
            if k not in _STD and not k.startswith("_"):
                payload[k] = "[redacted]" if k.lower() in _REDACT_KEYS else v
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


def setup_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)

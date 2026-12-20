"""Структурные JSON-логи с контекстом (run_id, stage, match_id). Токены и персональные данные
в логи не пишем: поля с такими именами вырезаются на уровне форматтера."""

from __future__ import annotations

import contextvars
import json
import logging
import sys
import time
from typing import Any

_ctx: contextvars.ContextVar[dict[str, Any]] = contextvars.ContextVar("af_log_ctx", default={})

_REDACT_KEYS = {"token", "authorization", "cookie", "password", "secret", "api_key", "x-api-key"}
_STD = set(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {"message", "asctime"}


def bind(**kwargs: Any) -> contextvars.Token:
    """Добавить поля в контекст логов; вернуть токен для сброса."""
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

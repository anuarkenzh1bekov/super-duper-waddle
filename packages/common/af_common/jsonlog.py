"""Logs that say what went wrong, where and why.

Two formats of the same record: ``json`` (one object per line, for collectors) and ``text`` (for people reading
``docker compose logs``). An exception is not dumped as a raw traceback: the record names the error, the place in OUR
code, the chain of causes, a hint for well-known failures and a short trace with library frames collapsed. With the
level DEBUG the full traceback is added.

Context (``run_id``, ``stage``, ``match_id``, ``request_id``) is attached with :func:`log_context`. Tokens, signatures
and passwords are cut out of messages, exception texts and fields by :func:`redact`.
"""

from __future__ import annotations

import contextvars
import json
import linecache
import logging
import re
import sys
import threading
import time
import traceback
from collections.abc import Iterator
from contextlib import contextmanager
from types import TracebackType
from typing import Any

_ctx: contextvars.ContextVar[dict[str, Any]] = contextvars.ContextVar("af_log_ctx", default={})  # noqa: B039 - never mutated in place, always replaced via set()

_make_record = logging.getLogRecordFactory()


def _record_with_context(*args: Any, **kwargs: Any) -> logging.LogRecord:
    """The context is saved when the record is made: a handler may format it later or in another thread."""
    record = _make_record(*args, **kwargs)
    record._af_ctx = _ctx.get()
    return record


logging.setLogRecordFactory(_record_with_context)

_REDACT_KEYS = {"token", "authorization", "cookie", "password", "secret", "api_key", "x-api-key", "x-service-token"}
_STD = set(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {"message", "asctime", "color_message"}
_SECRETS = [(re.compile(p, re.IGNORECASE), r) for p, r in (
    (r"(/v1/shared/)[^/?\s\"']+", r"\1[redacted]"),
    (r"(X-Amz-(?:Signature|Credential|Security-Token)=)[^&\s\"']+", r"\1[redacted]"),
    (r"(\b[a-z][a-z0-9+.-]*://[^:/\s@]*:)[^@\s/]+@", r"\1[redacted]@"),
    (r"(\bpassword\s*=\s*)[^\s,;&\"']+", r"\1[redacted]"),
    (r"(\b(?:bearer|basic)\s+)[A-Za-z0-9._~+/=-]+", r"\1[redacted]"),
    (r"\bsk-[A-Za-z0-9_-]{6,}", "[redacted-key]"),
)]

# Qualified exception name -> what to check first. Matched over the class hierarchy, so no driver is imported here.
_HINTS = {
    "psycopg.errors.InsufficientPrivilege": "the database role has no right for this; check the grants in infra/migrations",
    "psycopg.errors.UndefinedTable": "the schema is older than the code; run the migrate service",
    "psycopg.errors.UndefinedColumn": "the schema is older than the code; run the migrate service",
    "psycopg.errors.UndefinedFunction": "the schema is older than the code; run the migrate service",
    "psycopg.errors.QueryCanceled": "the query hit statement_timeout",
    "psycopg.errors.DeadlockDetected": "two transactions locked rows in a different order; the operation can be retried",
    "psycopg_pool.PoolTimeout": "no free Postgres connection; check that postgres is up and AF_DB_POOL_MAX",
    "psycopg.OperationalError": "Postgres is unreachable or refused the login; check the postgres service and AF_DATABASE_URL",
    "botocore.exceptions.EndpointConnectionError": "object storage is unreachable; check the minio service and AF_S3_ENDPOINT_URL",
    "botocore.exceptions.ConnectionError": "object storage is unreachable; check the minio service and AF_S3_ENDPOINT_URL",
    "botocore.exceptions.NoCredentialsError": "AF_S3_ACCESS_KEY / AF_S3_SECRET_KEY are not set",
    "botocore.exceptions.ClientError": "object storage refused the request; see the code in the message",
    "kombu.exceptions.OperationalError": "the task broker is unreachable; check the redis service and AF_REDIS_URL",
    "redis.exceptions.ConnectionError": "the task broker is unreachable; check the redis service and AF_REDIS_URL",
    "httpx.ConnectError": "the other service does not accept connections; check that it is running",
    "httpx.TimeoutException": "the other service did not answer in time",
    "subprocess.TimeoutExpired": "the external program did not finish in time",
}


def redact(text: str) -> str:
    for pattern, repl in _SECRETS:
        text = pattern.sub(repl, text)
    return text


def bind(**kwargs: Any) -> contextvars.Token:
    """Add fields to the log context; return a token for resetting it."""
    return _ctx.set({**_ctx.get(), **{k: str(v) for k, v in kwargs.items() if v is not None}})


def context(key: str) -> str:
    """One field of the current log context, "" if it is not set."""
    return _ctx.get().get(key, "")


def reset(token: contextvars.Token) -> None:
    _ctx.reset(token)


@contextmanager
def log_context(**kwargs: Any) -> Iterator[None]:
    """Attach fields to every record written inside the block (also from functions called there)."""
    token = bind(**kwargs)
    try:
        yield
    finally:
        reset(token)


# ----------------------------------------------------------------------------- exceptions
def _short(path: str) -> tuple[str, bool]:
    """(path for people, is it our code)."""
    p = path.replace("\\", "/")
    m = re.search(r"/((?:af_\w+|tests|scripts|evaluation)/.+)$", p)
    if m:
        return m.group(1), True
    return re.sub(r"^.*/(?:site-packages|lib/python3\.\d+|Lib)/", "", p), False


def _frames(tb: TracebackType | None) -> list[tuple[str, bool, str]]:
    out = []
    for f, lineno in traceback.walk_tb(tb):
        name, ours = _short(f.f_code.co_filename)
        src = linecache.getline(f.f_code.co_filename, lineno).strip() if ours else ""
        out.append((f"{name}:{lineno} in {f.f_code.co_name}", ours, src))
    return out


def _message(e: BaseException) -> str:
    text = redact(str(e)).strip() or "(no message)"
    return text if len(text) <= 1000 else text[:1000] + "..."


def _hint(e: BaseException) -> str | None:
    for cls in type(e).__mro__:
        hint = _HINTS.get(f"{cls.__module__}.{cls.__qualname__}")
        if hint:
            return hint
    return None


def _chain(e: BaseException) -> list[BaseException]:
    out: list[BaseException] = []
    seen = {id(e)}
    cur = e.__cause__ or (None if e.__suppress_context__ else e.__context__)
    while cur is not None and id(cur) not in seen and len(out) < 6:
        out.append(cur)
        seen.add(id(cur))
        cur = cur.__cause__ or (None if cur.__suppress_context__ else cur.__context__)
    return out


def describe_exception(e: BaseException, *, full: bool = False) -> dict[str, Any]:
    """What failed, where in our code, why (causes) and a trace a person can read."""
    chain = _chain(e)
    frames = _frames(e.__traceback__)
    ours = [f for f in frames if f[1]]
    where = (ours or frames or [("unknown", False, "")])[-1][0]
    trace: list[str] = []
    skipped = 0
    for place, is_ours, src in frames:
        if not is_ours:
            skipped += 1
            continue
        if skipped:
            trace.append(f"... {skipped} library frames")
            skipped = 0
        trace.append(f"{place}: {redact(src)}" if src else place)
    if skipped:
        trace.append(f"... {skipped} library frames, the last one is {frames[-1][0]}")
    info: dict[str, Any] = {"type": type(e).__name__, "message": _message(e), "where": where}
    if chain:
        info["causes"] = [f"{type(c).__name__}: {_message(c)}" for c in chain]
    hint = next((h for h in map(_hint, [e, *chain]) if h), None)
    if hint:
        info["hint"] = hint
    info["trace"] = trace
    if full:
        info["full"] = redact("".join(traceback.format_exception(e)))
    return info


# ----------------------------------------------------------------------------- formatters
def _fields(record: logging.LogRecord) -> dict[str, Any]:
    out: dict[str, Any] = dict(getattr(record, "_af_ctx", {}))
    for k, v in record.__dict__.items():
        if k in _STD or k.startswith("_"):
            continue
        out[k] = "[redacted]" if k.lower() in _REDACT_KEYS else (redact(v) if isinstance(v, str) else v)
    return out


def _error(record: logging.LogRecord) -> dict[str, Any] | None:
    if not record.exc_info or record.exc_info[1] is None:
        return None
    return describe_exception(record.exc_info[1], full=logging.getLogger().isEnabledFor(logging.DEBUG))


def _stamp(record: logging.LogRecord) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)) + f".{int(record.msecs):03d}Z"


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {"ts": _stamp(record), "level": record.levelname, "logger": record.name,
                                   "msg": redact(record.getMessage()), **_fields(record)}
        err = _error(record)
        if err:
            payload["error"] = err
        return json.dumps(payload, ensure_ascii=False, default=str)


class TextFormatter(logging.Formatter):
    """``time LEVEL logger  message  key=value ...`` and, for errors, an indented what/where/cause/hint/trace block."""

    def format(self, record: logging.LogRecord) -> str:
        in_message = ("method", "path", "status") if record.name == "af.access" else ()
        fields = " ".join(f"{k}={self._value(v)}" for k, v in _fields(record).items()
                          if v not in ("", None) and k not in in_message)
        msg = redact(record.getMessage()).replace("\n", "\\n")
        head = f"{_stamp(record)} {record.levelname:<7} {record.name}  {msg}" + (f"  [{fields}]" if fields else "")
        err = _error(record)
        if not err:
            return head
        lines = [head, f"    what:  {err['type']}: {err['message']}", f"    where: {err['where']}"]
        lines += [f"    cause: {c}" for c in err.get("causes", [])]
        if "hint" in err:
            lines.append(f"    hint:  {err['hint']}")
        lines += ["    trace:", *(f"      {t}" for t in err["trace"])]
        if "full" in err:
            lines += ["    full traceback:", *(f"      {t}" for t in err["full"].splitlines())]
        return "\n".join(lines)

    @staticmethod
    def _value(v: Any) -> str:
        text = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, default=str)
        text = text.replace("\n", "\\n")
        return json.dumps(text, ensure_ascii=False) if " " in text and isinstance(v, str) else text


# ----------------------------------------------------------------------------- setup
def _thread_crash(args: threading.ExceptHookArgs) -> None:
    if args.exc_type is SystemExit or args.exc_value is None:
        return
    logging.getLogger("af.crash").critical(
        "a thread died from an unhandled error", extra={"thread_name": args.thread.name if args.thread else "?"},
        exc_info=(args.exc_type, args.exc_value, args.exc_traceback))


def _process_crash(exc_type: type[BaseException], exc: BaseException, tb: TracebackType | None) -> None:
    if issubclass(exc_type, KeyboardInterrupt):
        return
    logging.getLogger("af.crash").critical("the process stopped on an unhandled error", exc_info=(exc_type, exc, tb))


def setup_logging(level: str | None = None, fmt: str | None = None) -> None:
    """Route every logger of the process (ours, uvicorn, celery, libraries) through one formatter."""
    if level is None or fmt is None:
        from af_common.settings import get_settings

        s = get_settings()
        level, fmt = level or s.log_level, fmt or s.log_format
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(TextFormatter() if fmt == "text" else JsonFormatter())
    root = logging.getLogger()
    # only plain stream handlers are replaced: test and collector handlers stay
    root.handlers[:] = [handler, *(h for h in root.handlers if type(h) is not logging.StreamHandler)]
    root.setLevel(level.upper())
    for name in ("uvicorn", "uvicorn.error", "uvicorn.asgi", "celery", "celery.task", "celery.worker"):
        lg = logging.getLogger(name)
        lg.handlers[:], lg.propagate = [], True
    # the api writes its own access line (with the reason of a failure and without tokens in the path)
    logging.getLogger("uvicorn.access").disabled = True
    for noisy in ("botocore", "boto3", "urllib3", "httpx", "httpx2", "httpcore", "s3transfer",
                  "celery.worker.strategy", "celery.app.trace"):  # the runner logs start and end of a stage itself
        logging.getLogger(noisy).setLevel(logging.WARNING)
    logging.captureWarnings(True)
    threading.excepthook = _thread_crash
    sys.excepthook = _process_crash

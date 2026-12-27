"""When the database or the storage does not answer: what counts as an outage, and how long it is waited out.

An outage is not the fault of a stage, so it does not use up its attempts. It is not waited out for ever either: an error that
looks like an outage and always comes back must end the run with a reason. The dispatcher (a stage cannot be prepared) and the
worker (a stage cannot go on) use the same limits, and each keeps its own clock in the row of the stage.
"""

from __future__ import annotations

import psycopg
from botocore import exceptions as s3

from af_pipeline.process import ProcessFailed

LIMIT_SECONDS = 1800.0
MIN_TRIES = 5
MAX_PAUSE_SECONDS = 300

# The server is away or starts, has no free connection or no space, or gave up on a lock that others held. Not here: a
# statement that ran into its time limit (57014), because the statement is the likely reason.
_DB_STATES = ("08", "53", "57P", "40001", "40P01", "55P03")
_BUSY_CODES = {"SlowDown", "RequestTimeout", "ServiceUnavailable", "InternalError", "Throttling", "ThrottlingException"}
_NO_ANSWER = (s3.ConnectionError, s3.HTTPClientError, s3.IncompleteReadError, ConnectionError, TimeoutError)


def database_is_away(e: BaseException) -> bool:
    """No sqlstate: the connection was lost or never made, so the server said nothing."""
    return isinstance(e, psycopg.OperationalError) and (e.sqlstate is None or e.sqlstate.startswith(_DB_STATES))


def _is_outage(e: BaseException) -> bool:
    if isinstance(e, s3.ClientError):  # the storage answered: only "busy" and "broken" are outages, "forbidden" is not
        status = e.response.get("ResponseMetadata", {}).get("HTTPStatusCode") or 0
        return status >= 500 or status == 429 or e.response.get("Error", {}).get("Code") in _BUSY_CODES
    if isinstance(e, ProcessFailed):  # ffmpeg reads from the storage by itself
        return e.network
    return database_is_away(e) or isinstance(e, _NO_ANSWER)


def is_outage(e: BaseException) -> bool:
    """Whether the reason of an error is that the database or the storage did not answer. The libraries wrap their errors, so
    the errors behind this one are looked at too. A full disk or a missing program in the worker is not an outage."""
    seen: set[int] = set()
    todo: list[BaseException | None] = [e]
    while todo:
        cur = todo.pop()
        if cur is None or id(cur) in seen:
            continue
        if _is_outage(cur):
            return True
        seen.add(id(cur))
        # a download that was given up keeps its reason in an attribute and not in the chain
        todo += [cur.__cause__ or cur.__context__, getattr(cur, "last_exception", None)]
    return False

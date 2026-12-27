"""Lists in parts: every list that can grow has ``limit`` and ``cursor`` and answers with ``next_cursor`` (null on the last
page). The cursor names the last row of the page, so a row that is added meanwhile neither repeats nor hides another one."""

from __future__ import annotations

import base64
import datetime as dt
import uuid
from typing import Any

from af_api.errors import ApiError
from af_common.db import Row
from af_contracts import ErrorCode


def page(rows: list[Row], limit: int, *keys: str) -> dict[str, Any]:
    """``rows`` were read with ``limit + 1``: one more than asked for shows that there is a next page."""
    last = rows[limit - 1] if len(rows) > limit else None
    text = "|".join(v.isoformat() if isinstance(v := last[k], dt.datetime) else str(v) for k in keys) if last else None
    return {"items": rows[:limit], "next_cursor": base64.urlsafe_b64encode(text.encode()).decode() if text else None}


def _parts(cursor: str) -> list[str]:
    return base64.urlsafe_b64decode(cursor.encode("ascii")).decode().split("|")


def after_time(cursor: str | None) -> tuple[dt.datetime, uuid.UUID] | None:
    """The place in a list that is ordered by time and id."""
    if not cursor:
        return None
    try:
        at, ident = _parts(cursor)
        return dt.datetime.fromisoformat(at), uuid.UUID(ident)
    except ValueError as e:
        raise ApiError(ErrorCode.VALIDATION, {"field": "cursor"}) from e


def after_number(cursor: str | None) -> int | None:
    """The place in a list that is ordered by a number."""
    if not cursor:
        return None
    try:
        (n,) = map(int, _parts(cursor))
    except ValueError as e:
        raise ApiError(ErrorCode.VALIDATION, {"field": "cursor"}) from e
    if not 0 <= n < 2**63:
        raise ApiError(ErrorCode.VALIDATION, {"field": "cursor"})
    return n

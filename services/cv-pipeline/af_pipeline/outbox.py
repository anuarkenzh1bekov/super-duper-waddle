"""Background cleanup of files for deleted matches (``core.deletion_outbox``).

An item is taken for a limited time (a lease) and its files are removed outside of any transaction: slow storage must not
hold a database connection and a row lock. If the process dies, the item is free again when the lease is over. Removing
files twice is harmless, but only the holder of the lease writes the result.

A failed item is tried again after a growing pause (10 s ... 1 h), so a storage outage does not use up the attempts.
A finished item is looked at once more after the longest possible stage: a worker that had not noticed the deletion
may have written files in the meantime.
"""

from __future__ import annotations

import logging
import re
import uuid
from typing import Any

from af_common.db import Database
from af_common.settings import get_settings
from af_pipeline.store import ArtifactStore

log = logging.getLogger("af.outbox")
MAX_ATTEMPTS = 30
LEASE_SECONDS = 900
_RUN_PREFIX = re.compile(r"runs/([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})/")


class ForeignPrefix(Exception):
    """The item asks to remove files that are not of its match. Nothing is removed."""


def _check_prefixes(db: Database, item: dict[str, Any]) -> None:
    """The prefixes come from core.delete_match, and no other role can change them. Still, what is removed here has no copy, so
    they are looked at again: the folder of the match itself and folders of runs that do not exist any more."""
    runs = []
    for prefix in item["s3_prefixes"]:
        if prefix == f"matches/{item['match_id']}/":
            continue
        m = _RUN_PREFIX.fullmatch(prefix)
        if m is None:
            raise ForeignPrefix(f"{prefix!r} does not belong to the match {item['match_id']}")
        runs.append(m[1])
    with db.tx() as conn:
        alive = conn.execute("select id from perception.run where id = any(%s::uuid[]) limit 1", [runs]).fetchone()
        if alive or conn.execute("select 1 from core.match where id=%s", [item["match_id"]]).fetchone():
            raise ForeignPrefix(f"the files of {'the run ' + str(alive['id']) if alive else 'the match'} are still in use")


def second_look_seconds() -> int:
    """A worker that had not noticed the deletion can write files until its stage is over: at most the longest
    stage limit, plus an hour of margin."""
    return int(get_settings().longest_stage_timeout) + 3600


def _claim(db: Database, lease: uuid.UUID) -> dict[str, Any] | None:
    with db.tx() as conn:
        return conn.execute(
            "update core.deletion_outbox set lease_id=%s, leased_until=now() + make_interval(secs => %s) where id = ("
            " select id from core.deletion_outbox"
            "  where ((status='pending' and coalesce(recheck_at <= now(), true))"
            "      or (status='done' and recheck_at <= now()))"
            "    and coalesce(leased_until <= now(), true)"
            "  order by id limit 1 for update skip locked)"
            " returning id, match_id, s3_prefixes, attempts, status", [lease, LEASE_SECONDS]).fetchone()


def _finish(db: Database, item: dict[str, Any], lease: uuid.UUID, *, status: str, attempts: int, error: str | None,
            next_look_seconds: int | None) -> bool:
    """False if the lease was over and somebody else has taken the item: the result is theirs to write."""
    with db.tx() as conn:
        return conn.execute(
            "update core.deletion_outbox set status=%(status)s, attempts=%(attempts)s, last_error=%(error)s,"
            " done_at = case when %(error)s::text is null then now() else done_at end,"
            " recheck_at = now() + make_interval(secs => %(pause)s), lease_id=null, leased_until=null"
            " where id=%(id)s and lease_id=%(lease)s returning id",
            {"status": status, "attempts": attempts, "error": error, "pause": next_look_seconds, "id": item["id"],
             "lease": lease}).fetchone() is not None


def process_outbox(db: Database, stores: list[ArtifactStore], limit: int = 20) -> int:
    done = 0
    for _ in range(limit):
        lease = uuid.uuid4()
        it = _claim(db, lease)
        if it is None:
            break
        fields = {"outbox_id": it["id"], "match_id": str(it["match_id"])}
        attempts = it["attempts"] + 1
        try:
            _check_prefixes(db, it)
            n = sum(st.delete_prefix(prefix) for prefix in it["s3_prefixes"] for st in stores)
        except Exception as e:  # noqa: BLE001 - any storage error: the item stays and is tried again
            final = attempts >= MAX_ATTEMPTS or isinstance(e, ForeignPrefix)
            pause = min(10 * 2 ** min(attempts - 1, 9), 3600)
            _finish(db, it, lease, status="failed" if final else it["status"], attempts=attempts,
                    error=f"{type(e).__name__}: {e}"[:300], next_look_seconds=pause)
            log.log(logging.ERROR if final else logging.WARNING,
                    "files of a deleted match were NOT removed; %s",
                    "nobody tries again, look at last_error in core.deletion_outbox" if final
                    else f"next attempt in {pause} s", exc_info=True, extra={**fields, "attempts": attempts})
            continue
        second = it["status"] == "done"
        if not _finish(db, it, lease, status="done", attempts=attempts, error=None,
                       next_look_seconds=None if second else second_look_seconds()):
            log.warning("removing files took longer than the lease, somebody else finishes this item", extra=fields)
            continue
        if n or not second:
            log.info("files of a deleted match removed", extra={**fields, "n_files": n, "second_look": second})
        done += 1
    return done

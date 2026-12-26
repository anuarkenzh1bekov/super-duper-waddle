"""Background cleanup of files for deleted matches (``core.deletion_outbox``).

A failed item is tried again after a growing pause (10 s ... 1 h), so a storage outage does not use up the attempts.
A finished item is looked at once more after the longest possible stage: a worker that had not noticed the deletion
may have written files in the meantime.
"""

from __future__ import annotations

import logging

from af_common.db import Database
from af_pipeline.store import ArtifactStore

log = logging.getLogger("af.outbox")
MAX_ATTEMPTS = 30
SECOND_LOOK_SECONDS = 3 * 3600


def process_outbox(db: Database, stores: list[ArtifactStore], limit: int = 20) -> int:
    done = 0
    for _ in range(limit):
        with db.tx() as conn:
            it = conn.execute(
                "select id, match_id, s3_prefixes, attempts, status from core.deletion_outbox"
                " where (status='pending' and coalesce(recheck_at <= now(), true))"
                "    or (status='done' and recheck_at <= now())"
                " order by id limit 1 for update skip locked").fetchone()
            if it is None:
                break
            fields = {"outbox_id": it["id"], "match_id": str(it["match_id"])}
            try:
                n = sum(st.delete_prefix(prefix) for prefix in it["s3_prefixes"] for st in stores)
            except Exception as e:  # noqa: BLE001 - any storage error: the item stays and is tried again
                attempts = it["attempts"] + 1
                final = attempts >= MAX_ATTEMPTS
                pause = min(10 * 2 ** min(attempts - 1, 9), 3600)
                conn.execute("update core.deletion_outbox set attempts=%s, last_error=%s, status=%s,"
                             " recheck_at=now() + make_interval(secs => %s) where id=%s",
                             [attempts, f"{type(e).__name__}: {e}"[:300], "failed" if final else it["status"], pause, it["id"]])
                log.log(logging.ERROR if final else logging.WARNING,
                        "files of a deleted match were NOT removed; %s",
                        "no attempts left, remove them by hand (see core.deletion_outbox)" if final
                        else f"next attempt in {pause} s", exc_info=True, extra={**fields, "attempts": attempts})
                continue
            second = it["status"] == "done"
            conn.execute("update core.deletion_outbox set status='done', done_at=now(), attempts=attempts+1,"
                         " last_error=null, recheck_at = case when %s then null"
                         " else now() + make_interval(secs => %s) end where id=%s", [second, SECOND_LOOK_SECONDS, it["id"]])
            if n or not second:
                log.info("files of a deleted match removed", extra={**fields, "n_files": n, "second_look": second})
            done += 1
    return done

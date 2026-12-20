"""Background cleanup of files for deleted matches (``core.deletion_outbox``), with retries."""

from __future__ import annotations

import logging

from af_common.db import Database
from af_pipeline.store import ArtifactStore

log = logging.getLogger("af.outbox")
MAX_ATTEMPTS = 10


def process_outbox(db: Database, stores: list[ArtifactStore], limit: int = 20) -> int:
    done = 0
    with db.tx() as conn:
        items = conn.execute(
            "select id, s3_prefixes, attempts from core.deletion_outbox where status='pending'"
            " order by id limit %s for update skip locked", [limit]).fetchall()
        for it in items:
            try:
                for prefix in it["s3_prefixes"]:
                    for st in stores:
                        st.delete_prefix(prefix)
                conn.execute("update core.deletion_outbox set status='done', done_at=now(),"
                             " attempts=attempts+1, last_error=null where id=%s", [it["id"]])
                done += 1
            except Exception as e:  # noqa: BLE001
                log.exception("outbox item failed", extra={"outbox_id": it["id"]})
                failed = it["attempts"] + 1 >= MAX_ATTEMPTS
                conn.execute("update core.deletion_outbox set attempts=attempts+1, last_error=%s,"
                             " status=%s where id=%s", [str(e)[:300], "failed" if failed else "pending", it["id"]])
    return done

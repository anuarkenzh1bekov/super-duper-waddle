"""Removes the files of runs that nobody needs any more. The rows stay: the history of a match is small, its files are not.

A run may have given its files to other runs of the match (the stage cache copies the address, not the files), so this takes
two steps, and only the second one deletes:

1. The run is marked with ``files_expired_at``. From then on the cache does not offer its stages and it cannot be activated.
2. At least ``GRACE_SECONDS`` later, when every transaction that could still have taken a stage of it is long over, the
   references are checked again. If one has appeared, the mark is taken back; otherwise the files are deleted.
"""

from __future__ import annotations

import logging
from typing import Any

from af_common.db import Conn, Database
from af_common.settings import Settings
from af_pipeline.outage import is_outage
from af_pipeline.store import ArtifactStore

log = logging.getLogger("af.retention")
GRACE_SECONDS = 3600
BATCH = 20

_IN_USE = """(
  exists (select 1 from perception.active_run a where a.run_id = r.id)
  or exists (select 1 from perception.run u join perception.stage_run s on s.run_id = u.id
              where u.match_id = r.match_id and u.id <> r.id and u.files_expired_at is null
                and starts_with(s.artifact_prefix, 'runs/' || r.id || '/')))"""
# A finished run is old from the moment when another one was shown instead of it.
_OLD = """(
  (r.status in ('failed', 'canceled') and %(failed)s > 0 and r.finished_at < now() - make_interval(days => %(failed)s))
  or (r.status = 'succeeded' and %(old)s > 0 and now() - make_interval(days => %(old)s) > greatest(r.finished_at,
        (select a.activated_at from perception.active_run a where a.match_id = r.match_id))))"""


def _locked(conn: Conn, run_id: Any) -> dict[str, Any] | None:
    """The state is read by a separate statement after the lock: a statement that waited for the lock would still see the
    other tables as they were before."""
    if conn.execute("select 1 from perception.run where id = %s for update", [run_id]).fetchone() is None:
        return None  # the match was deleted
    return conn.execute(f"select r.files_expired_at, {_IN_USE} as in_use from perception.run r where r.id = %s",
                        [run_id]).fetchone()


def expire_runs(db: Database, s: Settings) -> int:
    with db.tx() as conn:
        found = conn.execute(f"select r.id from perception.run r where r.files_expired_at is null and {_OLD}"
                             f" and not {_IN_USE} order by r.finished_at limit {BATCH}",
                             {"failed": s.failed_run_files_keep_days, "old": s.old_run_files_keep_days}).fetchall()
    n = 0
    for row in found:
        with db.tx() as conn:
            run = _locked(conn, row["id"])
            if run and not run["in_use"]:
                conn.execute("update perception.run set files_expired_at = now() where id = %s", [row["id"]])
                n += 1
    return n


def remove_expired(db: Database, stores: list[ArtifactStore]) -> int:
    """One run whose files cannot be removed does not keep the others: it goes to the end of the line and is tried again after
    another ``GRACE_SECONDS``. The error is raised when the others are done, so that the job is reported as failing."""
    with db.tx() as conn:
        found = conn.execute("select id from perception.run where files_removed_at is null"
                             "   and files_expired_at < now() - make_interval(secs => %s)"
                             f" order by files_expired_at limit {BATCH}", [GRACE_SECONDS]).fetchall()
    n = 0
    failed: Exception | None = None
    for row in found:
        run_id = row["id"]
        with db.tx() as conn:
            run = _locked(conn, run_id)
            if run is None or run["files_expired_at"] is None:
                continue
            if run["in_use"]:
                conn.execute("update perception.run set files_expired_at = null where id = %s", [run_id])
                log.info("the files of an old run are used by another one and stay", extra={"run_id": str(run_id)})
                continue
        try:
            n_files = sum(st.delete_prefix(f"runs/{run_id}/") for st in stores)
        except Exception as e:  # noqa: BLE001 - see above
            if is_outage(e):
                raise  # the next run would wait for the same storage
            log.warning("the files of an old run were not removed", exc_info=True, extra={"run_id": str(run_id)})
            with db.tx() as conn:
                conn.execute("update perception.run set files_expired_at = now() where id = %s", [run_id])
            failed = e
            continue
        with db.tx() as conn:
            conn.execute("update perception.run set files_removed_at = now() where id = %s", [run_id])
        log.info("files of an old run removed", extra={"run_id": str(run_id), "n_files": n_files})
        n += 1
    if failed is not None:
        raise failed
    return n


def sweep_files(db: Database, s: Settings, stores: list[ArtifactStore]) -> None:
    try:
        remove_expired(db, stores)
    finally:  # marking needs only the database: a storage that is away does not stop it
        expire_runs(db, s)

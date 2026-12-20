"""Dispatcher: moves runs through the stage graph.

Does not depend on Celery: ``enqueue(stage_run_id, queue)`` is passed in from outside (in tests it is a direct call
to the runner). Each run is processed in one transaction under a row lock on run
(``for update skip locked``), so several dispatcher instances do not interfere with each other.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from af_common.db import Database
from af_common.settings import Settings
from af_contracts import RunStatus, StageStatus, deps_of, ready_stages
from af_pipeline import cache
from af_pipeline.config import effective_config
from af_pipeline.events import emit
from af_pipeline.stages.base import StageImpl
from af_pipeline.store import ArtifactStore

log = logging.getLogger("af.dispatcher")

Enqueue = Callable[[str, str], None]
ACTIVE = (RunStatus.PENDING.value, RunStatus.RUNNING.value, RunStatus.WAITING_FOR_INPUT.value)


class Dispatcher:
    def __init__(self, db: Database, store: ArtifactStore, settings: Settings,
                 impls: dict[str, StageImpl], enqueue: Enqueue) -> None:
        self.db, self.store, self.settings, self.impls, self.enqueue = db, store, settings, impls, enqueue

    def tick(self) -> int:
        """One pass over active runs; returns the number of stages sent to the queue."""
        with self.db.tx() as conn:
            run_ids = [r["id"] for r in conn.execute(
                "select id from perception.run where status = any(%s) order by created_at", [list(ACTIVE)])]
        queued = 0
        for rid in run_ids:
            to_enqueue = self._advance(rid)
            for sr_id, queue in to_enqueue:
                try:
                    self.enqueue(str(sr_id), queue)
                except Exception:  # noqa: BLE001 - the stage stays queued, the watchdog moves it back to pending
                    log.exception("enqueue failed", extra={"stage_run_id": str(sr_id)})
            queued += len(to_enqueue)
        return queued

    # ------------------------------------------------------------------ one run
    def _advance(self, run_id: Any) -> list[tuple[Any, str]]:
        to_enqueue: list[tuple[Any, str]] = []
        with self.db.tx() as conn:
            run = conn.execute(
                "select * from perception.run where id = %s and status = any(%s) for update skip locked",
                [run_id, list(ACTIVE)]).fetchone()
            if run is None:
                return []
            match = conn.execute("select * from core.match where id = %s", [run["match_id"]]).fetchone()
            config = effective_config(run["config"], run["match_id"])
            while True:  # cache hits unlock the next stages within this same pass
                rows = {r["stage"]: r for r in conn.execute(
                    "select * from perception.stage_run where run_id = %s", [run_id])}
                ready = ready_stages({s: r["status"] for s, r in rows.items()})
                progressed = False
                for stage in ready:
                    if self._schedule(conn, run, match, config, rows, stage, to_enqueue):
                        progressed = True
                if not progressed:
                    break
            self._refresh_run(conn, run)
        return to_enqueue

    def _schedule(self, conn: psycopg.Connection, run: dict, match: dict, config: dict,
                  rows: dict, stage: str, to_enqueue: list) -> bool:
        """True if the stage finished right here (cache) and the graph must be recalculated."""
        impl = self.impls[stage]
        sr = rows[stage]
        dep_hashes = {d: rows[d]["output_hash"] or "" for d in deps_of(stage)}
        key = cache.compute_cache_key(impl, config, dep_hashes, impl.external_inputs(conn, run))
        hit = cache.find_hit(conn, run["match_id"], stage, key)
        if hit is not None and cache.artifact_complete(self.store, hit["artifact_prefix"]):
            ok = conn.execute(
                "update perception.stage_run set status='succeeded', gate=%s, cache_key=%s, input_hashes=%s,"
                " output_hash=%s, artifact_prefix=%s, reused_from=%s, progress=1, quality=%s,"
                " started_at=now(), finished_at=now() where id=%s and status='pending' returning id",
                [hit["gate"], key, Jsonb(dep_hashes), hit["output_hash"],
                 hit["artifact_prefix"], hit["id"], Jsonb(hit["quality"]), sr["id"]],
            ).fetchone()
            if ok:
                if impl.db_outputs:
                    ops = impl.build_db_ops(run, match, cache.load_files(self.store, hit["artifact_prefix"]))
                    if ops:
                        ops(conn)
                emit(conn, run["id"], "stage.finished", stage, {"cached": True})
                return True
            return False
        upd = conn.execute(
            "update perception.stage_run set status='queued', cache_key=%s, input_hashes=%s, queued_at=now()"
            " where id=%s and status='pending' returning id, queue",
            [key, Jsonb(dep_hashes), sr["id"]]).fetchone()
        if upd:
            emit(conn, run["id"], "stage.queued", stage, {"queue": upd["queue"]})
            to_enqueue.append((upd["id"], upd["queue"]))
        return False

    def _refresh_run(self, conn: psycopg.Connection, run: dict) -> None:
        rid = run["id"]
        st = [r["status"] for r in conn.execute("select status from perception.stage_run where run_id=%s", [rid])]
        S = StageStatus
        if S.FAILED in st:
            conn.execute("update perception.stage_run set status='canceled' where run_id=%s"
                         " and status in ('pending','queued','waiting_for_input')", [rid])
            err = conn.execute("select stage, error from perception.stage_run where run_id=%s and status='failed'"
                               " limit 1", [rid]).fetchone()
            conn.execute("update perception.run set status='failed', finished_at=now() where id=%s", [rid])
            emit(conn, rid, "run.failed", err["stage"], {"error": err["error"]})
            return
        if all(s == S.SUCCEEDED for s in st):
            conn.execute("update perception.run set status='succeeded', finished_at=now() where id=%s", [rid])
            # the first successful run of a match becomes active automatically
            conn.execute("select perception.activate_run(%s, %s, 'auto')", [run["match_id"], rid])
            emit(conn, rid, "run.finished", None, {})
            return
        busy = any(s in (S.QUEUED, S.RUNNING) for s in st)
        waiting = any(s == S.WAITING_FOR_INPUT for s in st)
        started = any(s != S.PENDING for s in st)
        new = run["status"]
        if waiting and not busy:
            new = RunStatus.WAITING_FOR_INPUT.value
        elif started:
            new = RunStatus.RUNNING.value
        if new != run["status"]:
            conn.execute("update perception.run set status=%s, started_at=coalesce(started_at, now())"
                         " where id=%s", [new, rid])
            if run["status"] == RunStatus.PENDING.value:
                emit(conn, rid, "run.started", None, {})
            if new == RunStatus.WAITING_FOR_INPUT.value:
                s = conn.execute("select stage, needs_input from perception.stage_run where run_id=%s"
                                 " and status='waiting_for_input' limit 1", [rid]).fetchone()
                emit(conn, rid, "run.needs_input", s["stage"], s["needs_input"] or {})

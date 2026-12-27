"""Engine test helpers: run the dispatcher and runner directly, without Celery."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field

from af_common.db import Database
from af_common.hashing import stable_hash
from af_common.ids import new_id
from af_common.runs import create_run
from af_common.settings import Settings
from af_pipeline.dispatcher import Dispatcher
from af_pipeline.runner import StageRunner
from af_pipeline.stages import registry
from af_pipeline.store import LocalStore
from af_pipeline.watchdog import Watchdog
from af_sports import plugin_version, sync_registry

TERMINAL = ("succeeded", "failed", "canceled")


@dataclass
class Engine:
    db: Database
    store: LocalStore
    settings: Settings
    disp: Dispatcher
    runner: StageRunner
    queued: list
    agent_dbs: list = field(default_factory=list)

    def db_agent(self) -> Database:
        """Pool of the agent_ro role for the same database."""
        if not self.agent_dbs:
            self.agent_dbs.append(Database(self.settings.database_url.replace("pipeline_rw", "agent_ro"),
                                           min_size=1, max_size=2))
            self.agent_dbs[0].open()
        return self.agent_dbs[0]

    def close(self) -> None:
        # the database is shared by the tests: a run left active would be picked up by the watchdog of the next one
        with self.db.tx() as conn:
            conn.execute("select perception.cancel_run(id) from perception.run"
                         " where status in ('pending', 'running', 'waiting_for_input')")
        for d in (*self.agent_dbs, self.db):
            d.close()


def make_engine(pg, tmp_path, **overrides) -> Engine:
    s = Settings(database_url=pg("pipeline_rw"), artifact_root=str(tmp_path / "artifacts"),
                 **({"heartbeat_interval_seconds": 0.2, "heartbeat_timeout_seconds": 1.0, "queued_timeout_seconds": 1.0,
                     "mock_stages": True, "stage_retry_base_seconds": 0} | overrides))
    db = Database(s.database_url, min_size=1, max_size=6)
    db.open()
    with db.tx() as conn:
        sync_registry(conn)
    store = LocalStore(s.artifact_root)
    impls = registry(True)
    queued: list = []
    disp = Dispatcher(db, store, s, impls, lambda sr, q, limit: queued.append((sr, q)))
    return Engine(db, store, s, disp, StageRunner(db, store, s, impls, worker_id="test"), queued)


def seed_match(pg, *, sport: str = "football", ready_video: bool = True, consent: bool = True) -> uuid.UUID:
    """Match with a ready video, created via the api_rw role (as the API does)."""
    import psycopg

    mid = new_id()
    with psycopg.connect(pg("api_rw"), autocommit=True) as c:
        c.execute("insert into core.match (id, sport, title, pitch_length_cm, pitch_width_cm)"
                  " values (%s,%s,%s,10500,6800)", [mid, sport, "test match"])
        c.execute("insert into core.match_team (match_id, side, name, is_ours) values (%s,'A','Home',true),"
                  " (%s,'B','Away',false)", [mid, mid])
        if consent:
            c.execute("insert into core.consent_record (match_id, terms_version, scope, accepted_by)"
                      " values (%s,'v1','{filming,processing}','Coach')", [mid])
        if ready_video:
            aid = new_id()
            c.execute("insert into core.video_asset (id, match_id, s3_key, size_bytes, sha256, status, duration_ms)"
                      " values (%s,%s,%s,1000,%s,'ready',600000)",
                      [aid, mid, f"matches/{mid}/video/{aid}.bin", stable_hash(str(mid))])
    return mid


def new_run(eng: Engine, match_id, **overrides) -> uuid.UUID:
    with eng.db.tx() as conn:
        return create_run(conn, match_id=match_id, overrides=overrides, plugin_version=plugin_version(),
                          pipeline_version="test")


def run_status(eng: Engine, run_id) -> str:
    with eng.db.tx() as conn:
        return conn.execute("select status from perception.run where id=%s", [run_id]).fetchone()["status"]


def stage_statuses(eng: Engine, run_id) -> dict[str, str]:
    with eng.db.tx() as conn:
        return {r["stage"]: r["status"] for r in conn.execute(
            "select stage, status from perception.stage_run where run_id=%s", [run_id])}


def drive(eng: Engine, run_id, max_rounds: int = 200) -> str:
    """Run the dispatcher and runner while there is work. Returns the final run status."""
    eng.queued.clear()
    for _ in range(max_rounds):
        eng.disp.tick()
        batch = list(eng.queued)
        eng.queued.clear()
        if not batch:
            break
        for sr_id, _queue in batch:
            eng.runner.run_stage(str(sr_id))
    return run_status(eng, run_id)


def stage_run_id(eng: Engine, run_id, stage: str) -> str:
    """The dispatcher ticks every active run in the database, so tests must not pick from the shared queue."""
    with eng.db.tx() as conn:
        return str(conn.execute("select id from perception.stage_run where run_id=%s and stage=%s",
                                [run_id, stage]).fetchone()["id"])


def sweep(db: Database, settings: Settings) -> dict[str, int]:
    """What the watchdog does with stages that stay silent while it watches them for as long as it has to."""
    now = [0.0]
    dog = Watchdog(db, settings, clock=lambda: now[0])
    first = dog.sweep()
    now[0] += settings.heartbeat_timeout_seconds
    second = dog.sweep()
    return {k: first[k] + second[k] for k in first}

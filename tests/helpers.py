"""Помощники для тестов движка: прямой запуск диспетчера и раннера без Celery."""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from af_common.db import Database
from af_common.hashing import stable_hash
from af_common.ids import new_id
from af_common.runs import create_run
from af_common.settings import Settings
from af_pipeline.dispatcher import Dispatcher
from af_pipeline.runner import StageRunner
from af_pipeline.stages import registry
from af_pipeline.store import LocalStore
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


def make_engine(pg, tmp_path, **overrides) -> Engine:
    s = Settings(database_url=pg("pipeline_rw"), artifact_root=str(tmp_path / "artifacts"),
                 heartbeat_interval_seconds=0.2, heartbeat_timeout_seconds=1.0,
                 queued_timeout_seconds=1.0, mock_stages=True, **overrides)
    db = Database(s.database_url, min_size=1, max_size=6)
    db.open()
    with db.tx() as conn:
        sync_registry(conn)
    store = LocalStore(s.artifact_root)
    impls = registry(True)
    queued: list = []
    disp = Dispatcher(db, store, s, impls, lambda sr, q: queued.append((sr, q)))
    return Engine(db, store, s, disp, StageRunner(db, store, s, impls, worker_id="test"), queued)


def seed_match(pg, *, sport: str = "football", ready_video: bool = True) -> uuid.UUID:
    """Матч с готовым видео, созданный ролью api_rw (как это делает API)."""
    import psycopg

    mid = new_id()
    with psycopg.connect(pg("api_rw"), autocommit=True) as c:
        c.execute("insert into core.match (id, sport, title, pitch_length_cm, pitch_width_cm)"
                  " values (%s,%s,%s,10500,6800)", [mid, sport, "test match"])
        c.execute("insert into core.match_team (match_id, side, name, is_ours) values (%s,'A','Home',true),"
                  " (%s,'B','Away',false)", [mid, mid])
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


def drive(eng: Engine, run_id, max_rounds: int = 100) -> str:
    """Крутить диспетчер и раннер, пока есть работа. Возвращает итоговый статус прогона."""
    for _ in range(max_rounds):
        eng.queued.clear()
        n = eng.disp.tick()
        batch = list(eng.queued)
        for sr_id, _queue in batch:
            eng.runner.run_stage(str(sr_id))
        if n == 0 and not batch:
            # возможны стадии, вернувшиеся в pending после повтора: ещё один тик решит
            eng.disp.tick()
            if not eng.queued:
                break
    return run_status(eng, run_id)

from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, field_validator

from af_api.errors import ApiError
from af_api.idempotency import run_idempotent
from af_api.routes.matches import get_match_or_404
from af_api.security import Principal, admin_only, current_principal
from af_common.runs import create_run
from af_contracts import TERMINAL_KINDS, ErrorCode
from af_sports import plugin_version

router = APIRouter(prefix="/v1", tags=["runs"])
ALLOWED_OVERRIDES = {"analysis_fps", "chunk_ms", "mock"}


class RunIn(BaseModel):
    label: str | None = Field(default=None, max_length=100)
    overrides: dict[str, Any] = Field(default_factory=dict)

    @field_validator("overrides")
    @classmethod
    def _keys(cls, v):
        bad = set(v) - ALLOWED_OVERRIDES
        if bad:
            raise ValueError(f"unknown override keys: {sorted(bad)}")
        return v


class CalPoint(BaseModel):
    image: tuple[float, float]
    pitch: tuple[float, float]


class CalibrationIn(BaseModel):
    t_ms: int = Field(ge=0)
    points: list[CalPoint] = Field(min_length=4, max_length=12)


def _run_or_404(conn, p: Principal, run_id: uuid.UUID):
    run = conn.execute("select * from perception.run where id=%s", [run_id]).fetchone()
    if not run or not p.can_access(run["match_id"]):
        raise ApiError(ErrorCode.NOT_FOUND)
    return run


def _run_json(run: dict) -> dict:
    return {"id": str(run["id"]), "match_id": str(run["match_id"]), "status": run["status"],
            "purpose": run["purpose"], "label": run["label"], "warnings": run["warnings"],
            "created_at": run["created_at"], "started_at": run["started_at"], "finished_at": run["finished_at"]}


def _stages_json(conn, run_id) -> list[dict]:
    rows = conn.execute(
        "select stage, status, gate, queue, attempt, failures, progress, needs_input, error,"
        " (reused_from is not null) as cached from perception.stage_run where run_id=%s", [run_id]).fetchall()
    from af_contracts import STAGES
    order = {s: i for i, s in enumerate(STAGES)}
    out = []
    for r in sorted(rows, key=lambda r: order[r["stage"]]):
        err = r["error"] or {}
        out.append({**{k: r[k] for k in ("stage", "status", "gate", "queue", "attempt", "progress",
                                         "needs_input", "cached")},
                    "error_code": err.get("type")})
    return out


@router.post("/matches/{match_id}/runs", status_code=202)
def start_run(match_id: uuid.UUID, body: RunIn, request: Request, p: Principal = Depends(admin_only)):
    s = request.app.state.settings
    with request.app.state.db.tx() as conn:
        get_match_or_404(conn, p, match_id)

        def do():
            rid = create_run(conn, match_id=match_id, purpose="production", label=body.label,
                             overrides=body.overrides, plugin_version=plugin_version(),
                             pipeline_version=s.pipeline_version, max_active=s.max_active_runs_per_match)
            return 202, {"run_id": str(rid)}

        status, resp = run_idempotent(request, conn, p, f"POST /matches/{match_id}/runs",
                                      body.model_dump(), do)
    return JSONResponse(resp, status_code=status)


@router.get("/matches/{match_id}/runs")
def list_runs(match_id: uuid.UUID, request: Request, p: Principal = Depends(current_principal)):
    with request.app.state.db.tx(p.scope) as conn:
        get_match_or_404(conn, p, match_id)
        rows = conn.execute("select r.*, (a.run_id = r.id) as is_active from perception.run r"
                            " left join perception.active_run a on a.match_id = r.match_id"
                            " where r.match_id=%s order by r.created_at desc", [match_id]).fetchall()
    return {"items": [{**_run_json(r), "is_active": bool(r["is_active"])} for r in rows]}


@router.get("/runs/{run_id}")
def get_run(run_id: uuid.UUID, request: Request, p: Principal = Depends(current_principal)):
    with request.app.state.db.tx(p.scope) as conn:
        run = _run_or_404(conn, p, run_id)
        return {**_run_json(run), "stages": _stages_json(conn, run_id)}


@router.post("/runs/{run_id}/activate")
def activate(run_id: uuid.UUID, request: Request, p: Principal = Depends(admin_only)):
    with request.app.state.db.tx() as conn:
        run = _run_or_404(conn, p, run_id)
        conn.execute("select perception.activate_run(%s, %s, 'manual')", [run["match_id"], run_id])
        conn.execute("insert into core.audit_log (actor, action, match_id, details) values (%s,'run.activate',%s,%s)",
                     [p.subject, run["match_id"], json.dumps({"run_id": str(run_id)})])
    return {"active_run_id": str(run_id)}


@router.post("/runs/{run_id}/cancel")
def cancel(run_id: uuid.UUID, request: Request, p: Principal = Depends(admin_only)):
    with request.app.state.db.tx() as conn:
        _run_or_404(conn, p, run_id)
        ok = conn.execute("select perception.cancel_run(%s) as ok", [run_id]).fetchone()["ok"]
    if not ok:
        raise ApiError(ErrorCode.CONFLICT, {"reason": "run_not_active"})
    return {"status": "canceled"}


@router.post("/matches/{match_id}/calibration", status_code=202)
def submit_calibration(match_id: uuid.UUID, body: CalibrationIn, request: Request,
                       p: Principal = Depends(admin_only)):
    with request.app.state.db.tx() as conn:
        get_match_or_404(conn, p, match_id)
        waiting = conn.execute(
            "select r.id from perception.run r join perception.stage_run s on s.run_id = r.id"
            " where r.match_id=%s and s.stage='calibrate' and s.status='waiting_for_input'",
            [match_id]).fetchall()
        if not waiting:
            raise ApiError(ErrorCode.NO_INPUT_EXPECTED)
        conn.execute("insert into core.manual_calibration (match_id, t_ms, points, author) values (%s,%s,%s,%s)",
                     [match_id, body.t_ms, json.dumps([x.model_dump() for x in body.points]), p.subject])
        for r in waiting:
            conn.execute("select perception.provide_input(%s, 'calibrate')", [r["id"]])
    return {"resumed_runs": [str(r["id"]) for r in waiting]}


# ----------------------------------------------------------------------------- SSE
def _sse(kind: str, data: dict, event_id: int | None = None) -> str:
    head = f"id: {event_id}\n" if event_id is not None else ""
    return f"{head}event: {kind}\ndata: {json.dumps(data, default=str, ensure_ascii=False)}\n\n"


class RunEventHub:
    """One poller per api process instead of one DB poll per SSE client.

    Subscribers register a run id and get an ``asyncio.Event`` that fires when that run has a new
    ``run_event`` row. The poller asks the DB for the newest event id of all watched runs in ONE query
    per second, and a client touches the DB only when something actually happened.
    """

    def __init__(self, db, interval: float = 1.0) -> None:
        self.db, self.interval = db, interval
        self._subs: dict[uuid.UUID, set[asyncio.Event]] = {}
        self._seen: dict[uuid.UUID, int] = {}
        self._task: asyncio.Task | None = None

    def _latest(self, run_ids: list[uuid.UUID]) -> dict[uuid.UUID, int]:
        with self.db.tx() as conn:
            return {r["run_id"]: r["m"] for r in conn.execute(
                "select run_id, max(id) as m from perception.run_event where run_id = any(%s) group by run_id",
                [run_ids])}

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self.interval)
            watched = list(self._subs)
            if not watched:
                continue
            try:
                latest = await asyncio.to_thread(self._latest, watched)
            except Exception:  # noqa: BLE001 - transient DB failure: clients keep waiting, next tick retries
                continue
            for rid, m in latest.items():
                if m > self._seen.get(rid, 0):
                    self._seen[rid] = m
                    for ev in self._subs.get(rid, ()):
                        ev.set()

    def subscribe(self, run_id: uuid.UUID) -> asyncio.Event:
        loop = asyncio.get_running_loop()
        if self._task is None or self._task.done() or self._task.get_loop() is not loop:
            self._task = loop.create_task(self._loop())
        ev = asyncio.Event()
        self._subs.setdefault(run_id, set()).add(ev)
        return ev

    def unsubscribe(self, run_id: uuid.UUID, ev: asyncio.Event) -> None:
        subs = self._subs.get(run_id)
        if subs:
            subs.discard(ev)
            if not subs:
                del self._subs[run_id]
                self._seen.pop(run_id, None)


def _hub(request: Request) -> RunEventHub:
    hub = getattr(request.app.state, "run_hub", None)
    if hub is None:
        hub = request.app.state.run_hub = RunEventHub(request.app.state.db)
    return hub


@router.get("/runs/{run_id}/events")
async def run_events(run_id: uuid.UUID, request: Request, p: Principal = Depends(current_principal)):
    db = request.app.state.db
    raw = request.headers.get("last-event-id")
    last_id = int(raw) if raw and raw.isdigit() else None

    def check_and_snapshot():
        with db.tx() as conn:
            # one consistent snapshot: status and max event id are read in one transaction
            # (SET TRANSACTION is only allowed as the first statement, so no set_config scope here)
            conn.execute("set transaction isolation level repeatable read")
            run = _run_or_404(conn, p, run_id)
            mx = conn.execute("select coalesce(max(id),0) as m from perception.run_event where run_id=%s",
                              [run_id]).fetchone()["m"]
            return {"run": _run_json(run), "stages": _stages_json(conn, run_id), "last_event_id": mx}

    def poll(after: int):
        with db.tx() as conn:
            return conn.execute(
                "select id, kind, stage, payload, at from perception.run_event where run_id=%s and id > %s"
                " order by id limit 200", [run_id, after]).fetchall()

    snap = await asyncio.to_thread(check_and_snapshot)  # 404 before the stream starts
    terminal_status = snap["run"]["status"] in ("succeeded", "failed", "canceled")

    async def gen():
        cursor = last_id if last_id is not None else snap["last_event_id"]
        if last_id is None:
            yield _sse("run.snapshot", snap)
            if terminal_status:
                return
        hub = _hub(request)
        ev = hub.subscribe(run_id)
        deadline, last_ping = time.monotonic() + 6 * 3600, time.monotonic()
        try:
            while time.monotonic() < deadline:
                if await request.is_disconnected():
                    return
                ev.clear()
                # the first pass always reads: events between the snapshot and the subscription are not signalled
                events = await asyncio.to_thread(poll, cursor)
                for e in events:
                    cursor = e["id"]
                    yield _sse(e["kind"], {"stage": e["stage"], "payload": e["payload"], "at": e["at"]}, e["id"])
                    if e["kind"] in TERMINAL_KINDS:
                        return
                if events:
                    continue
                try:
                    await asyncio.wait_for(ev.wait(), timeout=5.0)
                except TimeoutError:
                    if time.monotonic() - last_ping > 15:
                        last_ping = time.monotonic()
                        yield ": ping\n\n"
        finally:
            hub.unsubscribe(run_id, ev)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

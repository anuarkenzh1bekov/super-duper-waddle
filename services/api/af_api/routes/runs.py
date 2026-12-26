from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from itertools import combinations
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, model_validator

from af_api import schemas
from af_api.errors import ApiError
from af_api.idempotency import run_idempotent
from af_api.routes.matches import get_match_or_404
from af_api.security import Principal, admin_only, current_principal, resolve_principal
from af_common.runs import create_run
from af_contracts import STAGES, TERMINAL_KINDS, TERMINAL_RUN_STATUSES, ErrorCode, RunOverrides
from af_sports import plugin_version

router = APIRouter(prefix="/v1", tags=["runs"])
log = logging.getLogger("af.sse")

SSE_WAIT_S = 5.0  # how long a stream sleeps without news
SSE_RECHECK_S = 15.0  # how often an open stream checks that access was not taken away
SSE_MAX_S = 6 * 3600


class RunIn(BaseModel):
    label: str | None = Field(default=None, max_length=100)
    overrides: RunOverrides = Field(default_factory=RunOverrides)


Coord = Annotated[float, Field(allow_inf_nan=False, ge=-100_000, le=100_000)]


class CalPoint(BaseModel):
    image: tuple[Coord, Coord]  # pixels of the frame
    pitch: tuple[Coord, Coord]  # centimetres on the field


def _general_position(pts: list[tuple[float, float]]) -> bool:
    """No three of the four points lie on one line (or are the same point)."""
    for a, b, c in combinations(pts, 3):
        area = abs((b[0] - a[0]) * (c[1] - a[1]) - (c[0] - a[0]) * (b[1] - a[1]))
        longest = max((p[0] - q[0]) ** 2 + (p[1] - q[1]) ** 2 for p, q in ((a, b), (b, c), (a, c)))
        if area <= 0.01 * longest:  # thinner than 1% of its length
            return False
    return True


class CalibrationIn(BaseModel):
    t_ms: int = Field(ge=0, le=24 * 3600_000)
    points: list[CalPoint] = Field(min_length=4, max_length=12)

    @model_validator(mode="after")
    def _usable(self):
        if not any(_general_position([p.image for p in four]) and _general_position([p.pitch for p in four])
                   for four in combinations(self.points, 4)):
            raise ValueError("four points are needed, no three of them on one line")
        return self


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
    order = {s: i for i, s in enumerate(STAGES)}
    out = []
    for r in sorted(rows, key=lambda r: order[r["stage"]]):
        err = r["error"] or {}
        out.append({**{k: r[k] for k in ("stage", "status", "gate", "queue", "attempt", "failures", "progress",
                                         "needs_input", "cached")},
                    "error_code": err.get("type")})
    return out


@router.post("/matches/{match_id}/runs", status_code=202, response_model=schemas.RunCreated)
def start_run(match_id: uuid.UUID, body: RunIn, request: Request, p: Principal = Depends(admin_only)):
    s = request.app.state.settings
    overrides = body.overrides.model_dump(exclude_unset=True)
    if body.overrides.mock.fail is not None and not s.allow_failure_injection:
        raise ApiError(ErrorCode.VALIDATION, {"field": "overrides.mock.fail"})
    with request.app.state.db.tx() as conn:
        get_match_or_404(conn, p, match_id)

        def do():
            rid = create_run(conn, match_id=match_id, purpose="production", label=body.label,
                             overrides=overrides, plugin_version=plugin_version(),
                             pipeline_version=s.pipeline_version, max_active=s.max_active_runs_per_match)
            return 202, {"run_id": str(rid)}

        status, resp = run_idempotent(request, conn, p, f"POST /matches/{match_id}/runs",
                                      {"label": body.label, "overrides": overrides}, do)
    return JSONResponse(resp, status_code=status)


@router.get("/matches/{match_id}/runs", response_model=schemas.RunList)
def list_runs(match_id: uuid.UUID, request: Request, p: Principal = Depends(current_principal)):
    with request.app.state.db.tx(p.scope) as conn:
        get_match_or_404(conn, p, match_id)
        rows = conn.execute("select r.*, (a.run_id = r.id) as is_active from perception.run r"
                            " left join perception.active_run a on a.match_id = r.match_id"
                            " where r.match_id=%s order by r.created_at desc", [match_id]).fetchall()
    return {"items": [{**_run_json(r), "is_active": bool(r["is_active"])} for r in rows]}


@router.get("/runs/{run_id}", response_model=schemas.RunOut)
def get_run(run_id: uuid.UUID, request: Request, p: Principal = Depends(current_principal)):
    with request.app.state.db.tx(p.scope) as conn:
        run = _run_or_404(conn, p, run_id)
        return {**_run_json(run), "stages": _stages_json(conn, run_id)}


@router.post("/runs/{run_id}/activate", response_model=schemas.RunActivated)
def activate(run_id: uuid.UUID, request: Request, p: Principal = Depends(admin_only)):
    with request.app.state.db.tx() as conn:
        run = _run_or_404(conn, p, run_id)
        conn.execute("select perception.activate_run(%s, %s, 'manual')", [run["match_id"], run_id])
        conn.execute("insert into core.audit_log (actor, action, match_id, details) values (%s,'run.activate',%s,%s)",
                     [p.subject, run["match_id"], json.dumps({"run_id": str(run_id)})])
        # corrections of the previous run were moved to this one; those without a matching event need a look
        carried = conn.execute(
            "select count(*) filter (where match_status='applied') as applied,"
            " count(*) filter (where match_status='unmatched') as unmatched from core.correction"
            " where run_id=%s and reverted_at is null", [run_id]).fetchone()
    return {"active_run_id": str(run_id), "corrections": carried}


@router.post("/runs/{run_id}/cancel", response_model=schemas.Status)
def cancel(run_id: uuid.UUID, request: Request, p: Principal = Depends(admin_only)):
    with request.app.state.db.tx() as conn:
        _run_or_404(conn, p, run_id)
        ok = conn.execute("select perception.cancel_run(%s) as ok", [run_id]).fetchone()["ok"]
    if not ok:
        raise ApiError(ErrorCode.CONFLICT, {"reason": "run_not_active"})
    return {"status": "canceled"}


@router.post("/matches/{match_id}/calibration", status_code=202, response_model=schemas.RunsResumed)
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
        self._failing = False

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
                if not self._failing:  # said once, not every second
                    log.warning("live updates are paused: run events cannot be read", exc_info=True,
                                extra={"n_watched_runs": len(watched)})
                self._failing = True
                continue
            if self._failing:
                self._failing = False
                log.info("live updates work again")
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


def _last_event_id(request: Request) -> int | None:
    raw = request.headers.get("last-event-id", "")
    return min(int(raw), 2**63 - 1) if raw.isascii() and raw.isdigit() and len(raw) <= 100 else None


@router.get("/runs/{run_id}/events", response_class=StreamingResponse)
async def run_events(run_id: uuid.UUID, request: Request, p: Principal = Depends(current_principal)):
    """Server-sent events: a snapshot, then every event of the run until it ends. ``Last-Event-ID`` resumes."""
    db = request.app.state.db
    last_id = _last_event_id(request)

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
        """(is the run over, new events). The status is read first: the final event is committed together with it,
        so "over and nothing new" means that the client has seen everything."""
        with db.tx() as conn:
            run = conn.execute("select status from perception.run where id=%s", [run_id]).fetchone()
            events = conn.execute(
                "select id, kind, stage, payload, at from perception.run_event where run_id=%s and id > %s"
                " order by id limit 200", [run_id, after]).fetchall()
        return run is None or run["status"] in TERMINAL_RUN_STATUSES, events

    def still_allowed() -> bool:
        now_p = resolve_principal(request)
        return now_p is not None and now_p.can_access(snap["run"]["match_id"])

    snap = await asyncio.to_thread(check_and_snapshot)  # 404 before the stream starts

    async def gen():
        cursor = last_id if last_id is not None else snap["last_event_id"]
        if last_id is None:
            yield _sse("run.snapshot", snap)
            if snap["run"]["status"] in TERMINAL_RUN_STATUSES:
                return
        hub = _hub(request)
        ev = hub.subscribe(run_id)
        opened = checked = last_ping = time.monotonic()
        try:
            while time.monotonic() - opened < SSE_MAX_S:
                if await request.is_disconnected():
                    return
                if time.monotonic() - checked >= SSE_RECHECK_S:
                    checked = time.monotonic()
                    if not await asyncio.to_thread(still_allowed):
                        log.info("event stream closed: the session or the link is no longer valid")
                        return
                ev.clear()
                # the first pass always reads: events between the snapshot and the subscription are not signalled
                over, events = await asyncio.to_thread(poll, cursor)
                for e in events:
                    cursor = e["id"]
                    yield _sse(e["kind"], {"stage": e["stage"], "payload": e["payload"], "at": e["at"]}, e["id"])
                    if e["kind"] in TERMINAL_KINDS:
                        return
                if events:
                    continue
                if over:
                    return
                try:
                    await asyncio.wait_for(ev.wait(), timeout=SSE_WAIT_S)
                except TimeoutError:
                    if time.monotonic() - last_ping > 15:
                        last_ping = time.monotonic()
                        yield ": ping\n\n"
        except Exception:  # noqa: BLE001 - the browser reconnects with Last-Event-ID and loses nothing
            log.warning("event stream interrupted, the client will reconnect", exc_info=True,
                        extra={"run_id": str(run_id), "last_event_id": cursor})
        finally:
            hub.unsubscribe(run_id, ev)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

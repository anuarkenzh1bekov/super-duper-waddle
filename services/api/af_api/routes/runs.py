from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Callable
from itertools import combinations
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, model_validator
from starlette.types import Receive, Scope, Send

from af_api import schemas
from af_api.errors import ApiError
from af_api.idempotency import run_idempotent
from af_api.paging import after_time, page
from af_api.ratelimit import client_ip, limited
from af_api.repo import audit, corrections, runs
from af_api.routes.matches import get_match_or_404
from af_api.routing import RepeatingRoute
from af_api.security import Principal, admin_only, current_principal, resolve_principal
from af_common.runs import create_run
from af_contracts import STAGES, TERMINAL_KINDS, TERMINAL_RUN_STATUSES, ErrorCode, RunEventKind, RunOverrides
from af_sports import plugin_version

router = APIRouter(prefix="/v1", tags=["runs"], route_class=RepeatingRoute)
log = logging.getLogger("af.sse")

SSE_WAIT_S = 5.0  # how long a stream sleeps without news
SSE_RECHECK_S = 15.0  # how often an open stream checks that access was not taken away
SSE_MAX_S = 6 * 3600
# every open stream asks the database each few seconds, so one visitor cannot open as many as he likes
SSE_PER_VISITOR = 10
SSE_TOTAL = 300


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
    run = runs.get(conn, run_id)
    if not run or not p.can_access(run["match_id"]):
        raise ApiError(ErrorCode.NOT_FOUND)
    return run


def _run_json(run: dict, guest: bool = False) -> dict:
    """A guest sees the status, the progress and whether the data is made up. How the run is made (its label, purpose,
    warnings) stays with the admin."""
    out = {"id": str(run["id"]), "match_id": str(run["match_id"]), "status": run["status"],
           "created_at": run["created_at"], "started_at": run["started_at"], "finished_at": run["finished_at"],
           "synthetic": run["synthetic"]}
    if guest:
        return {**out, "purpose": None, "label": None, "warnings": None}
    return {**out, "purpose": run["purpose"], "label": run["label"], "warnings": run["warnings"]}


def _stages_json(conn, run_id, guest: bool = False) -> list[dict]:
    order = {s: i for i, s in enumerate(STAGES)}
    out = []
    for r in sorted(runs.stages(conn, run_id), key=lambda r: order[r["stage"]]):
        if guest:
            out.append({"stage": r["stage"], "status": r["status"], "progress": r["progress"], "gate": None,
                        "queue": None, "attempt": None, "failures": None, "needs_input": None, "cached": None,
                        "error_code": None})
            continue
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
            audit.record(conn, p.subject, "run.start", match_id, run_id=rid)
            return 202, {"run_id": str(rid)}

        status, resp = run_idempotent(request, conn, p, f"POST /matches/{match_id}/runs",
                                      {"label": body.label, "overrides": overrides}, do)
    return JSONResponse(resp, status_code=status)


@router.get("/matches/{match_id}/runs", response_model=schemas.RunList)
def list_runs(match_id: uuid.UUID, request: Request, p: Principal = Depends(current_principal),
              limit: int = Query(50, ge=1, le=200), cursor: str | None = None):
    before = after_time(cursor)
    with request.app.state.db.tx(p.scope_for(match_id)) as conn:
        get_match_or_404(conn, p, match_id)
        rows = runs.of_match(conn, match_id, before=before, limit=limit + 1)
    out = page(rows, limit, "created_at", "id")
    return {**out, "items": [{**_run_json(r, guest=not p.is_admin), "is_active": bool(r["is_active"])}
                             for r in out["items"]]}


@router.get("/runs/{run_id}", response_model=schemas.RunOut)
def get_run(run_id: uuid.UUID, request: Request, p: Principal = Depends(current_principal)):
    # the run and its stages are read from perception tables, not from read.*: no scope is needed here
    with request.app.state.db.tx() as conn:
        run = _run_or_404(conn, p, run_id)
        return {**_run_json(run, guest=not p.is_admin), "stages": _stages_json(conn, run_id, guest=not p.is_admin)}


@router.post("/runs/{run_id}/activate", response_model=schemas.RunActivated)
def activate(run_id: uuid.UUID, request: Request, p: Principal = Depends(admin_only)):
    with request.app.state.db.tx() as conn:
        run = _run_or_404(conn, p, run_id)
        runs.activate(conn, run["match_id"], run_id)
        audit.record(conn, p.subject, "run.activate", run["match_id"], run_id=run_id)
        # corrections of the previous run were moved to this one; those without a matching event need a look
        carried = corrections.carried_over(conn, run_id)
    return {"active_run_id": str(run_id), "corrections": carried}


@router.post("/runs/{run_id}/cancel", response_model=schemas.Status)
def cancel(run_id: uuid.UUID, request: Request, p: Principal = Depends(admin_only)):
    with request.app.state.db.tx() as conn:
        run = _run_or_404(conn, p, run_id)
        ok = runs.cancel(conn, run_id)
        if ok:
            audit.record(conn, p.subject, "run.cancel", run["match_id"], run_id=run_id)
    if not ok:
        raise ApiError(ErrorCode.CONFLICT, {"reason": "run_not_active"})
    return {"status": "canceled"}


@router.post("/matches/{match_id}/calibration", status_code=202, response_model=schemas.RunsResumed)
def submit_calibration(match_id: uuid.UUID, body: CalibrationIn, request: Request,
                       p: Principal = Depends(admin_only)):
    with request.app.state.db.tx() as conn:
        get_match_or_404(conn, p, match_id)
        waiting = runs.waiting_for_calibration(conn, match_id)
        runs.add_calibration(conn, match_id, t_ms=body.t_ms, points=[x.model_dump() for x in body.points],
                             author=p.subject)
        # a run can be canceled or get its points from another request after the list was read: only those that took them
        # count, and without any the points are not kept either
        resumed = [str(run_id) for run_id in waiting if runs.resume_calibration(conn, run_id)]
        if not resumed:
            raise ApiError(ErrorCode.NO_INPUT_EXPECTED)
        audit.record(conn, p.subject, "calibration.submit", match_id, run_ids=resumed)
    return {"resumed_runs": resumed}


# ----------------------------------------------------------------------------- SSE
def _sse(kind: str, data: dict, event_id: int | None = None) -> str:
    head = f"id: {event_id}\n" if event_id is not None else ""
    return f"{head}event: {kind}\ndata: {json.dumps(data, default=str, ensure_ascii=False)}\n\n"


class RunEventHub:
    """News about all watched runs from one query per second, however many clients are connected.

    Subscribers register a run id and get an ``asyncio.Event`` that fires when that run has a new ``run_event`` row, so
    a client sees it within a second. The signal is only a hint: every client also reads the database by itself every
    ``SSE_WAIT_S`` seconds, so a lost signal delays an event and never loses it.
    """

    def __init__(self, db, interval: float = 1.0) -> None:
        self.db, self.interval = db, interval
        self._subs: dict[uuid.UUID, set[asyncio.Event]] = {}
        self._seen: dict[uuid.UUID, int] = {}
        self._task: asyncio.Task | None = None
        self.open: Counter[str] = Counter()  # visitor -> streams
        self._failing = False

    def _latest(self, run_ids: list[uuid.UUID]) -> dict[uuid.UUID, int]:
        with self.db.tx() as conn:
            return runs.last_event_ids(conn, run_ids)

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self.interval)
            watched = list(self._subs)
            if not watched:
                continue
            try:
                latest = await asyncio.to_thread(self._latest, watched)
            except Exception:  # transient DB failure: clients keep waiting, next tick retries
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

    def full(self, visitor: str) -> bool:
        return self.open[visitor] >= SSE_PER_VISITOR or self.open.total() >= SSE_TOTAL

    def enter(self, visitor: str) -> Callable[[], None]:
        """Takes a place for a stream; the answer gives it back, once, however often it is called."""
        self.open[visitor] += 1
        taken = [visitor]

        def leave() -> None:
            if taken:
                self.open[taken.pop()] -= 1
                self.open += Counter()  # forgets the visitors who have none left
        return leave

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


class _Stream(StreamingResponse):
    """Gives its place back also when the client goes away before the first line: then the generator never starts, and
    nothing in it is executed."""

    def __init__(self, lines: AsyncIterator[str], leave: Callable[[], None]) -> None:
        super().__init__(lines, media_type="text/event-stream", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
        self._leave = leave

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._leave()


# how a run is made: failed attempts, warnings, manual input. A guest gets the progress and the status
ADMIN_KINDS = frozenset({RunEventKind.STAGE_RETRY, RunEventKind.STAGE_REQUEUED, RunEventKind.RUN_WARNING,
                         RunEventKind.RUN_INPUT_RECEIVED})


def _public(payload: dict, guest: bool) -> dict:
    """Guests of a share link watch runs too: they get the progress and the status and nothing about how the run is made.
    The text of an error can hold addresses, paths and file names, so it stays in the database and in the logs; the admin
    gets the type, the same as ``error_code`` of a stage."""
    if guest:
        return {k: payload[k] for k in ("progress", "status") if k in payload}
    if isinstance(payload.get("error"), dict):
        return {**payload, "error": {"type": payload["error"].get("type")}}
    return payload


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
    db, hub, visitor = request.app.state.db, _hub(request), f"{p.subject} {client_ip(request)}"
    if hub.full(visitor):
        raise limited(SSE_RECHECK_S)
    leave = hub.enter(visitor)  # before anything is awaited: requests that come together must see each other
    last_id = _last_event_id(request)
    guest = not p.is_admin

    def check_and_snapshot():
        with db.tx() as conn:
            runs.one_snapshot(conn)  # the status and the last event id must belong together
            run = _run_or_404(conn, p, run_id)
            return {"run": _run_json(run, guest=guest), "stages": _stages_json(conn, run_id, guest=guest),
                    "last_event_id": runs.last_event_id(conn, run_id)}

    def poll(after: int):
        """(is the run over, new events). The status is read first: the final event is committed together with it,
        so "over and nothing new" means that the client has seen everything."""
        with db.tx() as conn:
            run = runs.get(conn, run_id)
            events = runs.events_after(conn, run_id, after)
        return run is None or run["status"] in TERMINAL_RUN_STATUSES, events

    def still_allowed() -> bool:
        """The stream was opened as admin or as guest, and what it shows depends on that. An admin who has logged out may
        still be a guest of the match: that stream ends too, and the browser opens the one of a guest."""
        now_p = resolve_principal(request)
        return now_p is not None and now_p.can_access(snap["run"]["match_id"]) and (guest or now_p.is_admin)

    try:
        snap = await asyncio.to_thread(check_and_snapshot)  # 404 before the stream starts
    except BaseException:
        leave()
        raise

    async def gen():
        cursor = last_id if last_id is not None else snap["last_event_id"]
        if last_id is None:
            yield _sse("run.snapshot", snap)
            if snap["run"]["status"] in TERMINAL_RUN_STATUSES:
                return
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
                    if guest and e["kind"] in ADMIN_KINDS:
                        continue
                    yield _sse(e["kind"], {"stage": e["stage"], "payload": _public(e["payload"], guest), "at": e["at"]}, e["id"])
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
        except Exception:  # the browser reconnects with Last-Event-ID and loses nothing
            log.warning("event stream interrupted, the client will reconnect", exc_info=True,
                        extra={"run_id": str(run_id), "last_event_id": cursor})
        finally:
            hub.unsubscribe(run_id, ev)

    return _Stream(gen(), leave)

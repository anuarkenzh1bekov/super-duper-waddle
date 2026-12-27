"""Keeps the metrics of the active run in step with the corrections of the coach."""

from __future__ import annotations

import logging
import time
from typing import Any

from af_common.db import Database, one, set_scope
from af_common.jsonlog import log_context
from af_sports import event_metrics, get_sport

log = logging.getLogger("af.metrics")
MAX_EVIDENCE = 50
MAX_PAUSE_SECONDS = 600


def refresh_metrics(db: Database, failing: dict[Any, tuple[int, float]] | None = None, limit: int = 20) -> int:
    """Recompute event-based metrics of runs whose corrections changed. Returns how many runs were updated.

    ``failing`` is the memory of the caller between two passes: run id -> (failures in a row, when to try again). A run that
    fails waits longer and longer, so a few broken ones do not take the places of all the others."""
    failing = {} if failing is None else failing
    with db.tx() as conn:
        waiting = [r["run_id"] for r in conn.execute(
            "select f.run_id from perception.metrics_refresh f join perception.active_run a on a.run_id = f.run_id"
            " where f.done_version < f.version order by f.done_at nulls first, f.run_id")]
    for run_id in set(failing) - set(waiting):
        del failing[run_id]
    now = time.monotonic()
    done = 0
    for run_id in [r for r in waiting if r not in failing or failing[r][1] <= now][:limit]:
        with log_context(run_id=run_id):
            try:
                done += _refresh_one(db, run_id)
                failing.pop(run_id, None)
            except Exception:  # one broken match must not stop the others
                n = failing.get(run_id, (0, 0.0))[0] + 1
                pause = min(2 ** min(n, 10), MAX_PAUSE_SECONDS)
                failing[run_id] = (n, time.monotonic() + pause)
                log.exception("metrics were not recalculated after a correction; old values stay marked as pending, next"
                              " try in %d s", pause)
    return done


def _refresh_one(db: Database, run_id) -> bool:
    with db.tx() as conn:
        # The events below are those of the active run, so it must stay the active one until its metrics are written. Activating
        # takes the same lock. The run is looked up by a statement of its own, after the lock: a statement that waited for the
        # lock would still see the run that was active before.
        conn.execute("select core.lock_match(match_id, true) from perception.run where id=%s", [run_id])
        if conn.execute("select 1 from perception.active_run where run_id=%s", [run_id]).fetchone() is None:
            return False  # another run was activated meanwhile; this one stays marked and has its turn when it is shown again
        # the version is read before the events: a correction committed meanwhile leaves the run marked as pending
        row = conn.execute("select f.version, f.match_id, m.sport from perception.metrics_refresh f"
                           " join core.match m on m.id = f.match_id where f.run_id=%s and f.done_version < f.version"
                           " for update of f skip locked", [run_id]).fetchone()
        if row is None:
            return False
        set_scope(conn, [row["match_id"]])
        events = conn.execute("select event_id, type_code, team_side, outcome, attrs from read.events_effective"
                              " where match_id=%s order by t_ms, event_ref", [row["match_id"]]).fetchall()
        sport = get_sport(row["sport"])
        names = [m.name for m in sport.metrics if m.share is not None]
        conn.execute("update perception.metric set stale=true where run_id=%s and name = any(%s) and scope='team'"
                     " and period_no is null and t_start_ms is null", [run_id, names])
        for m in event_metrics(sport, events):
            row_id = conn.execute(
                "update perception.metric set value=%s, n_samples=%s, stale=false, computed_at=now()"
                " where run_id=%s and name=%s and scope='team' and team_side=%s and period_no is null"
                " and t_start_ms is null returning id",
                [m["value"], m["n_samples"], run_id, m["name"], m["team_side"]]).fetchone()
            if row_id is None:
                row_id = one(conn.execute(
                    "insert into perception.metric (run_id, match_id, name, scope, team_side, value, unit, n_samples)"
                    " values (%s,%s,%s,'team',%s,%s,%s,%s) returning id",
                    [run_id, row["match_id"], m["name"], m["team_side"], m["value"], m["unit"],
                     m["n_samples"]]))
            conn.execute("delete from perception.metric_evidence where metric_id=%s", [row_id["id"]])
            refs = [e["event_id"] for e in m["events"] if e["event_id"] is not None][:MAX_EVIDENCE]
            conn.execute("insert into perception.metric_evidence (metric_id, event_id) select %s, unnest(%s::bigint[])",
                         [row_id["id"], refs])
        conn.execute("update perception.metrics_refresh set done_version=%s, done_at=now() where run_id=%s",
                     [row["version"], run_id])
    log.info("metrics recalculated after a correction", extra={"n_events": len(events)})
    return True

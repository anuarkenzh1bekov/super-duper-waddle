"""Postgres backend for the agent tools.

Reads only the ``read.*`` views and the number of earlier comparisons, connected as ``agent_ro``. The match scope is set per transaction
through ``app.match_ids``, so a query that forgets its condition still cannot reach another match. It is a guard against
mistakes: the role may name any match itself, so whoever has its password can read them all. Each load runs
with a short statement timeout. Data is fetched once per backend instance and cached, because one
question runs several tools over the same match.
"""

from __future__ import annotations

import uuid
from typing import Any

from psycopg.types.json import Jsonb

from af_agent.model import Event, Period
from af_common.db import Database
from af_common.hashing import stable_hash

STATEMENT_TIMEOUT = "5s"


class PgBackend:
    def __init__(self, db: Database, match_id: uuid.UUID | str) -> None:
        self.db, self.match_id = db, str(match_id)
        self._ctx: dict[str, Any] | None = None
        self._events: list[Event] | None = None
        self._periods: list[Period] | None = None
        self._state: dict[tuple[str, int], dict[str, Any]] | None = None
        self._types: list[str] | None = None
        self._version: int | None = None

    def _q(self, sql: str, args: list | dict | None = None) -> list[dict[str, Any]]:
        with self.db.tx(self.match_id) as conn:
            conn.execute(f"set local statement_timeout = '{STATEMENT_TIMEOUT}'")
            return conn.execute(sql, args or []).fetchall()

    def _context(self) -> dict[str, Any]:
        if self._ctx is None:
            rows = self._q(
                "select sport, pitch_length_cm, pitch_width_cm, active_run_id, teams, synthetic "
                "from read.match_context where match_id = %s",
                [self.match_id],
            )
            if not rows:
                raise LookupError("match is not visible in this scope")
            self._ctx = rows[0]
        return self._ctx

    @property
    def sport(self) -> str:
        return self._context()["sport"]

    @property
    def active_run_id(self) -> str | None:
        r = self._context()["active_run_id"]
        return str(r) if r else None

    @property
    def our_side(self) -> str | None:
        return next((t["side"] for t in self._context()["teams"] or [] if t["is_ours"]), None)

    @property
    def synthetic(self) -> bool:
        return self._context()["synthetic"] is True

    def processing_allowed(self) -> bool:
        """Read fresh on every call: consent can be withdrawn while a question is answered. No row means no access."""
        rows = self._q("select processing_allowed from read.match_context where match_id = %s", [self.match_id])
        return bool(rows) and rows[0]["processing_allowed"] is True

    def metrics_pending(self) -> bool:
        """Read fresh: the scheduler finishes the recalculation while the question is answered."""
        rows = self._q("select pending_recalculation from read.match_context where match_id = %s", [self.match_id])
        return bool(rows) and rows[0]["pending_recalculation"] is True

    def earlier_comparisons(self, args: dict[str, Any]) -> int:
        """How many different comparisons have been answered about this match, without the one with these ``args``."""
        return int(self._q("select agent.earlier_comparisons(%s, %s) as n", [self.match_id, Jsonb(args)])[0]["n"])

    @property
    def pitch_length_cm(self) -> int:
        return self._context()["pitch_length_cm"]

    @property
    def pitch_width_cm(self) -> int:
        return self._context()["pitch_width_cm"]

    def events(self) -> list[Event]:
        if self._events is None:
            self._events = [
                Event(r["event_ref"], r["type_code"], r["t_ms"], r["team_side"], r["period_no"], r["outcome"],
                      float(r["confidence"]), r["x_att_cm"], r["y_att_cm"], r["attrs"] or {})
                for r in self._q("select event_ref, type_code, t_ms, team_side, period_no, outcome, confidence, "
                                 "x_att_cm, y_att_cm, attrs from read.events_effective where match_id = %s "
                                 "order by t_ms, event_ref", [self.match_id])]
        return list(self._events)

    def periods(self) -> list[Period]:
        if self._periods is None:
            self._periods = [Period(r["period_no"], r["t_start_ms"], r["t_end_ms"]) for r in self._q(
                "select period_no, t_start_ms, t_end_ms from read.periods_effective where match_id = %s "
                "order by period_no", [self.match_id])]
        return list(self._periods)

    def event_types(self) -> list[str]:
        if self._types is None:
            self._types = [r["code"] for r in self._q(
                "select code from read.sport_event_types where sport = %s order by code", [self.sport])]
        return list(self._types)

    def metric_names(self) -> list[dict[str, Any]]:
        return self._q("select name, min(unit) as unit, array_agg(distinct scope order by scope) as scopes "
                       "from read.metrics_effective where match_id = %s group by name order by name", [self.match_id])

    def metrics(self, name: str, scope: str | None, team_side: str | None, limit: int) -> list[dict[str, Any]]:
        return self._q("select name, scope, team_side, track_id, period_no, value, unit, n_samples, ci_low, ci_high "
                       "from read.metrics_effective where match_id = %(match)s and name = %(name)s "
                       "and (%(scope)s::text is null or scope = %(scope)s) "
                       "and (%(side)s::text is null or team_side = %(side)s) "
                       "order by scope, team_side, track_id, period_no limit %(limit)s",
                       {"match": self.match_id, "name": name, "scope": scope, "side": team_side, "limit": limit})

    def team_state(self, team_side: str, t_ms: int) -> dict[str, Any] | None:
        if self._state is None:
            self._state = {(r["team_side"], r["t_ms"]): r for r in self._q(
                "select team_side, t_ms, centroid_x_cm, centroid_y_cm, def_line_cm, width_cm, depth_cm, "
                "hull_area_cm2, n_tracked, possession_side from read.team_state where match_id = %s",
                [self.match_id])}
        return self._state.get((team_side, (t_ms // 1000) * 1000))

    def correction_version(self) -> int:
        """Changes whenever the active run, the periods or any field of an effective event change, without reading
        core.*."""
        if self._version is None:
            events = [[e.ref, e.type_code, e.t_ms, e.team_side, e.period_no, e.outcome, e.confidence, e.x_att_cm,
                       e.y_att_cm, e.attrs] for e in self.events()]
            periods = [[p.period_no, p.t_start_ms, p.t_end_ms] for p in self.periods()]
            self._version = int(stable_hash([self.active_run_id, events, periods])[:12], 16)
        return self._version

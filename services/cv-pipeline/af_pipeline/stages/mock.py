"""Mock-стадии: связные синтетические данные вместо ML-моделей.

Все стадии детерминированы (seed из конфигурации прогона), читают артефакты предыдущих стадий и
пишут настоящие строки в ``perception.*``: поэтому всё остальное (views, API, агент) можно
разрабатывать и тестировать до появления моделей. Артефакты пока JSON (в реальных стадиях
плотные таблицы пойдут в Parquet; контракт «имя файла → содержимое» не изменится).
"""

from __future__ import annotations

import json
import random
from collections.abc import Mapping
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from af_common.hashing import canonical_json, sha256_bytes
from af_contracts import Gate
from af_pipeline.stages.base import DbOps, StageContext, StageImpl, StageResult
from af_sports import get_sport

FPS = 25.0


def _rng(ctx: StageContext, salt: str) -> random.Random:
    return random.Random(f"{ctx.cfg('mock.seed')}:{salt}")


def _j(obj: Any) -> bytes:
    return canonical_json(obj)


def _sport_roles(sport: str) -> list[str]:
    if sport == "football":
        return ["GK", "LB", "CB", "CB", "RB", "CM", "CM", "CM", "LW", "ST", "RW"]
    return ["S", "OH", "OH", "MB", "MB", "OPP"]


def _players_per_team(ctx: StageContext) -> int:
    return int(ctx.cfg("mock.players_per_team") or len(_sport_roles(ctx.sport)))


# ----------------------------------------------------------------------------- probe
class Probe(StageImpl):
    name = "probe"
    config_keys = ("mock.duration_ms",)

    def external_inputs(self, conn: psycopg.Connection, run: Mapping[str, Any]) -> dict[str, Any]:
        return {"source": (run.get("config") or {}).get("source")}

    def execute(self, ctx: StageContext) -> StageResult:
        self.maybe_fail(ctx)
        a = ctx.assets[0] if ctx.assets else {}
        probe = {
            "duration_ms": int(ctx.cfg("mock.duration_ms")),
            "fps": a.get("fps") or FPS,
            "width": a.get("width") or 1920,
            "height": a.get("height") or 1080,
            "n_assets": len(ctx.assets),
        }
        return StageResult(files={"probe.json": _j(probe)})


# ----------------------------------------------------------------------------- proxy
class Proxy(StageImpl):
    name = "proxy"
    config_keys = ("analysis_fps",)

    def execute(self, ctx: StageContext) -> StageResult:
        self.maybe_fail(ctx)
        d = ctx.read_json("probe", "probe.json")["duration_ms"]
        fps = int(ctx.cfg("analysis_fps"))
        timebase = {"analysis_fps": fps, "duration_ms": d, "n_frames": d * fps // 1000, "cfr": True}
        return StageResult(
            files={"timebase.json": _j(timebase), "proxy.mp4": b"MOCK-PROXY-720p:" + str(d).encode()}
        )


# ----------------------------------------------------------------------------- calibrate
class Calibrate(StageImpl):
    name = "calibrate"
    config_keys = ("mock.calibration", "mock.seed")
    db_outputs = True

    def external_inputs(self, conn: psycopg.Connection, run: Mapping[str, Any]) -> dict[str, Any]:
        row = conn.execute(
            "select id, points from core.manual_calibration where match_id = %s order by id desc limit 1",
            [run["match_id"]],
        ).fetchone()
        return {"manual": [row["id"], sha256_bytes(_j(row["points"]))] if row else None}

    def execute(self, ctx: StageContext) -> StageResult:
        self.maybe_fail(ctx)
        d = ctx.read_json("probe", "probe.json")["duration_ms"]
        with ctx.db.tx() as conn:
            manual = conn.execute(
                "select points from core.manual_calibration where match_id = %s order by id desc limit 1",
                [ctx.match["id"]],
            ).fetchone()
        if manual is None and ctx.cfg("mock.calibration") == "needs_input":
            return StageResult(
                gate=Gate.WAITING_FOR_INPUT,
                needs_input={"kind": "calibration", "frame_t_ms": d // 2, "n_points": 4},
            )
        rng = _rng(ctx, "calibrate")
        source = "manual" if manual else "auto"
        seg = {
            "seg_no": 0,
            "t_start_ms": 0,
            "t_end_ms": d,
            "h_matrix": [1, 0, 0, 0, 1, 0, 0, 0, 1],
            "reproj_error_cm": round(rng.uniform(8, 35), 1),
            "source": source,
        }
        warnings = [{"code": "calibration_manual", "params": {}}] if manual else []
        return StageResult(
            files={"calibration.json": _j({"segments": [seg]})},
            gate=Gate.WARNING if warnings else Gate.OK,
            warnings=warnings,
            quality={"reproj_error_cm": seg["reproj_error_cm"], "source": source},
        )

    def build_db_ops(self, run, match, files) -> DbOps | None:
        segs = json.loads(files["calibration.json"])["segments"]

        def ops(conn: psycopg.Connection) -> None:
            for s in segs:
                conn.execute(
                    "insert into perception.calibration_segment (run_id, seg_no, t_start_ms, t_end_ms,"
                    " h_matrix, reproj_error_cm, source) values (%s,%s,%s,%s,%s,%s,%s)",
                    [run["id"], s["seg_no"], s["t_start_ms"], s["t_end_ms"], s["h_matrix"],
                     s["reproj_error_cm"], s["source"]],
                )

        return ops


# ----------------------------------------------------------------------------- detect
class Detect(StageImpl):
    """Режется на куски по ``chunk_ms``: каждый кусок — чекпоинт и запись в ``stage_chunk``."""

    name = "detect"
    config_keys = ("chunk_ms", "analysis_fps", "mock.seed")
    db_outputs = True

    def execute(self, ctx: StageContext) -> StageResult:
        self.maybe_fail(ctx)
        d = ctx.read_json("probe", "probe.json")["duration_ms"]
        chunk_ms = int(ctx.cfg("chunk_ms"))
        fps = int(ctx.cfg("analysis_fps"))
        n = max(1, -(-d // chunk_ms))
        files: dict[str, bytes] = {}
        for i in range(n):
            ctx.check_cancelled()
            t0, t1 = i * chunk_ms, min(d, (i + 1) * chunk_ms)
            rng = _rng(ctx, f"detect:{i}")
            frames = (t1 - t0) * fps // 1000
            body = {
                "chunk_no": i, "t_start_ms": t0, "t_end_ms": t1, "n_frames": frames,
                "n_person": frames * rng.randint(20, 25), "n_ball": int(frames * rng.uniform(0.6, 0.9)),
            }
            files[f"chunk_{i:04d}.json"] = _j(body)
            ctx.progress((i + 1) / n)
        return StageResult(files=files, quality={"chunks": n})

    def build_db_ops(self, run, match, files) -> DbOps | None:
        # stage_run_id неизвестен при воспроизведении из кэша: подставляется раннером
        chunks = [(name, json.loads(data)) for name, data in sorted(files.items()) if name.startswith("chunk_")]

        def ops(conn: psycopg.Connection) -> None:
            sr = conn.execute(
                "select id from perception.stage_run where run_id=%s and stage='detect'", [run["id"]]
            ).fetchone()["id"]
            for name, c in chunks:
                conn.execute(
                    "insert into perception.stage_chunk (stage_run_id, chunk_no, t_start_ms, t_end_ms,"
                    " cache_key, artifact_key) values (%s,%s,%s,%s,%s,%s)",
                    [sr, c["chunk_no"], c["t_start_ms"], c["t_end_ms"], sha256_bytes(files[name]), name],
                )

        return ops


# ----------------------------------------------------------------------------- track
class Track(StageImpl):
    name = "track"
    config_keys = ("mock.seed", "mock.players_per_team")

    def execute(self, ctx: StageContext) -> StageResult:
        self.maybe_fail(ctx)
        chunks = [n for n in ctx.store.list(ctx.upstream("detect").prefix) if "/chunk_" in n]
        if not chunks:
            raise ValueError("detect produced no chunks")
        d = ctx.read_json("probe", "probe.json")["duration_ms"]
        rng = _rng(ctx, "track")
        n_players = 2 * _players_per_team(ctx)
        n_refs = 1
        tracks = []
        for tid in range(1, n_players + n_refs + 1):
            is_ref = tid > n_players
            t0 = 0 if rng.random() < 0.85 else rng.randint(0, d // 10)
            t1 = d if rng.random() < 0.85 else rng.randint(d * 9 // 10, d)
            tracks.append({
                "track_id": tid, "role": "referee" if is_ref else "player",
                "t_first_ms": t0, "t_last_ms": t1,
                "n_frames": (t1 - t0) * int(ctx.cfg("analysis_fps")) // 1000,
                "mean_conf": round(rng.uniform(0.7, 0.98), 3),
            })
        return StageResult(files={"tracks.json": _j({"tracks": tracks})})


# ----------------------------------------------------------------------------- teams
class Teams(StageImpl):
    name = "teams"
    config_keys = ("mock.seed", "mock.players_per_team")
    db_outputs = True

    def execute(self, ctx: StageContext) -> StageResult:
        self.maybe_fail(ctx)
        tracks = ctx.read_json("track", "tracks.json")["tracks"]
        rng = _rng(ctx, "teams")
        players = [t for t in tracks if t["role"] == "player"]
        rng.shuffle(players)
        half = len(players) // 2
        roles = _sport_roles(ctx.sport)
        assigned: dict[int, dict[str, Any]] = {}
        for side, group in (("A", players[:half]), ("B", players[half:])):
            for i, t in enumerate(sorted(group, key=lambda t: t["track_id"])):
                pr = roles[i % len(roles)]
                assigned[t["track_id"]] = {
                    "team_side": side, "position_role": pr,
                    "position_role_conf": round(rng.uniform(0.6, 0.95), 3),
                    "role": "goalkeeper" if pr == "GK" else "player",
                }
        out = []
        for t in tracks:
            row = dict(t)
            row.update(assigned.get(t["track_id"], {"team_side": None, "position_role": None,
                                                     "position_role_conf": None}))
            out.append(row)
        return StageResult(files={"teams.json": _j({"tracks": out})},
                           quality={"team_split": [half, len(players) - half]})

    def build_db_ops(self, run, match, files) -> DbOps | None:
        rows = json.loads(files["teams.json"])["tracks"]

        def ops(conn: psycopg.Connection) -> None:
            for t in rows:
                conn.execute(
                    "insert into perception.track (run_id, track_id, role, team_side, position_role,"
                    " position_role_conf, t_first_ms, t_last_ms, n_frames, mean_conf)"
                    " values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    [run["id"], t["track_id"], t["role"], t["team_side"], t["position_role"],
                     t["position_role_conf"], t["t_first_ms"], t["t_last_ms"], t["n_frames"], t["mean_conf"]],
                )

        return ops


# ----------------------------------------------------------------------------- game_state
class GameState(StageImpl):
    name = "game_state"
    config_keys = ("mock.seed",)
    db_outputs = True

    def execute(self, ctx: StageContext) -> StageResult:
        self.maybe_fail(ctx)
        d = ctx.read_json("probe", "probe.json")["duration_ms"]
        ctx.read_json("calibrate", "calibration.json")
        ctx.read_json("teams", "teams.json")
        sport = get_sport(ctx.sport)
        rng = _rng(ctx, "game_state")
        n_periods = sport.n_periods if sport.period_kind == "half" else 3
        per = d // n_periods
        periods = [
            {"period_no": i + 1, "kind": sport.period_kind, "t_start_ms": i * per,
             "t_end_ms": d if i == n_periods - 1 else (i + 1) * per,
             "side_a_attacks": "+x" if i % 2 == 0 else "-x"}
            for i in range(n_periods)
        ]
        L, W = ctx.match["pitch_length_cm"], ctx.match["pitch_width_cm"]
        rows = []
        poss = "A"
        for t in range(0, d, 1000):
            if rng.random() < 0.08:
                poss = "B" if poss == "A" else "A"
            for side in ("A", "B"):
                cx = int(L * (0.5 + (0.1 if side == poss else -0.1) + rng.uniform(-0.05, 0.05)))
                width = int(W * rng.uniform(0.5, 0.9))
                depth = int(L * rng.uniform(0.2, 0.45))
                rows.append({
                    "team_side": side, "t_ms": t, "centroid_x_cm": cx,
                    "centroid_y_cm": int(W * rng.uniform(0.4, 0.6)),
                    "def_line_cm": max(0, cx - depth // 2), "width_cm": width, "depth_cm": depth,
                    "hull_area_cm2": int(width * depth * rng.uniform(0.5, 0.7)),
                    "n_tracked": rng.randint(9, 11), "possession_side": poss,
                })
        phases, t = [], 0
        while t < d:
            dur = min(d - t, rng.randint(8_000, 40_000))
            phases.append({"t_start_ms": t, "t_end_ms": t + dur,
                           "kind": rng.choice(["our_possession", "their_possession",
                                               "transition_attack", "transition_defense", "dead_ball"]),
                           "team_side": rng.choice(["A", "B"])})
            t += dur
        return StageResult(files={
            "periods.json": _j({"periods": periods}),
            "team_state.json": _j({"rows": rows}),
            "phases.json": _j({"phases": phases}),
        })

    def build_db_ops(self, run, match, files) -> DbOps | None:
        periods = json.loads(files["periods.json"])["periods"]
        rows = json.loads(files["team_state.json"])["rows"]
        phases = json.loads(files["phases.json"])["phases"]

        def ops(conn: psycopg.Connection) -> None:
            rid = run["id"]
            with conn.cursor() as cur:
                cur.executemany(
                    "insert into perception.run_period (run_id, period_no, kind, t_start_ms, t_end_ms,"
                    " side_a_attacks) values (%s,%s,%s,%s,%s,%s)",
                    [[rid, p["period_no"], p["kind"], p["t_start_ms"], p["t_end_ms"], p["side_a_attacks"]]
                     for p in periods])
                cur.executemany(
                    "insert into perception.team_state (run_id, team_side, t_ms, centroid_x_cm,"
                    " centroid_y_cm, def_line_cm, width_cm, depth_cm, hull_area_cm2, n_tracked,"
                    " possession_side) values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    [[rid, r["team_side"], r["t_ms"], r["centroid_x_cm"], r["centroid_y_cm"],
                      r["def_line_cm"], r["width_cm"], r["depth_cm"], r["hull_area_cm2"],
                      r["n_tracked"], r["possession_side"]] for r in rows])
                cur.executemany(
                    "insert into perception.phase (run_id, t_start_ms, t_end_ms, kind, team_side)"
                    " values (%s,%s,%s,%s,%s)",
                    [[rid, p["t_start_ms"], p["t_end_ms"], p["kind"], p["team_side"]] for p in phases])

        return ops


# ----------------------------------------------------------------------------- events
_OUTCOME_TYPES = {"pass", "shot", "serve", "receive", "attack", "block", "set_piece", "set"}


class Events(StageImpl):
    name = "events"
    config_keys = ("mock.seed",)
    db_outputs = True

    def execute(self, ctx: StageContext) -> StageResult:
        self.maybe_fail(ctx)
        d = ctx.read_json("probe", "probe.json")["duration_ms"]
        periods = ctx.read_json("game_state", "periods.json")["periods"]
        tracks = ctx.read_json("teams", "teams.json")["tracks"]
        sport = get_sport(ctx.sport)
        rng = _rng(ctx, "events")
        L, W = ctx.match["pitch_length_cm"], ctx.match["pitch_width_cm"]
        by_team = {s: [t["track_id"] for t in tracks if t["team_side"] == s] for s in ("A", "B")}
        n = max(10, d // 1000 // 20)  # одно событие примерно раз в 20 секунд
        times = sorted(rng.randint(0, d - 1) for _ in range(n))
        events = []
        for seq, t in enumerate(times, start=1):
            et = rng.choice(sport.event_types)
            team = rng.choice(["A", "B"])
            period = next((p["period_no"] for p in periods if p["t_start_ms"] <= t < p["t_end_ms"]), None)
            attrs: dict[str, Any] = {}
            if et.code == "pass":
                attrs = {"pass_length_cm": rng.randint(300, 4500),
                         "restart_kind": rng.choice(["open_play"] * 6 + ["goal_kick", "free_kick",
                                                                          "throw_in", "corner"])}
            elif et.code == "shot":
                attrs = {"on_target": rng.random() < 0.4}
            elif et.code == "set_piece":
                attrs = {"kind": rng.choice(["free_kick", "corner", "throw_in"])}
            elif et.code in ("serve",):
                attrs = {"in_play": rng.random() < 0.85}
            elif et.code == "attack":
                attrs = {"kill": rng.random() < 0.45}
            parts = []
            pool = list(by_team[team])
            rng.shuffle(pool)
            for role in et.participant_roles:
                if pool:
                    parts.append({"role": role, "track_id": pool.pop()})
            conf = round(rng.choice([rng.uniform(0.3, 0.55), rng.uniform(0.6, 0.99), rng.uniform(0.75, 0.99)]), 3)
            events.append({
                "sequence_no": seq, "type_code": et.code, "period_no": period, "t_ms": t,
                "t_end_ms": t + rng.randint(3000, 15000) if et.kind == "interval" else None,
                "team_side": team, "x_cm": rng.randint(0, L), "y_cm": rng.randint(0, W),
                "outcome": rng.choice(["success", "fail"]) if et.code in _OUTCOME_TYPES else None,
                "confidence": conf,
                "conf_components": {"detection": round(min(1, conf + 0.05), 3), "rule": round(conf, 3)},
                "attrs": attrs, "participants": parts,
            })
        return StageResult(files={"events.json": _j({"events": events})},
                           quality={"n_events": len(events)})

    def build_db_ops(self, run, match, files) -> DbOps | None:
        events = json.loads(files["events.json"])["events"]

        def ops(conn: psycopg.Connection) -> None:
            for e in events:
                eid = conn.execute(
                    "insert into perception.event (run_id, match_id, sport, type_code, period_no,"
                    " sequence_no, t_ms, t_end_ms, team_side, x_cm, y_cm, outcome, confidence,"
                    " conf_components, source, attrs) values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'rule',%s)"
                    " returning id",
                    [run["id"], match["id"], match["sport"], e["type_code"], e["period_no"],
                     e["sequence_no"], e["t_ms"], e["t_end_ms"], e["team_side"], e["x_cm"], e["y_cm"],
                     e["outcome"], e["confidence"], Jsonb(e["conf_components"]), Jsonb(e["attrs"])],
                ).fetchone()["id"]
                for p in e["participants"]:
                    conn.execute(
                        "insert into perception.event_participant (event_id, role, run_id, track_id)"
                        " values (%s,%s,%s,%s)", [eid, p["role"], run["id"], p["track_id"]])

        return ops


# ----------------------------------------------------------------------------- metrics
class Metrics(StageImpl):
    name = "metrics"
    config_keys = ("mock.seed",)
    db_outputs = True

    def execute(self, ctx: StageContext) -> StageResult:
        self.maybe_fail(ctx)
        events = ctx.read_json("events", "events.json")["events"]
        state = ctx.read_json("game_state", "team_state.json")["rows"]
        tracks = ctx.read_json("teams", "teams.json")["tracks"]
        rng = _rng(ctx, "metrics")
        out: list[dict[str, Any]] = []

        def share(name: str, unit: str, type_code: str, ok: Any) -> None:
            for side in ("A", "B"):
                sel = [e for e in events if e["type_code"] == type_code and e["team_side"] == side]
                if not sel:
                    continue
                good = [e for e in sel if ok(e)]
                out.append({"name": name, "scope": "team", "team_side": side, "unit": unit,
                            "value": round(100 * len(good) / len(sel), 2), "n_samples": len(sel),
                            "evidence_seq": [e["sequence_no"] for e in sel[:50]]})

        if ctx.sport == "football":
            share("pass_accuracy", "%", "pass", lambda e: e["outcome"] == "success")
            for side in ("A", "B"):
                rows = [r for r in state if r["team_side"] == side]
                out.append({"name": "possession_share", "scope": "team", "team_side": side, "unit": "%",
                            "value": round(100 * sum(r["possession_side"] == side for r in rows) / len(rows), 2),
                            "n_samples": len(rows), "evidence_seq": []})
                out.append({"name": "compactness_hull_m2", "scope": "team", "team_side": side,
                            "unit": "m2", "value": round(sum(r["hull_area_cm2"] for r in rows) / len(rows) / 1e4, 1),
                            "n_samples": len(rows), "evidence_seq": []})
            for t in tracks:
                if t["role"] in ("player", "goalkeeper"):
                    out.append({"name": "distance_m", "scope": "player_track", "team_side": t["team_side"],
                                "track_id": t["track_id"], "unit": "m",
                                "value": round(rng.uniform(4000, 11000), 1),
                                "n_samples": t["n_frames"], "evidence_seq": []})
        else:
            share("attack_efficiency", "%", "attack", lambda e: e["attrs"].get("kill"))
            share("serve_in_rate", "%", "serve", lambda e: e["attrs"].get("in_play"))
        return StageResult(files={"metrics.json": _j({"metrics": out})}, quality={"n_metrics": len(out)})

    def build_db_ops(self, run, match, files) -> DbOps | None:
        metrics = json.loads(files["metrics.json"])["metrics"]

        def ops(conn: psycopg.Connection) -> None:
            seq_to_id = {r["sequence_no"]: r["id"] for r in conn.execute(
                "select id, sequence_no from perception.event where run_id = %s", [run["id"]])}
            for m in metrics:
                mid = conn.execute(
                    "insert into perception.metric (run_id, match_id, name, scope, team_side, track_id,"
                    " value, unit, n_samples) values (%s,%s,%s,%s,%s,%s,%s,%s,%s) returning id",
                    [run["id"], match["id"], m["name"], m["scope"], m.get("team_side"), m.get("track_id"),
                     m["value"], m["unit"], m["n_samples"]]).fetchone()["id"]
                for s in m["evidence_seq"]:
                    if s in seq_to_id:
                        conn.execute("insert into perception.metric_evidence (metric_id, event_id)"
                                     " values (%s,%s)", [mid, seq_to_id[s]])

        return ops


# ----------------------------------------------------------------------------- clips
class Clips(StageImpl):
    name = "clips"
    config_keys = ("mock.seed",)
    db_outputs = True

    def execute(self, ctx: StageContext) -> StageResult:
        self.maybe_fail(ctx)
        d = ctx.read_json("probe", "probe.json")["duration_ms"]
        ctx.read_json("metrics", "metrics.json")
        events = ctx.read_json("events", "events.json")["events"]
        clips = []
        for e in sorted(events, key=lambda e: -e["confidence"])[:30]:
            clips.append({"kind": "event", "t_start_ms": max(0, e["t_ms"] - 4000),
                          "t_end_ms": min(d, e["t_ms"] + 6000), "reason_code": f"event_{e['type_code']}",
                          "priority": e["confidence"], "event_seq": e["sequence_no"]})
        for e in sorted(events, key=lambda e: e["confidence"])[:10]:
            clips.append({"kind": "review_moment", "t_start_ms": max(0, e["t_ms"] - 4000),
                          "t_end_ms": min(d, e["t_ms"] + 6000), "reason_code": "low_confidence_event",
                          "priority": 1 - e["confidence"], "event_seq": e["sequence_no"]})
        clips = [c for c in clips if c["t_end_ms"] > c["t_start_ms"]]
        return StageResult(files={"clips.json": _j({"clips": clips})}, quality={"n_clips": len(clips)})

    def build_db_ops(self, run, match, files) -> DbOps | None:
        clips = json.loads(files["clips.json"])["clips"]

        def ops(conn: psycopg.Connection) -> None:
            seq_to_id = {r["sequence_no"]: r["id"] for r in conn.execute(
                "select id, sequence_no from perception.event where run_id = %s", [run["id"]])}
            for c in clips:
                eid = seq_to_id.get(c["event_seq"])
                cid = conn.execute(
                    "insert into perception.clip (run_id, match_id, kind, t_start_ms, t_end_ms,"
                    " reason_code, priority, event_id) values (%s,%s,%s,%s,%s,%s,%s,%s) returning id",
                    [run["id"], match["id"], c["kind"], c["t_start_ms"], c["t_end_ms"], c["reason_code"],
                     c["priority"], eid]).fetchone()["id"]
                if eid:
                    conn.execute("insert into perception.clip_event (clip_id, event_id) values (%s,%s)",
                                 [cid, eid])

        return ops


# ----------------------------------------------------------------------------- viewer_chunks
class ViewerChunks(StageImpl):
    """2D-схема: куски по 30 с с шагом 10 Гц (в реальной стадии пишутся потоково)."""

    name = "viewer_chunks"
    config_keys = ("mock.seed",)

    def execute(self, ctx: StageContext) -> StageResult:
        self.maybe_fail(ctx)
        d = ctx.read_json("probe", "probe.json")["duration_ms"]
        ctx.read_json("events", "events.json")
        tracks = [t for t in ctx.read_json("teams", "teams.json")["tracks"]]
        L, W = ctx.match["pitch_length_cm"], ctx.match["pitch_width_cm"]
        rng = _rng(ctx, "viewer")
        pos = {t["track_id"]: [rng.uniform(0, L), rng.uniform(0, W)] for t in tracks}
        files: dict[str, bytes] = {}
        n = -(-d // 30_000)
        for i in range(n):
            ctx.check_cancelled()
            t0, t1 = i * 30_000, min(d, (i + 1) * 30_000)
            frames = []
            for t in range(t0, t1, 100):
                for p in pos.values():
                    p[0] = min(L, max(0, p[0] + rng.uniform(-40, 40)))
                    p[1] = min(W, max(0, p[1] + rng.uniform(-40, 40)))
                frames.append([t, [[tid, int(p[0]), int(p[1])] for tid, p in pos.items()]])
            files[f"viewer/chunk_{i:04d}.json"] = _j({"t_start_ms": t0, "t_end_ms": t1, "hz": 10,
                                                      "frames": frames})
            ctx.progress((i + 1) / n)
        files["viewer/index.json"] = _j({"chunk_ms": 30_000, "n_chunks": n, "hz": 10})
        return StageResult(files=files, quality={"chunks": n})


# ----------------------------------------------------------------------------- finalize
class Finalize(StageImpl):
    name = "finalize"
    config_keys = ()
    db_outputs = True

    def execute(self, ctx: StageContext) -> StageResult:
        self.maybe_fail(ctx)
        arts = {}
        for s in ("proxy", "clips", "viewer_chunks", "events", "metrics"):
            u = ctx.upstream(s)
            arts[s] = {"prefix": u.prefix, "hash": u.output_hash}
        return StageResult(files={"summary.json": _j({"artifacts": arts})})

    def build_db_ops(self, run, match, files) -> DbOps | None:
        arts = json.loads(files["summary.json"])["artifacts"]

        def ops(conn: psycopg.Connection) -> None:
            conn.execute("update perception.run set artifacts = %s where id = %s", [Jsonb(arts), run["id"]])

        return ops


ALL: tuple[type[StageImpl], ...] = (
    Probe, Proxy, Calibrate, Detect, Track, Teams, GameState, Events, Metrics, Clips, ViewerChunks, Finalize,
)

"""Run configuration: defaults plus overrides from ``run.config``.

``run.config`` stores only what was set explicitly (plus ``source``: a fingerprint of the source
video). The effective config is built here. Only the keys the stage declares (``config_keys``)
go into the cache key. Changing ``chunk_ms`` must not force a recalculation of
``events``.
"""

from __future__ import annotations

import copy
import uuid
from typing import Any

from af_common.hashing import stable_hash

DEFAULTS: dict[str, Any] = {
    "analysis_fps": 10,
    "chunk_ms": 120_000,
    "mock": {
        "duration_ms": None,  # None = the length of the uploaded video
        "seed": None,  # None = derived from the match id (deterministic)
        "calibration": "auto",  # auto | needs_input
        "fail": None,  # {"stage": "teams", "times": 1}: simulated failure for tests
        "players_per_team": None,  # None = depends on the sport
    },
}


def _merge(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def effective_config(run_config: dict[str, Any], match_id: uuid.UUID | str) -> dict[str, Any]:
    cfg = _merge(DEFAULTS, run_config)
    if cfg["mock"].get("seed") is None:
        cfg["mock"]["seed"] = int(stable_hash(str(match_id))[:8], 16)
    return cfg


def get_path(cfg: dict[str, Any], dotted: str) -> Any:
    cur: Any = cfg
    for part in dotted.split("."):
        cur = cur.get(part) if isinstance(cur, dict) else None
    return cur

"""Конфигурация прогона: значения по умолчанию + переопределения из ``run.config``.

В ``run.config`` хранится только то, что задали явно (плюс ``source``: отпечаток исходного
видео). Эффективная конфигурация собирается здесь, а в ключ кэша стадии попадают только те
ключи, которые стадия объявила (``config_keys``): смена ``chunk_ms`` не должна пересчитывать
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
        "duration_ms": 600_000,
        "seed": None,  # None = выводится из id матча (детерминированно)
        "calibration": "auto",  # auto | needs_input
        "fail": None,  # {"stage": "teams", "times": 1}: имитация сбоя для тестов
        "players_per_team": None,  # None = по виду спорта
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

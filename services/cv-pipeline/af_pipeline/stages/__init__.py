"""Registry of stage implementations. Only mock for now; real models will plug in through the same interface."""

from __future__ import annotations

from af_contracts import STAGES
from af_pipeline.stages.base import StageImpl
from af_pipeline.stages.mock import ALL as _MOCK


def registry(mock: bool = True) -> dict[str, StageImpl]:
    if not mock:
        raise NotImplementedError("real stages are not implemented yet (models come later)")
    reg = {cls.name: cls() for cls in _MOCK}
    missing = set(STAGES) - set(reg)
    if missing:
        raise RuntimeError(f"stages without implementation: {sorted(missing)}")
    return reg

"""Registry of stage implementations: placeholders, except for the stages that are given here."""

from __future__ import annotations

from af_contracts import STAGES
from af_pipeline.stages.base import ResourceExhausted, StageImpl
from af_pipeline.stages.mock import ALL as _MOCK

__all__ = ["ResourceExhausted", "StageImpl", "registry"]


def registry(mock: bool = True, real: tuple[StageImpl, ...] = ()) -> dict[str, StageImpl]:
    if not mock:
        raise NotImplementedError("most stages are not implemented yet (the models come later)")
    reg: dict[str, StageImpl] = {cls.name: cls() for cls in _MOCK}
    reg |= {impl.name: impl for impl in real}
    if set(reg) != set(STAGES):
        raise RuntimeError(f"stages without implementation or unknown ones: {sorted(set(STAGES) ^ set(reg))}")
    return reg

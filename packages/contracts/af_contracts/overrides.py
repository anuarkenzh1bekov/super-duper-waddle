"""What may be overridden when a run is started. One schema for the api and the pipeline: a bad value is refused
when the run is created and never reaches the dispatcher."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from af_contracts.stages import STAGES


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class MockFailure(_Strict):
    """Simulated failure of a stage. Accepted by the api only with AF_ALLOW_FAILURE_INJECTION."""

    stage: str
    times: int = Field(default=1, ge=1, le=100)

    @field_validator("stage")
    @classmethod
    def _known(cls, v: str) -> str:
        if v not in STAGES:
            raise ValueError("unknown stage")
        return v


class MockOverrides(_Strict):
    duration_ms: int | None = Field(default=None, ge=1_000, le=6 * 3600_000)
    seed: int | None = Field(default=None, ge=0, lt=2**63)
    calibration: Literal["auto", "needs_input"] = "auto"
    fail: MockFailure | None = None
    players_per_team: int | None = Field(default=None, ge=1, le=30)


class RunOverrides(_Strict):
    analysis_fps: int = Field(default=10, ge=1, le=60)
    chunk_ms: int = Field(default=120_000, ge=5_000, le=1_800_000)
    mock: MockOverrides = Field(default_factory=MockOverrides)

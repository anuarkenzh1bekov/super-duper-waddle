"""What the agent stores about an answer and the api returns. One definition, so the two cannot drift apart."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict


class AnswerWarningCode(StrEnum):
    STEP_FAILED = "step_failed"  # an extra step of the plan was not computed
    SYNTHETIC_DATA = "synthetic_data"  # the data was made up by placeholder stages, not recognized in the video
    METRICS_PENDING = "metrics_pending"  # stored metrics do not include the last corrections yet


class AnswerWarning(BaseModel):
    """Something in the answer is incomplete. Extra fields pass through: an old row must never break the api."""

    model_config = ConfigDict(extra="allow")

    code: str
    tool: str | None = None
    error: str | None = None

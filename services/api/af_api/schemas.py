"""Response bodies of the api. They document the contract (OpenAPI) and keep fields that are not listed here inside."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from pydantic import BaseModel, Field

from af_contracts import AnswerWarning

Json = dict[str, Any]


class Status(BaseModel):
    status: str


class Ok(BaseModel):
    ok: bool


# ---------- auth ----------
class LoginOut(BaseModel):
    kind: str


class Me(BaseModel):
    kind: str
    match_id: uuid.UUID | None


# ---------- matches ----------
class MatchCreated(BaseModel):
    id: uuid.UUID


class MatchItem(BaseModel):
    id: uuid.UUID
    title: str
    sport: str
    played_at: dt.date | None
    created_at: dt.datetime
    status: str
    active_run_id: uuid.UUID | None


class Page(BaseModel):
    next_cursor: str | None  # the "cursor" of the next page; null on the last one


class MatchPage(Page):
    items: list[MatchItem]


class Team(BaseModel):
    side: str
    name: str
    is_ours: bool
    kit_color: str | None
    gk_kit_color: str | None


class Video(BaseModel):
    id: uuid.UUID
    seq_no: int
    status: str
    reject_code: str | None
    warnings: list[Json]
    duration_ms: int | None
    fps: float | None
    width: int | None
    height: int | None
    size_bytes: int | None


class MatchOut(BaseModel):
    id: uuid.UUID
    title: str
    sport: str
    played_at: dt.date | None
    status: str
    active_run_id: uuid.UUID | None
    latest_run_id: uuid.UUID | None
    teams: list[Team]
    videos: list[Video]
    synthetic: bool | None = None  # made-up data (placeholder stages), see Run


class ConsentOut(BaseModel):
    scope: list[str]  # what is allowed now


class ConsentWithdrawn(ConsentOut):
    canceled_runs: int
    revoked_links: int


# ---------- uploads ----------
class UploadCreated(BaseModel):
    upload_id: uuid.UUID
    part_size_bytes: int
    n_parts: int


class PartUrls(BaseModel):
    urls: dict[str, str]


class UploadedPart(BaseModel):
    part_number: int
    etag: str
    size: int


class UploadOut(BaseModel):
    status: str
    size_bytes: int
    part_size_bytes: int
    parts: list[UploadedPart]
    asset_id: uuid.UUID | None


class UploadCompleted(BaseModel):
    asset_id: uuid.UUID
    status: str


# ---------- runs ----------
class RunCreated(BaseModel):
    run_id: uuid.UUID


class Run(BaseModel):
    id: uuid.UUID
    match_id: uuid.UUID
    status: str
    purpose: str | None  # None for a guest
    label: str | None
    warnings: list[Json] | None  # None for a guest
    synthetic: bool  # true: placeholder stages made the data up, it is not recognized in the video
    created_at: dt.datetime
    started_at: dt.datetime | None
    finished_at: dt.datetime | None


class RunItem(Run):
    is_active: bool


class RunList(Page):
    items: list[RunItem]


class Stage(BaseModel):
    stage: str
    status: str
    gate: str | None
    queue: str | None  # None for a guest
    attempt: int | None
    failures: int | None
    progress: float
    needs_input: Json | None
    cached: bool | None
    error_code: str | None


class RunOut(Run):
    stages: list[Stage]


class CarriedCorrections(BaseModel):
    applied: int
    unmatched: int


class RunActivated(BaseModel):
    active_run_id: uuid.UUID
    corrections: CarriedCorrections


class RunsResumed(BaseModel):
    resumed_runs: list[uuid.UUID]


# ---------- corrections ----------
class CorrectionCreated(BaseModel):
    id: int


class CorrectionReverted(BaseModel):
    reverted: int


class Correction(BaseModel):
    id: int
    run_id: uuid.UUID
    target_kind: str
    target_id: int | None
    action: str
    payload: Json
    anchor: Json | None
    match_status: str
    match_reason: str | None
    created_at: dt.datetime
    reverted_at: dt.datetime | None


class CorrectionList(Page):
    items: list[Correction]


# ---------- report ----------
class ReportTeam(BaseModel):
    side: str
    is_ours: bool
    kit_color: str | None


class ReportMatch(BaseModel):
    match_id: uuid.UUID
    sport: str
    played_at: dt.date | None
    pitch_length_cm: int
    pitch_width_cm: int
    teams: list[ReportTeam] | None
    active_run_id: uuid.UUID | None
    synthetic: bool | None = None  # true: placeholder stages made the data up


class TypeConfidence(BaseModel):
    type_code: str
    n: int
    n_low_conf: int
    mean_conf: float | None


class Summary(BaseModel):
    match: ReportMatch | None
    status: str
    confidence: list[TypeConfidence]
    n_metrics: int


class Event(BaseModel):
    event_ref: str
    type_code: str
    period_no: int | None
    t_ms: int
    t_end_ms: int | None
    team_side: str | None
    x_cm: int | None
    y_cm: int | None
    x_att_cm: int | None
    y_att_cm: int | None
    outcome: str | None
    confidence: float | None
    source: str
    attrs: Json
    is_corrected: bool


class EventCursor(BaseModel):
    after_t_ms: int
    after_ref: str


class EventPage(Page):
    items: list[Event]
    next: EventCursor | None = Field(deprecated=True, description="use next_cursor")


class Metric(BaseModel):
    metric_id: int
    name: str
    scope: str
    team_side: str | None
    track_id: int | None
    period_no: int | None
    value: float
    unit: str | None
    n_samples: int | None
    ci_low: float | None
    ci_high: float | None


class MetricList(BaseModel):
    items: list[Metric]
    pending_recalculation: bool  # a correction was made and the numbers do not include it yet (a few seconds)


class Clip(BaseModel):
    clip_id: int
    kind: str
    t_start_ms: int
    t_end_ms: int
    reason_code: str | None
    params: Json | None
    priority: float | None
    event_id: int | None


class ClipList(Page):
    items: list[Clip]


class Track(BaseModel):
    track_id: int
    role: str | None
    team_side: str | None
    position_role: str | None
    position_role_conf: float | None
    t_first_ms: int | None
    t_last_ms: int | None
    mean_conf: float | None


class TrackList(Page):
    items: list[Track]


class Phase(BaseModel):
    t_start_ms: int
    t_end_ms: int
    kind: str
    team_side: str | None


class Period(BaseModel):
    period_no: int
    kind: str | None
    t_start_ms: int
    t_end_ms: int
    side_a_attacks: str | None
    source: str | None


class PeriodList(BaseModel):
    items: list[Period]
    events_outside: int  # events of the active run that lie in none of the periods (0 without periods)


class Timeline(BaseModel):
    phases: list[Phase]
    periods: list[Period]
    synthetic: bool | None = None  # made-up data, see Run


class Media(BaseModel):
    run_id: uuid.UUID
    video: str | None
    viewer_index: str | None
    viewer_chunk_template: str | None


# ---------- share links ----------
class ShareCreated(BaseModel):
    id: uuid.UUID
    token: str  # only here, and again for a repeated request with the same Idempotency-Key
    expires_at: dt.datetime
    path: str


class Share(BaseModel):
    id: uuid.UUID
    created_at: dt.datetime
    expires_at: dt.datetime
    revoked_at: dt.datetime | None


class ShareList(BaseModel):
    items: list[Share]


class ShareRevoked(BaseModel):
    revoked: uuid.UUID


# ---------- questions ----------
class QuestionAccepted(BaseModel):
    hypothesis_id: uuid.UUID


class Hypothesis(BaseModel):
    id: uuid.UUID
    match_id: uuid.UUID
    question: str
    status: str
    kind: str | None
    verdict: str | None
    reason: str | None
    answer_text: str | None
    text_source: str | None
    answer_status: str | None
    assumptions: list[Any] | None
    warnings: list[AnswerWarning]
    error: Json | None
    llm_calls: int | None
    created_at: dt.datetime
    finished_at: dt.datetime | None


class HypothesisOut(Hypothesis):
    results: Any = None


class HypothesisList(Page):
    items: list[Hypothesis]


class ConsentRecord(BaseModel):
    id: int
    scope: list[str]
    terms_version: str
    accepted_by: str
    guardian_consent: bool
    has_minors: bool
    note: str | None
    accepted_at: dt.datetime


class ConsentWithdrawalOut(BaseModel):
    id: int
    scope: list[str]
    last_consent_id: int
    requested_by: str
    note: str | None
    author: str
    withdrawn_at: dt.datetime


class ConsentState(BaseModel):
    """What the admin sees: the valid scope now, every record and every withdrawal (records are never edited)."""
    scope: list[str]
    records: list[ConsentRecord]
    withdrawals: list[ConsentWithdrawalOut]

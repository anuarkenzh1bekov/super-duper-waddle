"""Settings of all services from environment variables with the prefix ``AF_``. docker-compose.yml gives every service only
the variables it needs, and their values come from ``.env`` (see scripts/make_env.py)."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from af_contracts import STAGES


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="AF_", extra="ignore")

    # --- logs ---
    log_level: str = "INFO"  # DEBUG also prints full tracebacks
    log_format: Literal["json", "text"] = "json"  # text is easier to read in `docker compose logs`

    # --- DB: each service has its own DSN with its own role ---
    database_url: str = "postgresql://api_rw@127.0.0.1:5432/actionflow"
    db_pool_min: int = 1
    db_pool_max: int = 10
    db_statement_timeout_seconds: float = 30.0  # 0 = none; the pipeline writes whole matches and gets more in compose
    db_lock_timeout_seconds: float = 10.0

    # --- S3 (MinIO) ---
    s3_endpoint_url: str | None = None  # internal address
    s3_presign_endpoint_url: str | None = None  # address reachable by the browser (if different)
    s3_region: str = "us-east-1"
    s3_bucket: str = "actionflow"
    s3_access_key: str = ""
    s3_secret_key: str = ""

    # --- Queue ---
    redis_url: str = "redis://127.0.0.1:6379/0"

    # --- api: access ---
    admin_token_hash: str = ""  # sha256 hex of the admin token; empty = login disabled
    session_ttl_seconds: int = 12 * 3600
    share_session_ttl_seconds: int = 6 * 3600
    share_link_default_days: int = 30
    # The token of a link is computed from this and the id of the link, so a repeated request gets the same token although
    # only its hash is stored. Links work without it and after a change of it, only the repetition is refused.
    share_link_secret: SecretStr = SecretStr("")
    cookie_name: str = "af_session"
    share_cookie_name: str = "af_share"  # its own cookie: opening a link must not end the session of the admin
    cookie_secure: bool = True
    cookie_samesite: Literal["lax", "strict", "none"] = "strict"
    frontend_url: str = "http://localhost:5173"
    api_docs: bool = True  # /v1/docs and /v1/openapi.json, open to everybody
    cors_origins: list[str] = Field(default_factory=lambda: ["http://localhost:5173"])

    # --- Upload and validation limits ---
    max_upload_bytes: int = 12 * 1024**3
    upload_part_bytes: int = 64 * 1024**2
    upload_session_ttl_hours: int = 48
    max_video_seconds: int = 3 * 3600
    min_video_seconds: int = 60
    min_video_height_reject: int = 360
    min_video_height_warn: int = 720
    presign_ttl_seconds: int = 3600

    # --- Pipeline ---
    heartbeat_interval_seconds: float = 10.0
    heartbeat_timeout_seconds: float = 60.0
    queued_timeout_seconds: float = 180.0
    stage_max_attempts: int = 3
    stage_retry_base_seconds: float = 5.0  # pause before a retry: base, base*4, ...; 0 = retry at once
    stage_timeout_seconds: float = 2 * 3600.0  # a stage attempt running longer is stopped and counts as a failure
    stage_timeouts: dict[str, float] = Field(default_factory=dict)  # for single stages, e.g. {"detect": 21600}
    max_active_runs_per_match: int = 3
    artifact_root: str = "s3"  # "s3" or a path to a local folder (for development and tests)
    mock_stages: bool = True  # no models yet: placeholder stages
    # "ffmpeg" makes the real 720p video of the report; "mock" writes a text file instead of it
    proxy_stage: Literal["mock", "ffmpeg"] = "mock"
    failed_run_files_keep_days: int = Field(default=30, ge=0)  # files of failed and canceled runs; 0 = keep forever
    # files of finished runs that are not shown any more; 0 = keep forever. Such a run can then not be activated again.
    old_run_files_keep_days: int = Field(default=0, ge=0)
    video_probe: Literal["ffprobe", "mock"] = "ffprobe"  # "mock" accepts any file as a normal 1080p video
    allow_failure_injection: bool = False  # lets the api accept overrides.mock.fail (tests and demos only)

    pipeline_version: str = ""  # stored with every run; empty = a hash of the source files, see af_common/runs.py
    pipeline_metrics_port: int = 9101  # scheduler exposes Prometheus metrics here; 0 disables

    # --- rate limits (in memory, per api process) ---
    rate_limit_enabled: bool = True
    rate_limit_ip_per_minute: int = 600
    rate_limit_media_per_minute: int = 3000  # access checks for video ranges and viewer chunks
    rate_limit_login_failures_per_10min: int = 10
    rate_limit_questions_per_minute: int = 10
    rate_limit_questions_per_day: int = 100
    rate_limit_uploads_per_hour: int = 10
    # Host name or address of the proxy in front of the api. X-Forwarded-For is believed only when the request comes from
    # there: everybody else could write any address into it and get around the limits. Empty = no proxy.
    trusted_proxy: str = ""

    # --- agent ---
    # The vendor is a setting. Empty = pick "anthropic" when its key is set, otherwise the agent answers "unavailable".
    llm_provider: Literal["", "none", "anthropic", "openai_compatible"] = ""
    llm_model: str = ""  # empty = the default of the provider
    llm_api_key: SecretStr = SecretStr("")  # lives only in the agent container, never logged
    llm_base_url: str = ""  # required for openai_compatible, e.g. http://ollama:11434/v1
    llm_max_tokens: int = 16_000  # includes the hidden reasoning of models that think before they answer
    llm_timeout_seconds: float = 60.0
    # how long Claude thinks before it answers; "" = do not send it (older models do not accept the parameter)
    llm_effort: Literal["", "low", "medium", "high", "xhigh", "max"] = "medium"
    anthropic_api_key: SecretStr = SecretStr("")  # older name of llm_api_key for the anthropic provider
    agent_deadline_seconds: float = 120.0  # no new model call is started after this; the answer falls back to a template
    agent_max_questions: int = Field(default=4, ge=1, le=64)  # answered at the same time; more are refused as agent_busy
    agent_service_token_hash: str = ""  # sha256 hex of the token the api sends to the agent
    agent_service_token: SecretStr = SecretStr("")  # the token itself, used by the api when calling the agent
    agent_url: str = "http://agent:8100"
    agent_call_timeout_seconds: float = 10.0

    @field_validator("stage_timeouts")
    @classmethod
    def _known_stages(cls, v: dict[str, float]) -> dict[str, float]:
        if bad := [k for k, s in v.items() if k not in STAGES or s <= 0]:
            raise ValueError(f"unknown stage or a limit that is not positive: {', '.join(bad)}")
        return v

    def stage_timeout(self, stage: str) -> float:
        return self.stage_timeouts.get(stage, self.stage_timeout_seconds)

    @property
    def longest_stage_timeout(self) -> float:
        return max([self.stage_timeout_seconds, *self.stage_timeouts.values()])


@lru_cache
def get_settings() -> Settings:
    return Settings()

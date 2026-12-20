"""Settings from environment variables (prefix ``AF_``). Secrets are read from env or from files
(``AF_DATABASE_URL_FILE`` and the like are not needed: docker secrets are mounted and exported to env
by the entrypoint)."""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="AF_", extra="ignore")

    # --- DB: each service has its own DSN with its own role ---
    database_url: str = "postgresql://api_rw@127.0.0.1:5432/actionflow"
    db_pool_min: int = 1
    db_pool_max: int = 10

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
    cookie_name: str = "af_session"
    cookie_secure: bool = True
    cookie_samesite: str = "strict"
    frontend_url: str = "http://localhost:5173"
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
    max_active_runs_per_match: int = 3
    artifact_root: str = "s3"  # "s3" or a path to a local folder (for development and tests)
    mock_stages: bool = True  # no models yet: placeholder stages

    pipeline_version: str = "dev"
    pipeline_metrics_port: int = 9101  # scheduler exposes Prometheus metrics here; 0 disables

    # --- rate limits (in memory, per api process) ---
    rate_limit_enabled: bool = True
    rate_limit_ip_per_minute: int = 600
    rate_limit_login_failures_per_10min: int = 10
    rate_limit_questions_per_minute: int = 10
    rate_limit_questions_per_day: int = 100
    rate_limit_uploads_per_hour: int = 10
    trust_forwarded_for: bool = False  # true only behind a proxy that sets X-Forwarded-For (Caddy does)

    # --- agent ---
    anthropic_api_key: SecretStr = SecretStr("")  # lives only in the agent container, never logged
    agent_llm_model: str = "claude-sonnet-5-5"
    agent_llm_max_tokens: int = 1024
    agent_llm_timeout_seconds: float = 30.0
    agent_service_token_hash: str = ""  # sha256 hex of the token the api sends to the agent
    agent_service_token: SecretStr = SecretStr("")  # the token itself, used by the api when calling the agent
    agent_url: str = "http://agent:8100"
    agent_call_timeout_seconds: float = 10.0


@lru_cache
def get_settings() -> Settings:
    return Settings()

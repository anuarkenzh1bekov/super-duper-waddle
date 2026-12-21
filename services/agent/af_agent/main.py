"""Entry point: wires the Postgres backend and the Anthropic provider into the internal service.

Run with: uvicorn af_agent.main:create --factory --host 0.0.0.0 --port 8100
"""

from __future__ import annotations

from fastapi import FastAPI

from af_agent.llm_anthropic import AnthropicProvider
from af_agent.pg_backend import PgBackend
from af_agent.server import create_app
from af_agent.store import PgStore
from af_common.db import Database
from af_common.jsonlog import setup_logging
from af_common.settings import get_settings


def create() -> FastAPI:
    setup_logging()
    s = get_settings()
    db = Database(s.database_url, min_size=1, max_size=s.db_pool_max)  # DSN uses the agent_ro role
    db.open()
    store = PgStore(db)
    store.fail_stale()
    return create_app(s, lambda match_id: _checked(PgBackend(db, match_id)), AnthropicProvider(s), store)


def _checked(backend: PgBackend) -> PgBackend:
    _ = backend.sport  # raises LookupError when the match is not visible, which the service maps to 404
    return backend

"""Entry point: wires the Postgres backend and the configured model into the internal service.

Run with: uvicorn af_agent.main:create --factory --host 0.0.0.0 --port 8100
"""

from __future__ import annotations

import asyncio
import contextlib
import logging

from fastapi import FastAPI

from af_agent.llm import make_provider
from af_agent.pg_backend import PgBackend
from af_agent.server import create_app
from af_agent.store import PgStore
from af_common.db import Database
from af_common.jsonlog import setup_logging
from af_common.settings import get_settings

log = logging.getLogger("af.agent")
SWEEP_S = 60.0


def create() -> FastAPI:
    s = get_settings()
    setup_logging(s.log_level, s.log_format)
    db = Database(s.database_url, min_size=1, max_size=s.db_pool_max)  # DSN uses the agent_ro role
    store = PgStore(db)
    longest = s.agent_deadline_seconds + 2 * s.llm_timeout_seconds + 60  # a question cannot run longer than this

    async def sweep() -> None:
        """An answer can be lost (the database was away when it was ready): such a question must not hang forever."""
        while True:
            await asyncio.sleep(SWEEP_S)
            try:
                n = await asyncio.to_thread(store.fail_stale, longest)
            except Exception:  # noqa: BLE001 - tried again in a minute
                log.warning("could not look for lost questions", exc_info=True)
                continue
            if n:
                log.error("%d question(s) got no answer in %d s and were closed as failed", n, longest)

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            db.open()
            n = store.fail_stale(0)  # one agent process: whatever is running now belonged to the previous one
        except Exception:
            log.critical("the agent cannot start: the database does not answer", exc_info=True)
            raise
        if n:
            log.warning("%d question(s) were interrupted by the restart and closed as failed", n)
        task = asyncio.create_task(sweep())
        log.info("the agent is ready")
        yield
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        db.close()

    return create_app(s, lambda match_id: _checked(PgBackend(db, match_id)), make_provider(s), store, lifespan)


def _checked(backend: PgBackend) -> PgBackend:
    _ = backend.sport  # raises LookupError when the match is not visible, which the service maps to 404
    return backend

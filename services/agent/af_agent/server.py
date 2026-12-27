"""Internal HTTP service of the agent. Only the api calls it, authenticated with a service token.

The question text is user input: it is passed to the planner and never written to logs.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Response
from pydantic import BaseModel, Field

from af_agent.llm import LLMProvider, Unavailable
from af_agent.model import DataBackend
from af_agent.planner import Agent
from af_agent.store import HypothesisStore
from af_common.jsonlog import log_context
from af_common.settings import Settings
from af_common.tokens import verify_token
from af_contracts import MAX_QUESTION_CHARS

log = logging.getLogger("af.agent")


class AskIn(BaseModel):
    match_id: uuid.UUID
    question: str = Field(min_length=1, max_length=MAX_QUESTION_CHARS)
    # chosen by the api from the Idempotency-Key, so that a repeated request finds the question instead of asking it again
    hypothesis_id: uuid.UUID | None = None


def create_app(settings: Settings, backend_factory: Callable[[str], DataBackend], llm: LLMProvider,
               store: HypothesisStore, lifespan: Any = None) -> FastAPI:
    app = FastAPI(title="ActionFlow agent (internal)", docs_url=None, openapi_url=None, redoc_url=None,
                  lifespan=lifespan)
    agent = Agent(llm, deadline_s=settings.agent_deadline_seconds)
    # A question takes up to two minutes of waiting for the model. Questions have threads of their own, so that they
    # cannot take all threads of the web server, and those over the limit are refused instead of piling up.
    slots = threading.BoundedSemaphore(settings.agent_max_questions)
    app.state.questions = pool = ThreadPoolExecutor(settings.agent_max_questions, thread_name_prefix="question")

    def service_auth(x_service_token: str = Header(default="")) -> None:
        if not verify_token(x_service_token, settings.agent_service_token_hash):
            log.warning("a request was refused: AF_AGENT_SERVICE_TOKEN of the api does not match"
                        " AF_AGENT_SERVICE_TOKEN_HASH of the agent")
            raise HTTPException(status_code=401)

    def backend_of(match_id: uuid.UUID) -> DataBackend:
        if isinstance(llm, Unavailable):
            log.warning("a question was refused: %s", llm.why)
            raise HTTPException(status_code=503)
        try:
            return backend_factory(str(match_id))
        except LookupError as e:
            raise HTTPException(status_code=404) from e

    @app.get("/healthz")
    def healthz():
        return {"status": "ok", "llm": f"unavailable: {llm.why}" if isinstance(llm, Unavailable) else "configured"}

    def _run(hypothesis_id: str, match_id: str, request_id: str, question: str,
             backend: DataBackend) -> None:
        """Runs after the answer was sent, so nothing above it can report a failure: everything is logged here."""
        start = time.monotonic()
        with log_context(hypothesis_id=hypothesis_id, match_id=match_id, request_id=request_id):
            try:
                a = agent.ask(question, backend)
                if not store.finish(match_id, hypothesis_id, a):
                    log.warning("the answer was not stored: the question was closed before it was answered")
                    return
            except Exception:  # noqa: BLE001 - the cause goes to the log, the row gets a code
                log.error("the question could not be answered", exc_info=True)
                try:
                    store.fail(match_id, hypothesis_id, "internal_error")
                except Exception:  # noqa: BLE001 - the sweeper closes the row later
                    log.error("the failure could not be stored; the question stays open for a few minutes",
                              exc_info=True)
                return
            log.log(logging.WARNING if a.status == "error" else logging.INFO, "question %s in %.1f s%s", a.status,
                    time.monotonic() - start, f": {a.error}" if a.error else "",
                    extra={"kind": a.kind, "verdict": a.verdict, "text_source": a.text_source,
                           "llm_calls": a.llm_calls, "warnings": a.warnings})

    @app.post("/internal/v1/hypotheses", status_code=202, dependencies=[Depends(service_auth)])
    def create_hypothesis(body: AskIn, response: Response, x_request_id: str = Header(default="")):
        """Store the question, answer it in the background, return the id right away (200: it was asked before)."""
        backend = backend_of(body.match_id)
        if not slots.acquire(blocking=False):
            log.warning("a question was refused: %d are being answered already (AF_AGENT_MAX_QUESTIONS)",
                        settings.agent_max_questions)
            raise HTTPException(status_code=429)
        try:
            hid = store.create(str(body.match_id), body.question, getattr(backend, "active_run_id", None),
                               str(body.hypothesis_id) if body.hypothesis_id else None)
            if hid is None:
                slots.release()
                response.status_code = 200
                return {"hypothesis_id": str(body.hypothesis_id)}
            job = pool.submit(_run, hid, str(body.match_id), x_request_id[:100], body.question, backend)
        except BaseException:
            slots.release()
            raise
        job.add_done_callback(lambda _: slots.release())
        return {"hypothesis_id": hid}

    return app

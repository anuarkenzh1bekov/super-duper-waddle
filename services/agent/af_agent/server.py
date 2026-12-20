"""Internal HTTP service of the agent. Only the api calls it, authenticated with a service token.

The question text is user input: it is passed to the planner and never written to logs.
"""

from __future__ import annotations

import dataclasses
import uuid
from collections.abc import Callable

from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from af_agent.model import DataBackend
from af_agent.planner import MAX_QUESTION_CHARS, Agent, LLMProvider
from af_agent.store import HypothesisStore
from af_common.settings import Settings
from af_common.tokens import verify_token


class AskIn(BaseModel):
    match_id: uuid.UUID
    question: str = Field(min_length=1, max_length=MAX_QUESTION_CHARS)


def create_app(settings: Settings, backend_factory: Callable[[str], DataBackend], llm: LLMProvider,
               store: HypothesisStore | None = None) -> FastAPI:
    app = FastAPI(title="ActionFlow agent (internal)", docs_url=None, openapi_url=None, redoc_url=None)
    agent = Agent(llm)

    def service_auth(x_service_token: str = Header(default="")) -> None:
        if not verify_token(x_service_token, settings.agent_service_token_hash):
            raise HTTPException(status_code=401)

    @app.get("/healthz")
    def healthz():
        return {"status": "ok"}

    @app.post("/internal/v1/ask", dependencies=[Depends(service_auth)])
    def ask(body: AskIn):
        try:
            backend = backend_factory(str(body.match_id))
            answer = agent.ask(body.question, backend)
        except LookupError:
            raise HTTPException(status_code=404) from None
        return dataclasses.asdict(answer)

    def _run(hypothesis_id: str, question: str, backend: DataBackend) -> None:
        try:
            store.finish(hypothesis_id, agent.ask(question, backend))
        except Exception:  # noqa: BLE001 - never leave a row 'running'; details stay out of the DB and logs
            store.fail(hypothesis_id, "internal_error")

    @app.post("/internal/v1/hypotheses", status_code=202, dependencies=[Depends(service_auth)])
    def create_hypothesis(body: AskIn, background: BackgroundTasks):
        """Store the question, answer it in the background, return the id right away."""
        if store is None:
            raise HTTPException(status_code=501)
        try:
            backend = backend_factory(str(body.match_id))
        except LookupError:
            raise HTTPException(status_code=404) from None
        hid = store.create(str(body.match_id), body.question, getattr(backend, "active_run_id", None))
        background.add_task(_run, hid, body.question, backend)
        return {"hypothesis_id": hid}

    return app

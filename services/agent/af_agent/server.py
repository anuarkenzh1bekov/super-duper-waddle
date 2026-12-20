"""Internal HTTP service of the agent. Only the api calls it, authenticated with a service token.

The question text is user input: it is passed to the planner and never written to logs.
"""

from __future__ import annotations

import dataclasses
import uuid
from collections.abc import Callable

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from af_agent.model import DataBackend
from af_agent.planner import MAX_QUESTION_CHARS, Agent, LLMProvider
from af_common.settings import Settings
from af_common.tokens import verify_token


class AskIn(BaseModel):
    match_id: uuid.UUID
    question: str = Field(min_length=1, max_length=MAX_QUESTION_CHARS)


def create_app(settings: Settings, backend_factory: Callable[[str], DataBackend], llm: LLMProvider) -> FastAPI:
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

    return app

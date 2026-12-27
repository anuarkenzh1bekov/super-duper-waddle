"""HTTP client for the internal agent service."""

from __future__ import annotations

import uuid
from typing import Protocol

import httpx

from af_common.jsonlog import context
from af_common.settings import Settings


class AgentUnavailable(Exception):
    pass


class AgentBusy(AgentUnavailable):
    """The agent works but answers as many questions as it can right now."""


class AgentClient(Protocol):
    def ask(self, match_id: uuid.UUID, question: str, hypothesis_id: uuid.UUID | None = None) -> str:
        """The id of the stored question. A question with ``hypothesis_id`` that is there already is not asked again."""
        ...


class HttpAgentClient:
    def __init__(self, settings: Settings) -> None:
        self.url = settings.agent_url.rstrip("/")
        self.token = settings.agent_service_token.get_secret_value()
        self.timeout = settings.agent_call_timeout_seconds

    def ask(self, match_id: uuid.UUID, question: str, hypothesis_id: uuid.UUID | None = None) -> str:
        body = {"match_id": str(match_id), "question": question}
        if hypothesis_id is not None:
            body["hypothesis_id"] = str(hypothesis_id)
        try:
            r = httpx.post(f"{self.url}/internal/v1/hypotheses", json=body,
                           headers={"x-service-token": self.token, "x-request-id": context("request_id")},
                           timeout=self.timeout)
            r.raise_for_status()
            return r.json()["hypothesis_id"]
        except httpx.HTTPStatusError as e:
            code = e.response.status_code
            if code == 429:
                raise AgentBusy("the agent answers AF_AGENT_MAX_QUESTIONS questions already") from e
            why = {401: "it does not accept AF_AGENT_SERVICE_TOKEN (compare its sha256 with AF_AGENT_SERVICE_TOKEN_HASH)",
                   503: "no language model is configured"}.get(code, "see its log")
            raise AgentUnavailable(f"the agent answered {code}: {why}") from e
        except httpx.HTTPError as e:
            raise AgentUnavailable("the agent does not answer") from e
        except (KeyError, ValueError) as e:
            raise AgentUnavailable("the agent sent an answer in an unknown format") from e

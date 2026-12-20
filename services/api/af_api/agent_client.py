"""HTTP client for the internal agent service."""

from __future__ import annotations

import uuid
from typing import Protocol

import httpx

from af_common.settings import Settings


class AgentUnavailable(Exception):
    pass


class AgentClient(Protocol):
    def ask(self, match_id: uuid.UUID, question: str) -> str: ...


class HttpAgentClient:
    def __init__(self, settings: Settings) -> None:
        self.url = settings.agent_url.rstrip("/")
        self.token = settings.agent_service_token.get_secret_value()
        self.timeout = settings.agent_call_timeout_seconds

    def ask(self, match_id: uuid.UUID, question: str) -> str:
        try:
            r = httpx.post(f"{self.url}/internal/v1/hypotheses", json={"match_id": str(match_id), "question": question},
                           headers={"x-service-token": self.token}, timeout=self.timeout)
            r.raise_for_status()
            return r.json()["hypothesis_id"]
        except (httpx.HTTPError, KeyError, ValueError) as e:
            raise AgentUnavailable(type(e).__name__) from e

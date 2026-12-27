"""The language model behind one small interface, so the vendor is a setting and not a decision in the code.

A new vendor needs a class with ``complete(system, user, timeout_s)`` that makes one request and raises
``LLMError(reason)``, and a branch in ``make_provider``. Repeating a failed request is not its job: the planner does it,
because it has to check the consent and the time before every request."""

from __future__ import annotations

import logging
import time
from typing import Protocol

from af_common.settings import Settings

log = logging.getLogger("af.agent.llm")


class LLMError(Exception):
    """The model did not give a usable answer. ``reason`` is a short code that is safe to show and to store."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class LLMProvider(Protocol):
    def complete(self, system: str, user: str, timeout_s: float | None = None) -> str:
        """Make one request and return the text of the model. Implementations hide the vendor. ``timeout_s`` is the
        time left for the whole question: the request never takes longer."""


class Unavailable:
    """Stands in when no model is configured: the service runs, questions are refused with a clear reason."""

    def __init__(self, why: str) -> None:
        self.why = why

    def complete(self, system: str, user: str, timeout_s: float | None = None) -> str:
        raise LLMError("not_configured")


class Call:
    """Logs one request: what it cost or why it failed. Never the prompt, the answer or the key."""

    def __init__(self, provider: str, model: str) -> None:
        self.fields = {"provider": provider, "model": model}
        self.start = time.monotonic()

    def _ms(self) -> int:
        return round((time.monotonic() - self.start) * 1000)

    def done(self, **fields: object) -> None:
        log.info("the model answered in %d ms", self._ms(), extra=self.fields | fields)

    def failed(self, reason: str, detail: str = "", **fields: object) -> LLMError:
        log.warning("the model call failed after %d ms: %s%s", self._ms(), reason, f" ({detail[:300]})" if detail else "",
                    extra=self.fields | {"reason": reason} | fields)
        return LLMError(reason)


def http_reason(status: int) -> str:
    if status in (401, 403):
        return "bad_key"
    if status == 404:
        return "unknown_model"
    if status == 429:
        return "rate_limited"
    return "bad_request" if status < 500 else "provider_error"


def make_provider(s: Settings) -> LLMProvider:
    key = s.llm_api_key.get_secret_value() or s.anthropic_api_key.get_secret_value()
    kind = s.llm_provider or ("anthropic" if s.anthropic_api_key.get_secret_value() else "none")
    missing = None
    if kind == "none":
        missing = "no model is chosen: set AF_LLM_PROVIDER to anthropic or openai_compatible"
    elif kind == "anthropic" and not key:
        missing = "AF_LLM_API_KEY is empty"
    elif kind == "openai_compatible" and not s.llm_base_url:
        missing = "AF_LLM_BASE_URL is empty"
    elif kind == "openai_compatible" and not s.llm_model:
        missing = "AF_LLM_MODEL is empty"
    if missing:
        log.warning("questions will be refused: %s", missing)
        return Unavailable(missing)
    if kind == "anthropic":
        from af_agent.llm_anthropic import AnthropicProvider

        return AnthropicProvider(s)
    from af_agent.llm_openai import OpenAICompatibleProvider

    return OpenAICompatibleProvider(s)

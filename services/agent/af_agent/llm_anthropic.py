"""Anthropic implementation of the LLMProvider interface.

The only module that imports the vendor SDK. The key comes from settings (a SecretStr) and is never
logged. Errors are converted to LLMError so callers do not depend on the SDK's exception types.
"""

from __future__ import annotations

import logging
from typing import Any

from af_agent.planner import LLMError
from af_common.settings import Settings

log = logging.getLogger("af.agent.llm")


class AnthropicProvider:
    def __init__(self, settings: Settings, client: Any | None = None) -> None:
        self.model = settings.agent_llm_model
        self.max_tokens = settings.agent_llm_max_tokens
        if client is None:
            import anthropic

            key = settings.anthropic_api_key.get_secret_value()
            if not key:
                raise LLMError("AF_ANTHROPIC_API_KEY is not set")
            client = anthropic.Anthropic(api_key=key, timeout=settings.agent_llm_timeout_seconds, max_retries=2)
        self.client = client

    def complete(self, system: str, user: str) -> str:
        try:
            resp = self.client.messages.create(
                model=self.model, max_tokens=self.max_tokens, system=system,
                messages=[{"role": "user", "content": user}])
        except Exception as e:  # noqa: BLE001 - vendor errors vary; log the type only, never the prompt
            log.warning("llm call failed: %s", type(e).__name__)
            raise LLMError("llm_call_failed") from e
        text = "".join(b.text for b in resp.content if getattr(b, "type", None) == "text")
        if not text.strip():
            raise LLMError("empty_response")
        return text

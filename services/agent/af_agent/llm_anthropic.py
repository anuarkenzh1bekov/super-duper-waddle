"""Claude through the official SDK. The only module that knows the SDK."""

from __future__ import annotations

from typing import Any

import anthropic

from af_agent.llm import Call, http_reason
from af_common.settings import Settings

DEFAULT_MODEL = "claude-sonnet-5-5"


class AnthropicProvider:
    def __init__(self, s: Settings, client: anthropic.Anthropic | None = None) -> None:
        self.model = s.llm_model or DEFAULT_MODEL
        self.max_tokens = s.llm_max_tokens
        self.effort, self.timeout = s.llm_effort, s.llm_timeout_seconds
        key = s.llm_api_key.get_secret_value() or s.anthropic_api_key.get_secret_value()
        self.client = client or anthropic.Anthropic(
            api_key=key, base_url=s.llm_base_url or None, timeout=s.llm_timeout_seconds, max_retries=0
        )

    def complete(self, system: str, user: str, timeout_s: float | None = None) -> str:
        timeout = self.timeout if timeout_s is None else min(self.timeout, timeout_s)
        call = Call("anthropic", self.model)
        extra: dict[str, Any] = {"output_config": {"effort": self.effort}} if self.effort else {}
        try:
            m = self.client.with_options(timeout=timeout).messages.create(
                model=self.model,
                max_tokens=self.max_tokens,
                system=system,
                messages=[{"role": "user", "content": user}],
                **extra,
            )
        except anthropic.APIStatusError as e:
            body = e.body if isinstance(e.body, dict) else {}
            error = body.get("error")
            message = str(error.get("message") or "") if isinstance(error, dict) else ""
            raise call.failed(http_reason(e.status_code), message, http_status=e.status_code,
                              provider_request_id=e.request_id) from e
        except anthropic.APITimeoutError as e:
            raise call.failed("timeout") from e
        except anthropic.APIConnectionError as e:
            raise call.failed("unreachable", repr(e.__cause__)) from e
        meta = {"provider_request_id": m._request_id, "stop_reason": m.stop_reason,
                "tokens_in": m.usage.input_tokens, "tokens_out": m.usage.output_tokens}
        if m.stop_reason == "refusal":
            raise call.failed("refused", **meta)
        if m.stop_reason in ("max_tokens", "model_context_window_exceeded"):
            raise call.failed("cut_off", "raise AF_LLM_MAX_TOKENS", **meta)
        text = "".join(b.text for b in m.content if b.type == "text")
        if not text.strip():
            raise call.failed("empty", **meta)
        call.done(**meta)
        return text

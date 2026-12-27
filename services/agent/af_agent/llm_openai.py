"""Any server with the ``/chat/completions`` interface: OpenAI, Ollama, vLLM, LM Studio, OpenRouter and others.

They do not agree on the name of the limit for the length of an answer: ``max_tokens`` is understood by nearly all of them, but
newer models of OpenAI refuse it and want ``max_completion_tokens``. The provider starts with the first name and changes to
the second one when the server asks for it."""

from __future__ import annotations

import httpx

from af_agent.llm import Call, http_reason
from af_common.settings import Settings


class OpenAICompatibleProvider:
    def __init__(self, s: Settings, client: httpx.Client | None = None) -> None:
        self.url = s.llm_base_url.rstrip("/") + "/chat/completions"
        self.model, self.max_tokens, self.limit_name = s.llm_model, s.llm_max_tokens, "max_tokens"
        key = s.llm_api_key.get_secret_value()
        self.headers = {"Authorization": f"Bearer {key}"} if key else {}
        self.timeout = s.llm_timeout_seconds
        self.client = client or httpx.Client(timeout=s.llm_timeout_seconds)

    def complete(self, system: str, user: str, timeout_s: float | None = None) -> str:
        timeout = self.timeout if timeout_s is None else min(self.timeout, timeout_s)
        call = Call("openai_compatible", self.model)
        body = {
            "model": self.model,
            self.limit_name: self.max_tokens,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        }
        try:
            r = self.client.post(self.url, json=body, headers=self.headers, timeout=timeout)
        except httpx.TimeoutException as e:
            raise call.failed("timeout") from e
        except httpx.HTTPError as e:
            raise call.failed("unreachable", repr(e)) from e
        if r.status_code != 200:
            why = _explanation(r)
            if r.status_code == 400 and "max_tokens" in body and "max_completion_tokens" in why:
                self.limit_name = "max_completion_tokens"
                raise call.failed("provider_error", f"it wants max_completion_tokens, used from now on: {why}",
                                  http_status=r.status_code)  # a temporary reason: the planner asks once more
            raise call.failed(http_reason(r.status_code), why, http_status=r.status_code)
        try:
            data = r.json()
            choice = data["choices"][0]
            text, finish = choice["message"].get("content") or "", choice.get("finish_reason")
            usage = data.get("usage") or {}
        except (ValueError, KeyError, IndexError, TypeError, AttributeError) as e:
            raise call.failed("bad_answer", f"not a chat completion: {type(e).__name__}") from e
        meta = {"stop_reason": finish, "tokens_in": usage.get("prompt_tokens"),
                "tokens_out": usage.get("completion_tokens")}
        if finish == "content_filter":
            raise call.failed("refused", **meta)
        if finish == "length":
            raise call.failed("cut_off", "raise AF_LLM_MAX_TOKENS", **meta)
        if not text.strip():
            raise call.failed("empty", **meta)
        call.done(**meta)
        return text


def _explanation(r: httpx.Response) -> str:
    try:
        error = r.json()["error"]
        return str(error["message"] if isinstance(error, dict) else error)
    except (ValueError, KeyError, TypeError):
        return ""

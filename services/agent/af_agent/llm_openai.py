"""Any server with the ``/chat/completions`` interface: OpenAI, Ollama, vLLM, LM Studio, OpenRouter and others."""

from __future__ import annotations

import time

import httpx

from af_agent.llm import Call, http_reason
from af_common.settings import Settings


class OpenAICompatibleProvider:
    def __init__(self, s: Settings, client: httpx.Client | None = None, pause_s: float = 1.0) -> None:
        self.url = s.llm_base_url.rstrip("/") + "/chat/completions"
        self.model, self.max_tokens, self.pause_s = s.llm_model, s.llm_max_tokens, pause_s
        key = s.llm_api_key.get_secret_value()
        self.headers = {"Authorization": f"Bearer {key}"} if key else {}
        self.client = client or httpx.Client(timeout=s.llm_timeout_seconds)

    def complete(self, system: str, user: str) -> str:
        call = Call("openai_compatible", self.model)
        body = {"model": self.model, "max_tokens": self.max_tokens,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
        try:
            r = self.client.post(self.url, json=body, headers=self.headers)
            if r.status_code == 429 or r.status_code >= 500:  # often passes on the second try
                time.sleep(self.pause_s)
                r = self.client.post(self.url, json=body, headers=self.headers)
        except httpx.TimeoutException as e:
            raise call.failed("timeout") from e
        except httpx.HTTPError as e:
            raise call.failed("unreachable", repr(e)) from e
        if r.status_code != 200:
            raise call.failed(http_reason(r.status_code), _explanation(r), http_status=r.status_code)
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

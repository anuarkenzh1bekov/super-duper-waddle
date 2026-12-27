"""Providers against a fake HTTP server: what is sent, and which reason a failure gets."""

import json
import logging

import anthropic
import httpx
import httpx2  # the SDK of Anthropic uses this one
import pytest

from af_agent.llm import LLMError, Unavailable, make_provider
from af_agent.llm_anthropic import AnthropicProvider
from af_agent.llm_openai import OpenAICompatibleProvider
from af_common.settings import Settings

KEY = "sk-secret-key"


def message(text="hello", stop="end_turn"):
    return {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-sonnet-5-5", "stop_reason": stop,
            "stop_sequence": None, "content": [{"type": "text", "text": text}] if text else [],
            "usage": {"input_tokens": 3, "output_tokens": 5}}


def chat(text="hello", finish="stop"):
    return {"choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": finish}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 5}}


def http(handler, seen, lib=httpx):
    def run(request):
        seen.append(request)
        return handler(request, lib)
    return lib.Client(transport=lib.MockTransport(run))


def reply(status, body=None):
    return lambda request, lib: lib.Response(status, json=body or {})


def claude(handler, seen, **kw):
    s = Settings(llm_provider="anthropic", llm_api_key=KEY, **kw)
    return AnthropicProvider(
        s, client=anthropic.Anthropic(api_key=KEY, max_retries=0, http_client=http(handler, seen, httpx2))
    )


def compatible(handler, seen, **kw):
    s = Settings(llm_provider="openai_compatible", llm_model="local", llm_base_url="http://llm:1/v1/", **kw)
    return OpenAICompatibleProvider(s, client=http(handler, seen))


def test_anthropic_request_and_answer():
    seen = []
    p = claude(reply(200, message("plan")), seen)
    assert p.complete("sys", "user") == "plan"
    body = json.loads(seen[0].content)
    assert body["model"] == "claude-sonnet-5-5" and body["max_tokens"] == 16_000 and body["system"] == "sys"
    assert body["output_config"] == {"effort": "medium"}
    assert not {"temperature", "top_p", "thinking"} & set(body)


def test_compatible_request_and_answer():
    seen = []
    p = compatible(reply(200, chat("plan")), seen, llm_api_key=KEY)
    assert p.complete("sys", "user") == "plan"
    assert str(seen[0].url) == "http://llm:1/v1/chat/completions"
    assert seen[0].headers["authorization"] == f"Bearer {KEY}"
    assert [m["role"] for m in json.loads(seen[0].content)["messages"]] == ["system", "user"]
    seen.clear()
    compatible(reply(200, chat()), seen).complete("s", "u")
    assert "authorization" not in seen[0].headers  # local servers need no key


def lost(request, lib):
    raise lib.ConnectError("refused")


def slow(request, lib):
    raise lib.ReadTimeout("slow")


@pytest.mark.parametrize("make", [claude, compatible])
@pytest.mark.parametrize("status, reason", [(401, "bad_key"), (403, "bad_key"), (404, "unknown_model"),
                                            (429, "rate_limited"), (400, "bad_request"), (500, "provider_error")])
def test_http_failures_get_a_reason_and_nothing_leaks(make, status, reason, caplog):
    caplog.set_level(logging.DEBUG, logger="af")
    error = {"type": "error", "error": {"type": "x", "message": "the provider explains"}}
    p = make(reply(status, error), [])
    with pytest.raises(LLMError) as e:
        p.complete("a private system prompt", "a private question")
    assert e.value.reason == reason
    text = " ".join(r.getMessage() for r in caplog.records)
    assert reason in text and "the provider explains" in text
    assert "private" not in text and KEY not in text


@pytest.mark.parametrize("make", [claude, compatible])
@pytest.mark.parametrize("handler, reason", [(lost, "unreachable"), (slow, "timeout")])
def test_connection_failures_get_a_reason(make, handler, reason):
    with pytest.raises(LLMError) as e:
        make(handler, []).complete("s", "u")
    assert e.value.reason == reason


@pytest.mark.parametrize("make, body, reason", [
    (claude, message("half", "max_tokens"), "cut_off"), (claude, message("", "refusal"), "refused"),
    (claude, message("  "), "empty"), (compatible, chat("half", "length"), "cut_off"),
    (compatible, chat("", "content_filter"), "refused"), (compatible, chat(None), "empty"),
    (compatible, {"unexpected": 1}, "bad_answer")])
def test_unusable_answers_get_a_reason(make, body, reason):
    with pytest.raises(LLMError) as e:
        make(reply(200, body), []).complete("s", "u")
    assert e.value.reason == reason


@pytest.mark.parametrize("make", [claude, compatible])
@pytest.mark.parametrize("status", [429, 503])
def test_a_provider_makes_one_request_and_leaves_the_repeating_to_the_planner(make, status):
    """Every request sends the data of the match, so the consent has to be read before each one."""
    seen = []
    with pytest.raises(LLMError):
        make(reply(status), seen).complete("s", "u")
    assert len(seen) == 1


@pytest.mark.parametrize("left, expected", [(None, 60), (30, 30), (500, 60)])
def test_a_request_gets_the_time_left_but_not_more_than_the_limit_of_one_call(left, expected):
    seen = []
    compatible(reply(200, chat()), seen, llm_timeout_seconds=60).complete("s", "u", timeout_s=left)
    assert seen[0].extensions["timeout"]["read"] == expected


@pytest.mark.parametrize("kw, why", [
    ({}, "AF_LLM_PROVIDER"), ({"llm_provider": "none"}, "AF_LLM_PROVIDER"),
    ({"llm_provider": "anthropic"}, "AF_LLM_API_KEY"), ({"llm_provider": "openai_compatible"}, "AF_LLM_BASE_URL"),
    ({"llm_provider": "openai_compatible", "llm_base_url": "http://x"}, "AF_LLM_MODEL")])
def test_missing_settings_make_the_model_unavailable_and_name_the_setting(kw, why, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    p = make_provider(Settings(**kw))
    assert isinstance(p, Unavailable) and why in p.why
    with pytest.raises(LLMError) as e:
        p.complete("s", "u")
    assert e.value.reason == "not_configured"


def test_the_provider_is_chosen_by_the_settings():
    assert isinstance(make_provider(Settings(anthropic_api_key=KEY)), AnthropicProvider)  # the older setting
    p = make_provider(Settings(llm_provider="openai_compatible", llm_base_url="http://x/v1", llm_model="m"))
    assert isinstance(p, OpenAICompatibleProvider)


def test_a_server_that_wants_the_other_name_of_the_limit_gets_it_on_the_next_request():
    """Newer models of OpenAI refuse max_tokens. The planner repeats a "provider_error" once, so the first question works too."""
    def openai(request, lib):
        if "max_tokens" in json.loads(request.content):
            return lib.Response(400, json={"error": {"message": "Unsupported parameter: 'max_tokens' is not supported with this"
                                                                " model. Use 'max_completion_tokens' instead."}})
        return lib.Response(200, json=chat("plan"))

    seen = []
    p = compatible(openai, seen, llm_max_tokens=77)
    with pytest.raises(LLMError) as e:
        p.complete("s", "u")
    assert e.value.reason == "provider_error"
    assert p.complete("s", "u") == "plan" and p.complete("s", "u") == "plan"
    assert [json.loads(r.content).get("max_completion_tokens") for r in seen] == [None, 77, 77]

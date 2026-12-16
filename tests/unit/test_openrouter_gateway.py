"""LLM_GATEWAY=openrouter (D-032): same models and prompts, OpenRouter's field names.
No test here touches the network."""

import json

import httpx
import pytest

from backend.llm.groq import (
    GROQ_BASE_URL,
    OPENROUTER_BASE_URL,
    GroqClient,
    GroqConfig,
    GroqConfigError,
    for_openrouter,
)

MODELS = {
    "GROQ_CHAT_MODEL": "openai/gpt-oss-20b",
    "GROQ_JUDGE_MODEL": "openai/gpt-oss-120b",
    "GROQ_MODERATION_MODEL": "openai/gpt-oss-safeguard-20b",
}


def test_groq_is_the_default_gateway():
    config = GroqConfig.from_env({"GROQ_API_KEY": "g-key", **MODELS})
    assert config.base_url == GROQ_BASE_URL
    assert config.api_key == "g-key"


def test_openrouter_gateway_uses_openrouter_key_and_url():
    env = {"LLM_GATEWAY": "OpenRouter", "OPENROUTER_API_KEY": "or-key", **MODELS}
    config = GroqConfig.from_env(env)
    assert config.base_url == OPENROUTER_BASE_URL
    assert config.api_key == "or-key"
    assert config.chat_model == "openai/gpt-oss-20b"


def test_openrouter_gateway_requires_its_key_and_never_echoes_values():
    env = {"LLM_GATEWAY": "openrouter", "GROQ_API_KEY": "secret-groq", **MODELS}
    with pytest.raises(GroqConfigError) as err:
        GroqConfig.from_env(env)
    assert "OPENROUTER_API_KEY" in str(err.value)
    assert "secret-groq" not in str(err.value)


def test_unknown_gateway_is_refused():
    with pytest.raises(GroqConfigError):
        GroqConfig.from_env({"LLM_GATEWAY": "elsewhere", "GROQ_API_KEY": "k", **MODELS})


def test_payload_mapping_keeps_limits_and_hides_reasoning():
    payload = {
        "model": "m",
        "messages": [],
        "max_completion_tokens": 300,
        "reasoning_effort": "medium",
        "include_reasoning": False,
        "response_format": {"type": "json_object"},
    }
    out = for_openrouter(payload)
    assert out["max_tokens"] == 300
    assert "max_completion_tokens" not in out
    assert "reasoning_effort" not in out and "include_reasoning" not in out
    assert out["reasoning"] == {"exclude": True, "effort": "medium"}
    assert out["response_format"] == {"type": "json_object"}
    assert out["provider"]["data_collection"] == "deny"
    assert out["provider"]["require_parameters"] is True
    assert out["provider"]["order"] == ["Groq", "Cerebras"]
    assert payload["max_completion_tokens"] == 300  # the original is not changed


async def test_client_sends_mapped_payload_only_through_openrouter():
    seen = []

    def handler(request):
        seen.append((str(request.url), json.loads(request.content)))
        body = {"choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}]}
        return httpx.Response(200, json=body)

    payload = {"model": "m", "messages": [], "max_completion_tokens": 50, "reasoning_effort": "low"}
    for base in (GROQ_BASE_URL, OPENROUTER_BASE_URL):
        config = GroqConfig(
            api_key="k", chat_model="c", judge_model="j", moderation_model="g", base_url=base
        )
        http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url=base)
        assert await GroqClient(config, http).complete(dict(payload)) == "hi"

    (groq_url, groq_body), (or_url, or_body) = seen
    assert groq_url.startswith(GROQ_BASE_URL) and groq_body == payload
    assert or_url.startswith(OPENROUTER_BASE_URL)
    assert or_body["max_tokens"] == 50 and "provider" in or_body

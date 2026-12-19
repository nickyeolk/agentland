"""
AnthropicClient: request shape, response parsing and error mapping,
with the SDK call faked (no network, no cost).
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import anthropic
import httpx2 as httpx
import pytest

from src.llm.client import REFUSAL_FALLBACK_BETA, AnthropicClient
from src.utils.errors import LLMError, LLMRateLimitError

pytestmark = pytest.mark.unit


def _response(stop_reason="end_turn", content=None):
    return SimpleNamespace(
        content=content
        if content is not None
        else [
            SimpleNamespace(type="thinking", thinking=""),
            SimpleNamespace(type="text", text="Hello "),
            SimpleNamespace(type="text", text="there"),
        ],
        stop_reason=stop_reason,
        stop_details=SimpleNamespace(category="cyber") if stop_reason == "refusal" else None,
        model="claude-opus-5-5",
        usage=SimpleNamespace(
            input_tokens=100,
            output_tokens=20,
            cache_creation_input_tokens=0,
            cache_read_input_tokens=50,
        ),
    )


def _raw(response, headers=None):
    return SimpleNamespace(headers=headers or {}, parse=AsyncMock(return_value=response))


def _client(refusal_fallback=True, via_gateway=False, headers=None):
    client = AnthropicClient(
        api_key="test-key",
        model="claude-opus-5-5",
        refusal_fallback=refusal_fallback,
        via_gateway=via_gateway,
        base_url="http://localhost:4000" if via_gateway else None,
    )
    create = AsyncMock(return_value=_raw(_response(), headers))
    if client.refusal_fallback:
        client._client.beta.messages.with_raw_response.create = create
    else:
        client._client.messages.with_raw_response.create = create
    return client, create


async def test_sends_effort_and_fallback_and_no_temperature():
    client, create = _client()
    result = await client.generate(system="sys", messages=[{"role": "user", "content": "hi"}])

    kwargs = create.call_args.kwargs
    assert kwargs["model"] == "claude-opus-5-5"
    assert kwargs["output_config"] == {"effort": "medium"}
    assert kwargs["betas"] == [REFUSAL_FALLBACK_BETA]
    assert kwargs["fallbacks"] == "default"
    assert "temperature" not in kwargs

    assert result.content == "Hello there"  # thinking block skipped, text joined
    assert result.prompt_tokens == 150  # uncached + cache reads
    assert result.completion_tokens == 20


async def test_without_fallback_uses_plain_messages_endpoint():
    client, create = _client(refusal_fallback=False)
    await client.generate(system="sys", messages=[{"role": "user", "content": "hi"}])
    assert "betas" not in create.call_args.kwargs


async def test_refusal_raises():
    client, create = _client()
    create.return_value = _raw(_response(stop_reason="refusal", content=[]))
    with pytest.raises(LLMError, match="refused"):
        await client.generate(system="sys", messages=[{"role": "user", "content": "hi"}])


async def test_rate_limit_maps_to_llm_rate_limit_error():
    client, create = _client()
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    create.side_effect = anthropic.RateLimitError(
        "slow down", response=httpx.Response(429, request=request), body=None
    )
    with pytest.raises(LLMRateLimitError):
        await client.generate(system="sys", messages=[{"role": "user", "content": "hi"}])


async def test_gateway_mode_skips_anthropic_fallback_and_reads_cost_header():
    client, create = _client(via_gateway=True, headers={"x-litellm-response-cost": "0.0123"})
    result = await client.generate(
        system="sys", messages=[{"role": "user", "content": "hi"}], model="agent-fast"
    )
    kwargs = create.call_args.kwargs
    assert kwargs["model"] == "agent-fast"
    assert "betas" not in kwargs and "fallbacks" not in kwargs
    assert result.cost == 0.0123


async def test_per_agent_model_override():
    from unittest.mock import patch

    from src.llm.client import LLMClient

    with patch("src.llm.client.settings") as s:
        s.llm_model = "agent-default"
        s.llm_agent_models = {"triage": "agent-fast"}
        s.llm_max_tokens = 100
        s.llm_temperature = 0.0
        s.llm_timeout_seconds = 30
        s.use_mock_llm = True
        s.llm_gateway_url = None
        s.anthropic_api_key = None
        client = LLMClient()

    assert client.model_for("triage") == "agent-fast"
    assert client.model_for("billing") == "agent-default"
    response = await client.generate(system="triage", user_message="refund", agent_name="triage")
    assert response.model == "agent-fast"

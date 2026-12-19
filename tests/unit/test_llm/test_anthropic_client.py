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


def _client(refusal_fallback=True):
    client = AnthropicClient(api_key="test-key", model="claude-opus-5-5", refusal_fallback=refusal_fallback)
    create = AsyncMock(return_value=_response())
    if refusal_fallback:
        client._client.beta.messages.create = create
    else:
        client._client.messages.create = create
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
    create.return_value = _response(stop_reason="refusal", content=[])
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

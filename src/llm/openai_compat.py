"""OpenAI-compatible chat access for the S&OP lab: the self-hosted Qwen model and OpenRouter.

Both endpoints speak the OpenAI Chat Completions API, so one client covers them (ADR-008):
- `local`: self-hosted Qwen 4 MoE behind Cloudflare Access (preferred for the agent; no per-call cost).
- `openrouter`: hosted models, used when the local model is not good enough, and for judges so the
  judge is a different model family from the agent.

Every call is timed and its token use (and cost, where the provider reports it) is passed to an
optional recorder, so the lab registry sees every LLM call.

Secrets come from `.env`. The Cloudflare Access names contain hyphens (`CF-Access-Client-Id`), which
are not valid shell variable names, so both spellings are accepted.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dotenv import dotenv_values
from openai import OpenAI

REPO_ROOT = Path(__file__).resolve().parents[2]

LOCAL_BASE_URL = "https://llm.wildenode.com/v1"
LOCAL_MODEL = "qwen-local"
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
OPENROUTER_DEFAULT_MODEL = "anthropic/claude-sonnet-5.5"


@dataclass
class ProviderConfig:
    name: str
    base_url: str
    model: str
    api_key: str
    headers: dict[str, str] = field(default_factory=dict)
    extra_body: dict[str, Any] = field(default_factory=dict)
    # Stream responses. The local model sits behind Cloudflare, which ends a request with error 524
    # when the origin sends nothing for 100 seconds; streaming keeps bytes flowing (ADR-024).
    stream: bool = False


def _env(env: dict, *names: str) -> str | None:
    for n in names:
        v = os.environ.get(n) or env.get(n)
        if v:
            return v
    return None


def load_providers(env_file: Path | None = None) -> dict[str, ProviderConfig]:
    env = dotenv_values(env_file or REPO_ROOT / ".env")
    providers: dict[str, ProviderConfig] = {}
    cf_id = _env(env, "CF-Access-Client-Id", "CF_ACCESS_CLIENT_ID")
    cf_secret = _env(env, "CF-Access-Client-Secret", "CF_ACCESS_CLIENT_SECRET")
    if cf_id and cf_secret:
        providers["local"] = ProviderConfig(
            name="local",
            base_url=_env(env, "LLM_LOCAL_BASE_URL") or LOCAL_BASE_URL,
            model=_env(env, "LLM_LOCAL_MODEL") or LOCAL_MODEL,
            api_key="not-used",  # access is controlled by the Cloudflare Access headers
            headers={"CF-Access-Client-Id": cf_id, "CF-Access-Client-Secret": cf_secret},
            stream=True,
        )
    or_key = _env(env, "OPENROUTER_KEY", "OPENROUTER_API_KEY")
    if or_key:
        providers["openrouter"] = ProviderConfig(
            name="openrouter",
            base_url=OPENROUTER_BASE_URL,
            model=_env(env, "OPENROUTER_MODEL") or OPENROUTER_DEFAULT_MODEL,
            api_key=or_key,
            # don't let providers train on lab prompts; only route to endpoints that support the params sent
            extra_body={"provider": {"data_collection": "deny", "require_parameters": True}},
        )
    return providers


@dataclass
class ChatResult:
    content: str | None
    tool_calls: list[dict]
    model: str
    latency_s: float
    prompt_tokens: int | None
    completion_tokens: int | None
    reasoning_tokens: int | None
    cost_usd: float | None
    finish_reason: str | None
    reasoning: str | None = None
    raw: Any = None
    # the assistant turn to send back in the next request (content, tool calls, provider reasoning details)
    message: dict = field(default_factory=dict)


class ChatClient:
    def __init__(self, provider: ProviderConfig, recorder: Callable[[dict], None] | None = None,
                 timeout: float = 180.0, max_retries: int = 2):
        self.provider = provider
        self.recorder = recorder
        self._client = OpenAI(base_url=provider.base_url, api_key=provider.api_key,
                              default_headers=provider.headers, timeout=timeout, max_retries=max_retries)

    def chat(self, messages: list[dict], *, purpose: str, model: str | None = None, run_id: str | None = None,
             **kwargs) -> ChatResult:
        model = model or self.provider.model
        extra_body = {**self.provider.extra_body, **kwargs.pop("extra_body", {})}
        t0 = time.perf_counter()
        rec = {"run_id": run_id, "provider": self.provider.name, "model": model, "purpose": purpose,
               "request_preview": str(messages[-1].get("content"))[:300]}
        try:
            if self.provider.stream:
                result = self._stream(model, messages, extra_body, kwargs)
            else:
                result = self._complete(model, messages, extra_body, kwargs)
        except Exception as e:  # recorded, then re-raised for the caller to handle
            rec.update(latency_s=time.perf_counter() - t0, ok=False, error=f"{type(e).__name__}: {str(e)[:300]}")
            self._record(rec)
            raise
        result.latency_s = time.perf_counter() - t0
        if result.cost_usd is None and self.provider.name == "local":
            result.cost_usd = 0.0  # self-hosted: no per-call charge
        rec.update(model=result.model, latency_s=result.latency_s, prompt_tokens=result.prompt_tokens,
                   completion_tokens=result.completion_tokens, reasoning_tokens=result.reasoning_tokens,
                   cost_usd=result.cost_usd, ok=True,
                   response_preview=(result.content or str(result.tool_calls))[:300])
        self._record(rec)
        return result

    def _complete(self, model, messages, extra_body, kwargs) -> ChatResult:
        r = self._client.chat.completions.create(model=model, messages=messages, extra_body=extra_body or None,
                                                 **kwargs)
        choice = r.choices[0]
        msg = choice.message
        u = r.usage
        details = getattr(u, "completion_tokens_details", None) if u else None
        cost = ((u.model_extra or {}) if u else {}).get("cost")
        tool_calls = [tc.model_dump() for tc in (msg.tool_calls or [])]
        dumped = msg.model_dump(exclude_none=True)
        return ChatResult(
            content=msg.content,
            tool_calls=tool_calls,
            model=r.model or model,
            latency_s=0.0,
            prompt_tokens=u.prompt_tokens if u else None,
            completion_tokens=u.completion_tokens if u else None,
            reasoning_tokens=getattr(details, "reasoning_tokens", None) if details else None,
            cost_usd=float(cost) if cost is not None else None,
            finish_reason=choice.finish_reason,
            reasoning=(msg.model_extra or {}).get("reasoning_content"),
            raw=r,
            message=_assistant_turn(msg.content, tool_calls, dumped.get("reasoning_details")),
        )

    def _stream(self, model, messages, extra_body, kwargs) -> ChatResult:
        stream = self._client.chat.completions.create(
            model=model, messages=messages, extra_body=extra_body or None, stream=True,
            stream_options={"include_usage": True}, **kwargs)
        content, reasoning, calls = [], [], {}
        finish, usage, model_out = None, None, model
        for chunk in stream:
            model_out = chunk.model or model_out
            if chunk.usage:
                usage = chunk.usage
            for ch in chunk.choices or []:
                d = ch.delta
                if d.content:
                    content.append(d.content)
                rc = (d.model_extra or {}).get("reasoning_content")
                if rc:
                    reasoning.append(rc)
                for tc in d.tool_calls or []:
                    slot = calls.setdefault(tc.index, {"id": None, "type": "function",
                                                       "function": {"name": "", "arguments": ""}})
                    if tc.id:
                        slot["id"] = tc.id
                    if tc.function and tc.function.name:
                        slot["function"]["name"] += tc.function.name
                    if tc.function and tc.function.arguments:
                        slot["function"]["arguments"] += tc.function.arguments
                if ch.finish_reason:
                    finish = ch.finish_reason
        tool_calls = [calls[i] for i in sorted(calls)]
        for i, tc in enumerate(tool_calls):
            tc["id"] = tc["id"] or f"call_{i}"
        details = getattr(usage, "completion_tokens_details", None) if usage else None
        text = "".join(content) or None
        return ChatResult(
            content=text,
            tool_calls=tool_calls,
            model=model_out,
            latency_s=0.0,
            prompt_tokens=usage.prompt_tokens if usage else None,
            completion_tokens=usage.completion_tokens if usage else None,
            reasoning_tokens=getattr(details, "reasoning_tokens", None) if details else None,
            cost_usd=None,
            finish_reason=finish,
            reasoning="".join(reasoning) or None,
            message=_assistant_turn(text, tool_calls, None),
        )

    def _record(self, rec: dict) -> None:
        if self.recorder:
            try:
                self.recorder(rec)
            except Exception:
                pass  # recording must never break a call


def _assistant_turn(content: str | None, tool_calls: list[dict], reasoning_details: Any) -> dict:
    msg: dict = {"role": "assistant", "content": content or ""}
    if tool_calls:
        msg["tool_calls"] = [{"id": tc["id"], "type": "function",
                              "function": {"name": tc["function"]["name"],
                                           "arguments": tc["function"].get("arguments") or "{}"}}
                             for tc in tool_calls]
    if reasoning_details:
        msg["reasoning_details"] = reasoning_details
    return msg

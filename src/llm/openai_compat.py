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
            r = self._client.chat.completions.create(model=model, messages=messages, extra_body=extra_body or None,
                                                     **kwargs)
        except Exception as e:  # recorded, then re-raised for the caller to handle
            rec.update(latency_s=time.perf_counter() - t0, ok=False, error=f"{type(e).__name__}: {str(e)[:300]}")
            self._record(rec)
            raise
        latency = time.perf_counter() - t0
        choice = r.choices[0]
        msg = choice.message
        u = r.usage
        details = getattr(u, "completion_tokens_details", None) if u else None
        extra = (u.model_extra or {}) if u else {}
        cost = extra.get("cost")
        if cost is None and self.provider.name == "local":
            cost = 0.0  # self-hosted: no per-call charge
        result = ChatResult(
            content=msg.content,
            tool_calls=[tc.model_dump() for tc in (msg.tool_calls or [])],
            model=r.model or model,
            latency_s=latency,
            prompt_tokens=u.prompt_tokens if u else None,
            completion_tokens=u.completion_tokens if u else None,
            reasoning_tokens=getattr(details, "reasoning_tokens", None) if details else None,
            cost_usd=float(cost) if cost is not None else None,
            finish_reason=choice.finish_reason,
            reasoning=(msg.model_extra or {}).get("reasoning_content"),
            raw=r,
        )
        rec.update(model=result.model, latency_s=latency, prompt_tokens=result.prompt_tokens,
                   completion_tokens=result.completion_tokens, reasoning_tokens=result.reasoning_tokens,
                   cost_usd=result.cost_usd, ok=True,
                   response_preview=(result.content or str(result.tool_calls))[:300])
        self._record(rec)
        return result

    def _record(self, rec: dict) -> None:
        if self.recorder:
            try:
                self.recorder(rec)
            except Exception:
                pass  # recording must never break a call

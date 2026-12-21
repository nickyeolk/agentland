"""Shared plumbing for every investigator variant: the result record, LLM calls inside spans, budgets."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field

from src.llm.openai_compat import ChatClient, ChatResult
from src.sop.contract import Diagnosis
from src.sop.tracing import set_attrs, tracer


@dataclass
class Usage:
    llm_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    cost_usd: float = 0.0


@dataclass
class Investigation:
    variant: str
    model: str | None
    diagnosis: Diagnosis | None = None
    queries: list[str] = field(default_factory=list)  # every SQL run on the observed tables
    steps: int = 0  # tool calls (agent) or analyses run (pipelines)
    usage: Usage = field(default_factory=Usage)
    latency_s: float = 0.0
    error: str | None = None
    stop_reason: str | None = None
    trace_id: str | None = None


class BudgetExceeded(Exception):
    pass


@dataclass
class Budget:
    max_steps: int = 25
    max_prompt_tokens: int = 400_000
    max_cost_usd: float = 0.60
    max_seconds: float = 900.0
    started: float = field(default_factory=time.perf_counter)

    def check(self, inv: Investigation) -> str | None:
        if inv.steps >= self.max_steps:
            return "max_steps"
        if inv.usage.prompt_tokens >= self.max_prompt_tokens:
            return "max_prompt_tokens"
        if inv.usage.cost_usd >= self.max_cost_usd:
            return "max_cost"
        if time.perf_counter() - self.started >= self.max_seconds:
            return "max_seconds"
        return None


def llm(client: ChatClient, inv: Investigation, messages: list[dict], *, purpose: str, run_id: str | None,
        **kwargs) -> ChatResult:
    """One LLM call as a child span, with usage added to the investigation."""
    with tracer().start_as_current_span(f"llm.{purpose}") as span:
        set_attrs(span, **{"gen_ai.system": client.provider.name, "gen_ai.request.model": client.provider.model,
                           "llm.messages": len(messages)})
        r = client.chat(messages, purpose=purpose, run_id=run_id, **kwargs)
        u = inv.usage
        u.llm_calls += 1
        u.prompt_tokens += r.prompt_tokens or 0
        u.completion_tokens += r.completion_tokens or 0
        u.reasoning_tokens += r.reasoning_tokens or 0
        u.cost_usd += r.cost_usd or 0.0
        set_attrs(span, **{
            "gen_ai.response.model": r.model, "gen_ai.usage.input_tokens": r.prompt_tokens,
            "gen_ai.usage.output_tokens": r.completion_tokens, "llm.reasoning_tokens": r.reasoning_tokens,
            "llm.cost_usd": r.cost_usd, "llm.latency_s": round(r.latency_s, 2), "llm.finish_reason": r.finish_reason,
            "llm.output": (r.content or "")[:2000],
            "llm.tool_calls": json.dumps([tc["function"] for tc in r.tool_calls])[:3000] if r.tool_calls else None,
        })
        return r


def parse_json(text: str | None) -> dict | None:
    if not text:
        return None
    t = text.strip()
    if t.startswith("```"):
        t = t.strip("`")
        t = t[t.find("{"):]
    start, end = t.find("{"), t.rfind("}")
    if start < 0 or end < 0:
        return None
    try:
        return json.loads(t[start:end + 1])
    except json.JSONDecodeError:
        return None

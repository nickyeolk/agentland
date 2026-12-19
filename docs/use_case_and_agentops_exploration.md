# AgentLand v2: use case + Agent Ops exploration

Goal: replace (or sit alongside) the customer-support triage demo with a use case rich enough to
exercise **RAG, tool use, web search and code execution**, and use it as a test bed for the
**Agent Ops** lifecycle: tracing, evaluation, monitoring, improvement, benchmarking, load testing,
deployment, governance. Everything here is open source / free to self-host.

Reference: *The Big Book of AgentOps* (Databricks, Jul 2026). Chapter refs below are to that book.
The book is Databricks-centric; this doc maps each practice to an OSS equivalent.
It also builds on an earlier conversation ("Agentland vs Databricks agent ops", 2026-12-18) that
compared this repo against the book and mapped the Databricks stack to open source.

---

## 0. Where the current repo stands (gap analysis)

From the earlier comparison, re-checked against the code on 2026-12-19:

**Already aligned with the book:** the supervisor → specialist design mirrors the book's telco
worked example; each agent has a fixed tool list rather than an open ReAct loop; every run emits
traces, correlation IDs and per-agent token/cost counts; tests are split into unit / integration / eval.

**Fix first — these block any meaningful Agent Ops work:**
1. **The model is always the mock.** `LLMClient` in `src/llm/client.py` builds `MockAnthropicClient`
   even when `use_mock_llm=False`. Routing "accuracy" is keyword matching, latencies are `sleep(0.1)`.
2. **DeepEval is configured but never runs.** `deepeval.json` defines answer relevancy and
   faithfulness, but no Python file imports `deepeval`.
3. **Refunds go out without approval.** `src/agents/billing_agent.py` refunds the latest payment
   whenever the model output contains `ACTION: PROCESS_REFUND` — the book's "no human in the loop"
   anti-pattern.

**Then:** rate-limit settings in `config/settings.py` are never read; no `/feedback` endpoint; prompts
have no version IDs; no CI, Dockerfile or environments; only ops/cost metrics, no quality metrics;
no input/output guardrails or PII handling; no audit table.

| Book area | Expects | agentland today |
|---|---|---|
| Evaluation data | ~100 traces, repeated runs, failure taxonomy, calibrated judges | 40 hand-written cases, run once, scored against a mock |
| Testing pyramid | SME review → LLM judges → programmatic checks | Programmatic checks only (routing, tool choice) |
| Human approval | Required for high-stakes actions | Automatic refunds |
| Access control | Least privilege, identity passthrough, audit | Fixed tool lists; no auth, no audit table |
| Cost control | ALERT / REJECT budgets | Measured, never limited |
| Feedback | Boolean feedback tied to traces | None |
| Versioning | Every component versioned, rollback | Prompts are plain strings; no CI/envs |
| Quality metrics | Task success, SME agreement, hallucination rate… | Ops and cost only |

These fixes are worth doing on the existing support domain first — they are domain-independent
and the new use case below inherits them.

---

## 1. What makes a use case good for an Agent Ops lab

A use case is "interesting" for Agent Ops when it produces interesting *failures*. Criteria:

| Criterion | Why it matters for Agent Ops |
|---|---|
| Needs a knowledge base | Lets you measure retrieval (context precision/recall, faithfulness) separately from reasoning |
| Needs structured tools (APIs, SQL) | Tool-selection and argument-correctness evals; least-privilege story |
| Needs web search | Freshness, non-determinism, and **prompt injection from untrusted pages** |
| Needs code execution (bash/Python) | Sandboxing, runaway loops, cost/latency spikes, verifiable numeric outputs |
| Has **verifiable ground truth** | A golden set you can score without arguing about it. The most important criterion |
| Has a high-stakes action | Human-in-the-loop, approvals recorded in traces, audit trail |
| Multi-step, variable-length trajectories | Makes trace exploration, cost attribution and architecture comparisons meaningful |
| Free data | Must run on a laptop without paid feeds |
| Boardroom appeal | You want people to watch the demo |

---

## 2. Candidate use cases

### A. Scenario & Opportunity Analyst (markets) — **recommended**

> "If oil goes to $110 and the Fed cuts 50bp, which names on our watchlist are most exposed, which
> benefit, and why?" → a cited memo with a scenario table, computed sensitivities and a confidence rating.

| Capability | Concretely |
|---|---|
| RAG knowledge base | 10-K/10-Q filings + earnings-call transcripts for a 20–30 company watchlist (SEC EDGAR, free); a synthetic "house view" / research-notes corpus; historical scenario playbooks (2008, 2020, 2022 rate shock) |
| Tools | SEC EDGAR XBRL *company facts* API (structured financials), FRED (macro series), price history (Stooq / yfinance), a SQLite watchlist/portfolio DB |
| Web search | Recent news and events (self-hosted SearXNG) |
| Code exec | Python sandbox: ratio calc, regress returns on oil/rates factors, Monte Carlo scenario P&L, charts |
| High-stakes action | "Publish memo" / "add to watchlist" requires human approval |
| Golden set | Numeric questions answerable from filings — use the open **FinanceBench** sample (Patronus AI, on Hugging Face) as a starting golden set, plus your own scenario questions with SME-written rubrics |

Why it's good for Agent Ops: numeric answers are checkable; citations make RAG faithfulness visible;
long filings make cost blow-ups real; news pages are a realistic prompt-injection vector; different
models genuinely differ on financial reasoning, so model benchmarking is meaningful.

Caveat: position it as a *research assistant*, not advice. Outputs should say so.

### B. Supply Chain Disruption War Room (operations planning) — strong alternative

> "A typhoon is closing Kaohsiung port for 5 days. What's our stockout risk by SKU, and what are the mitigation options?"

- KB: supplier contracts (force-majeure clauses, alt-supplier terms), BCP playbooks, past incident post-mortems
- Tools: synthetic ERP in SQLite/Postgres (BOM, inventory, open POs, lead times), shipping-lane lookup
- Web: weather / port / strike / sanctions news
- Code: Monte Carlo inventory simulation, cost-of-mitigation optimisation (PuLP / OR-Tools)
- High-stakes action: "expedite PO" / "switch supplier" with approval
- Golden set: **you generate the world**, so you can plant ground truth (e.g., SKU X *will* stock out on day 3). Excellent eval control, at the cost of building a data generator.

### C. Regulatory Change Impact Analyst (risk & compliance)

New regulation (e.g., EU AI Act guidance, MAS/SEC notices) → gap analysis against an internal
policy & controls library → remediation tasks. The book's own Example 2 (§4.3.4). Very corporate,
strong governance story, weaker on code execution and numeric ground truth.

### D. Incident Commander / SRE copilot (dogfooding)

The agent investigates *AgentLand's own* Prometheus metrics, logs and traces using runbooks and
post-mortems as its KB, and runs `kubectl`/shell diagnostics. Great bash/tool story and very meta,
but less attention-grabbing for business audiences.

### E. Vendor / M&A Due Diligence

Data room docs (RAG) + web (litigation, news, sanctions lists) + financial ratio calc → red-flag
report. Good, but overlaps with A and lacks easy ground truth.

### Scoring

| | RAG | Tools | Web | Code | Ground truth | HITL | Free data | Wow |
|---|---|---|---|---|---|---|---|---|
| **A. Scenario & Opportunity** | ●●● | ●●● | ●●● | ●●● | ●●○ | ●●○ | ●●● | ●●● |
| **B. Supply Chain War Room** | ●●○ | ●●● | ●●○ | ●●● | ●●● | ●●● | ●●○ (synthetic) | ●●● |
| C. Regulatory Impact | ●●● | ●○○ | ●●● | ●○○ | ●○○ | ●●○ | ●●● | ●●○ |
| D. SRE copilot | ●●○ | ●●● | ●○○ | ●●● | ●●○ | ●●○ | ●●● | ●●○ |
| E. Due diligence | ●●● | ●●○ | ●●● | ●○○ | ●○○ | ●●○ | ●●○ | ●●○ |

**Pick A** for appeal and free real data. Pick **B** if you value total control of ground truth
over real-world data. Keep the existing support triage as a smoke test / "hello world" domain.

---

## 2b. Genuinely agentic use cases (added 2026-12-19)

The use cases above all need RAG, tools, web search and code, but most of them can be written as
a fixed pipeline (retrieve → fetch data → compute → write). A use case is genuinely agentic only
when the pipeline can't be written in advance.

**The test:** could you list the tool calls before seeing any data? If yes, it's a pipeline. It's
agentic when:
1. the next step depends on what the last step found, and the number of steps varies by case;
2. the search space is too large to query exhaustively (a transaction graph, a log store), so the
   agent must choose where to look;
3. it forms hypotheses, tests them and drops the wrong ones;
4. it must judge when it has enough evidence to stop.

**Re-checking the earlier picks:**
- *Scenario & Opportunity Analyst* as specified is mostly a pipeline in disguise: the steps for
  "impact of oil at $110" are knowable up front. It only becomes agentic as an open-ended hunt
  ("find what's mispriced and why"), which is hard to grade.
- *Supply Chain War Room*: the stockout simulation is a pipeline. The agentic part is discovering
  hidden multi-tier exposure (news reveals a sub-supplier you didn't know you depended on).

### Candidates that pass the test

**A. Financial-crime investigator (recommended).** Starts from a transaction-monitoring alert.
The agent follows the money hop by hop, choosing which counterparties to expand based on what it
finds; reads the customer's KYC file and the bank's AML policy and typology guides (RAG); checks
adverse media and sanctions (web search); runs Python to test for patterns (cycles, fan-in,
structuring); decides which typology fits and drafts a suspicious-activity narrative. A human
decides whether to file.
- *Ground truth:* IBM's AMLworld synthetic transactions ([IBM/AML-Data](https://github.com/IBM/AML-Data),
  [paper](https://arxiv.org/abs/2306.16424)) label laundering transactions and model eight
  typologies (fan-out, fan-in, gather-scatter, scatter-gather, cycles, random, bipartite, stack).
  Scored on: did it find the laundering accounts, name the right typology, and not accuse
  innocent ones. Data licence: CDLA-Sharing-1.0.
- *Corporate appeal:* McKinsey estimates banks put 10–15% of staff on KYC/AML
  ([McKinsey](https://www.mckinsey.com/capabilities/risk-and-resilience/our-insights/is-agentic-ai-a-financial-crime-game-changer));
  surveys report many firms piloting agents for screening but few in production
  ([SecureWorld summary](https://www.secureworld.io/industry-news/agentic-ai-financial-crime-reality-check)).
- *Agent Ops richness:* highly variable trajectories, cost blow-ups on large histories, mandatory
  human sign-off, audit trail and explainability for regulators.
- *Gap:* synthetic accounts have no real news. Serve adverse media from a local corpus of planted
  articles behind the search tool; this also gives a natural prompt-injection test (plant a
  malicious article).

**B. Incident root-cause investigator (strong runner-up).** A demo microservice app with injected
faults; the agent queries metrics, logs and traces, runs `kubectl`/shell diagnostics, reads
runbooks and post-mortems (RAG), searches vendor docs and known issues, then names the root cause
and proposes a fix for a human to apply.
- *Ground truth:* the injected fault. Benchmarks exist: Microsoft's
  [AIOpsLab](https://www.microsoft.com/en-us/research/publication/aiopslab-a-holistic-framework-for-evaluating-ai-agents-for-enabling-autonomous-cloud)
  (fault injection, detection to mitigation tasks) and IBM's ITBench (SRE, compliance and FinOps
  scenarios) ([comparison](https://arxiv.org/html/2603.00468)).
- Best fit for bash; dogfoods the same observability stack. Appeals to IT/ops more than business.

**C. Business data investigator.** "Why did fees for merchant X jump?" over payments data plus a
written manual: read the docs, explore, compute, verify. Ready-made benchmark:
[DABstep](https://huggingface.co/blog/dabstep) from Adyen and Hugging Face, 450+ tasks from real
operational workloads, CC BY 4.0, with hard tasks that top agents mostly failed at launch. Weak on
web search; best used as an eval for a data-analysis sub-agent.

**D. Cyber threat investigator.** Investigate an alert across security logs, pivoting on
indicators. Benchmark: Microsoft's
[ExCyTIn-Bench](https://arxiv.org/abs/2507.14201) (57 Sentinel log tables, questions generated from
incident graphs, partial credit per investigative step). Strong CISO appeal; least connected to the
finance theme.

**E. Counterparty due diligence.** Resolve an entity, walk its ownership chain, screen sanctions
and adverse media. Agentic, but free registry data is thin and ground truth is weak.

| | Agentic depth | RAG | Tools | Web | Code/bash | Ground truth | Corporate appeal | Data effort |
|---|---|---|---|---|---|---|---|---|
| **A. Financial crime** | ●●● | ●●● | ●●● | ●●○ (simulated) | ●●● | ●●● | ●●● | ●●○ |
| **B. Incident RCA** | ●●● | ●●○ | ●●● | ●●○ | ●●● | ●●● | ●●○ | ●○○ (heavy setup) |
| C. Data investigator | ●●○ | ●●○ | ●●○ | ●○○ | ●●● | ●●● | ●●○ | ●●● (ready-made) |
| D. Threat investigator | ●●● | ●●○ | ●●● | ●●○ | ●●○ | ●●● | ●●● | ●●○ |
| E. Due diligence | ●●● | ●●○ | ●●○ | ●●● | ●○○ | ●○○ | ●●○ | ●○○ |

**Recommendation:** A. It keeps the finance and risk framing, has labelled ground truth, and needs
human sign-off by nature. It also makes the book's key architecture question testable: build a
fixed pipeline version and an agent version, run both on the same labelled alerts, and see whether
the autonomy pays for its cost.

---

## 3. Architectures to compare on the same golden set

Running several architectures against the same eval set is the most valuable experiment the lab
can run — the book's anti-pattern list (§1.4) warns against *overcomplex architecture* and *ReAct
loops for single-tool tasks*, and this is how you prove or disprove that for your use case.

1. **Deterministic workflow** — fixed pipeline: retrieve → fetch data → compute → write. LLM only at the nodes.
2. **Single ReAct agent** — one model with all tools.
3. **Plan-and-execute** — planner writes a plan, executor runs steps, replans on failure.
4. **Supervisor multi-agent** — supervisor routes to Research (RAG), Market-data (tools), Quant (code), News (web) and Writer sub-agents.
5. **Reflection / critic** — any of the above + a verifier that checks citations and numbers before answering.

Each is an "agent version" with the same tool registry, scored on quality, cost, latency and step count.

---

## 4. Agent Ops user stories

Personas (from the book's stakeholder map, §6.1): **AI engineer**, **SME/analyst**, **platform/SRE**,
**product owner**, **risk & compliance**, **FinOps**, **executive sponsor**.

### 4.1 Observability & tracing
| ID | As a… | I want to… | Done when |
|---|---|---|---|
| O1 | AI engineer | follow the whole trace from trigger to output | One span tree shows every LLM call (prompt, params, tokens), tool call (args, result), retrieval (query, chunks, scores), code run (stdout, exit code) and the final answer |
| O2 | AI engineer | jump from a trace to its logs and metrics | Correlation ID / trace ID is on every log line and exemplar |
| O3 | AI engineer | search traces by failure, cost, latency, tool, model, user | Filterable trace UI and query API |
| O4 | AI engineer | replay a production trace locally | Trace stores the agent-version manifest and recorded web/tool responses, so it can be re-run deterministically |
| O5 | FinOps | see cost attributed per span, sub-agent and tool | Cost rolled up through the span hierarchy (§3.5.2) |
| O6 | Compliance | audit every tool call and data access | Immutable audit log, separate from debug traces |

### 4.2 Evaluation (offline)
| ID | As a… | I want to… | Done when |
|---|---|---|---|
| E1 | AI engineer | maintain a versioned golden eval set | Dataset with inputs, expected outputs/facts, rubric, tags (category, difficulty), versioned in git |
| E2 | AI engineer | run the golden set on every PR and block regressions | CI job posts a score diff; gate on thresholds |
| E3 | AI engineer | measure RAG quality with LLM-as-judge | Context precision/recall, faithfulness, answer relevance per case |
| E4 | AI engineer | evaluate trajectories, not just answers | Tool-selection accuracy, argument correctness, redundant steps, loop detection |
| E5 | AI engineer | quantify non-determinism | Each case run k times; report pass@k and pass^k (consistency) (§4.1.1) |
| E6 | SME | label traces and correct judge verdicts | Annotation queue; labels stored against traces |
| E7 | AI engineer | calibrate judges against SME labels | Judge–SME agreement (e.g., Cohen's κ) tracked; judges re-tuned when it drops (§4.2) |
| E8 | AI engineer | build a failure taxonomy from ~100 traces | Categorised failure report; each category gets an automated check (§4.1.1) |
| E9 | AI engineer | generate synthetic test cases | Persona × scenario generator (book's top-down approach, §5.3.4) |
| E10 | Risk | red-team the agent | Prompt injection via web pages and documents, data exfiltration via the code sandbox, jailbreaks; tracked attack success rate |

### 4.3 Monitoring (online)
| ID | As a… | I want to… | Done when |
|---|---|---|---|
| M1 | SRE | dashboards for p50/p95 latency, error rate, tokens, cost, tool error rate | Grafana dashboards with SLOs |
| M2 | AI engineer | run the same judges on sampled production traces | Online eval job writes scores back to traces; trend chart |
| M3 | Product owner | collect thumbs up/down tied to the trace | Feedback API linked to trace ID (§4.2.3) |
| M4 | FinOps | budget alerts and hard caps | Alert at threshold, reject over cap, per user/agent/day (§3.5.2) |
| M5 | AI engineer | detect drift | Query-topic drift, retrieval-score drift, KB staleness, judge-score drift |
| M6 | Risk | monitor guardrail trips and HITL approvals | Counts and samples of blocked inputs/outputs and approval decisions |

### 4.4 Improvement & experimentation
| ID | As a… | I want to… | Done when |
|---|---|---|---|
| I1 | AI engineer | version and compare prompts | Prompt registry; every trace tagged with prompt version |
| I2 | AI engineer | tune retrieval | Experiments over chunking, hybrid search, reranker, top-k, scored by RAG metrics |
| I3 | AI engineer | optimise prompts automatically | Aligned judges used as the objective for prompt optimisation (§4.2.2) |
| I4 | AI engineer | turn production failures into regression tests | One click/command from a failed trace to a golden-set case |
| I5 | FinOps | cut cost without losing quality | Model cascades/routing, prompt caching, semantic cache — each measured on the golden set |
| I6 | AI engineer | compare architectures | Section 3 variants on one leaderboard |

### 4.5 Model benchmarking
| ID | As a… | I want to… | Done when |
|---|---|---|---|
| B1 | AI engineer | benchmark a new model for the agent | Swap via gateway config; full golden-set run; quality/cost/latency Pareto chart |
| B2 | AI engineer | know if a difference is real | Paired comparison with bootstrap confidence intervals |
| B3 | AI engineer | avoid self-preference bias | Judge model differs from the agent model; judge itself benchmarked against SME labels |
| B4 | Platform | test open-weights models locally | Same harness runs against Ollama / vLLM |

### 4.6 Performance, load & resilience
| ID | As a… | I want to… | Done when |
|---|---|---|---|
| L1 | SRE | load test the agent API | Throughput, latency under concurrency, queueing, 429 handling. Two modes: **mock LLM** (tests your system) and **real LLM** (tests provider limits and cost) |
| L2 | SRE | inject faults | Slow/failed web search, tool 500s, LLM timeouts, sandbox OOM; agent degrades gracefully |
| L3 | SRE | bound runaway agents | Max steps, max tokens, wall-clock timeout per request; violations visible in traces |

### 4.7 Deployment & release
| ID | As a… | I want to… | Done when |
|---|---|---|---|
| D1 | AI engineer | version every component as one "agent version" | Manifest of code commit, prompts, model IDs, tool versions, KB index snapshot; stamped on every trace (§1.4 "no rollback or versioning") |
| D2 | Platform | dev / staging / prod environments | Docker Compose profiles or k8s namespaces (book Pattern 1) |
| D3 | AI engineer | shadow / canary a new version | Mirror traffic to candidate; compare online eval scores before promoting |
| D4 | SRE | roll back in one step | Previous agent version redeployed from its manifest |

### 4.8 Governance & safety
| ID | As a… | I want to… | Done when |
|---|---|---|---|
| G1 | Risk | a governed tool registry with least privilege | Each sub-agent's tools are scoped; the code sandbox has no network except an allowlist (§5.3.5) |
| G2 | Risk | HITL for high-stakes actions | Approval step; approver and decision recorded in the trace |
| G3 | Compliance | PII redaction | Inputs/outputs/traces scrubbed |
| G4 | Risk | injected-content defence | Web/doc content treated as data; injection detector; red-team suite (E10) passes |

### 4.9 Stakeholder views (§6.4)
- **Exec**: ROI narrative, risk trend, budget vs actual.
- **Product/eng**: experiment throughput, regression alerts, guardrail trips.
- **Ops**: SLO compliance, incident heatmap, provider health.
- **SME**: review app for labelling and reading cited memos.

---

## 5. Open-source stack

Databricks component → OSS equivalent, following the mapping from the earlier conversation,
extended with what the new use case needs (web search, code sandbox, load testing, red-teaming).

| Concern (Databricks component) | Recommended | Alternatives |
|---|---|---|
| Agent runtime + pause/resume (Agent Framework) | **LangGraph + Postgres checkpointer** — pauses before high-stakes actions until approved | Keep the custom state machine; Pydantic AI |
| LLM gateway: model swap, ALERT/REJECT budgets, rate limits, cost per call (Unity AI Gateway) | **LiteLLM proxy** — replaces the unused `rate_limit_*` settings | Envoy AI Gateway, Bifrost, Portkey gateway |
| Tracing, eval runs, judges, prompt registry, feedback (MLflow) | **MLflow 3 OSS** (Apache-2.0, Linux Foundation), backed by Postgres; existing OTel spans can go straight in | **Langfuse** (MIT outside its `/ee` folders; judges + annotation queues). Arize Phoenix is Elastic License 2.0 — free to self-host but not OSI open source |
| Instrumentation | OpenTelemetry + OpenInference / OpenLLMetry semantic conventions | — |
| Grants, audit, tool/model registry (Unity Catalog) | Postgres with an audit table and row-level security | Unity Catalog OSS (overkill for one service); OPA or Cedar for policies |
| Trace / feedback / eval storage (Lakehouse, Delta) | Postgres for now | DuckDB + Delta/Iceberg; ClickHouse at high trace volume |
| Dashboards (Lakehouse Monitoring) | Prometheus + Grafana (already in repo) + MLflow GenAI views | — |
| Vector search | **pgvector** (same Postgres); local `bge`/`e5` embeddings | Qdrant |
| Serving | Existing FastAPI app | vLLM for self-hosted models |
| SME labelling (Review App) | MLflow review UI, or Langfuse queues if Langfuse is the trace store | Label Studio, Argilla |
| Evals | DeepEval (needs wiring up), **Ragas** for RAG metrics | promptfoo (CI + red-team), Inspect AI |
| Prompt optimisation | DSPy | MLflow `optimize_prompts` |
| Guardrails | **Presidio** (PII, as a library in-app) + simple output checks | NeMo Guardrails. Don't start on LLM Guard: Protect AI archived it in July 2026 |
| Web search | **SearXNG** (self-hosted) + a record/replay cache | Tavily / Brave free tiers |
| Code sandbox | Docker container, no network, CPU/mem/time limits | Jupyter kernel gateway |
| Red teaming | promptfoo red-team, garak | PyRIT |
| Load testing | **Locust** (Python) | k6 |
| Local models | Ollama, vLLM | — |
| IaC / envs / rollback (Automation Bundles) | GitHub Actions with an eval gate + docker-compose | OpenTofu, Helm, Argo Rollouts |

**Minimal stack:** one docker-compose file with the FastAPI app (LangGraph + Postgres checkpointer),
a LiteLLM proxy, MLflow OSS, Postgres + pgvector, Prometheus + Grafana, and Presidio in-app — plus
SearXNG and the code-sandbox container for the new use case. CI runs unit and integration tests,
then MLflow judges on the golden set, and fails on regression.

MLflow 3's new GenAI evaluation features launched managed-only, with OSS support following.
Check which of judge alignment, `make_judge`, `optimize_prompts` and the review app are in the
OSS release you install before depending on them.

**Key design choice: record/replay for web search and market data.** Freeze external responses
per golden-set run so evals are reproducible and model comparisons are fair; run a separate
"live" eval occasionally to catch freshness issues.

---

## 6. Suggested roadmap

| Phase | Deliverable | Stories |
|---|---|---|
| −1 | Fix the section 0 blockers on the support domain: real LLM via LiteLLM, DeepEval actually running, refund approval via LangGraph interrupt, `/feedback` endpoint, prompt version IDs, CI | D1, D2, E2, G2, M3, M4 |
| 0 | Pick use case; write 30 golden questions with SME-style rubrics; ingest KB | E1 |
| 1 | Baseline single ReAct agent behind LiteLLM; full tracing | O1–O3, O5, D1 |
| 2 | Golden-set runner, RAG + trajectory judges, CI gate | E2–E5 |
| 3 | Architecture variants + leaderboard; model benchmark | I6, B1–B4 |
| 4 | Online eval, feedback, budgets, drift dashboards | M1–M6, O6 |
| 5 | SME labelling → judge calibration → prompt optimisation loop | E6–E8, I1–I4 |
| 6 | Load, chaos, canary, rollback | L1–L3, D2–D4 |
| 7 | Red-team, PII, HITL, tool registry | E10, G1–G4 |

Reuse from today's repo: `src/observability/*`, `src/llm/*`, `src/api/*`, the Prometheus metrics,
and the DeepEval harness. The new domain goes in as a second set of agents/tools so the support
triage keeps working as a smoke test.

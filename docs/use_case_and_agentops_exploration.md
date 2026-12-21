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

## 2. Use cases

### 2.1 Pipeline or agent: the test

Every candidate below needs RAG, tools, web search and code, but most can still be written as a
fixed pipeline (retrieve → fetch data → compute → write). A use case is genuinely agentic only when
the pipeline can't be written in advance.

**The test:** could you list the tool calls before seeing any data? If yes, it's a pipeline. It's
agentic when:
1. the next step depends on what the last step found, and the number of steps varies by case;
2. the search space is too large to query exhaustively (a transaction graph, a log store), so the
   agent must choose where to look;
3. it forms hypotheses, tests them and drops the wrong ones;
4. it must judge when it has enough evidence to stop.

Corporate processes such as procure-to-pay are mostly pipelines by design: they are built to be
repeatable and auditable, and rules or RPA already run the happy path. Their agentic part is almost
always the same shape: **investigating an exception or a variance**, where the next query depends
on what the last one found. Section 3.1 describes the levels between a fixed pipeline and a full
agent, and the Agent Ops practices each level adds.

### 2.2 Candidates that pass the test

**A. Financial-crime investigator.** Starts from a transaction-monitoring alert. The agent follows
the money hop by hop, choosing which counterparties to expand based on what it finds; reads the
customer's KYC file and the bank's AML policy and typology guides (RAG); checks adverse media and
sanctions (web search); runs Python to test for patterns (cycles, fan-in, structuring); decides
which typology fits and drafts a suspicious-activity narrative. A human decides whether to file.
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

**B. S&OP variance and gap investigator.** Sales and Operations Planning runs monthly: demand
review, supply review, reconciliation, executive meeting. Forecasting and supply optimisation are
solvers. The agentic parts:
- *Variance investigation*: "why did we miss plan in the Southeast by 12%?" The cause could be
  forecast bias, a promotion that pulled demand forward, a supplier delay, a capacity outage or a
  data error. Each finding redirects the next query.
- *Gap reconciliation*: when demand exceeds supply, generate options (overtime, alternate supplier,
  reallocating stock between regions, delaying a launch), run each through the solver in Python,
  and check them against policy (RAG over contracts and service levels) and outside signals (web
  search for port disruptions and commodity prices).
- *Executive pack*: a recommendation with trade-offs; a human decides.

It has the highest executive appeal (COO, CFO) and the most natural use of web search and Python.
It also absorbs the agentic part of a supply-chain disruption war room: discovering hidden
multi-tier exposure, such as news revealing a sub-supplier you didn't know you depended on.
**Weakness:** no public labelled data, so it needs a simulated company with injected causes. The
design is in [sop_investigator_plan.md](sop_investigator_plan.md).

**C. Incident root-cause investigator.** A demo microservice app with injected faults; the agent
queries metrics, logs and traces, runs `kubectl`/shell diagnostics, reads runbooks and post-mortems
(RAG), searches vendor docs and known issues, then names the root cause and proposes a fix for a
human to apply. A dogfooding variant investigates agentland's own Prometheus metrics, logs and
traces.
- *Ground truth:* the injected fault. Benchmarks exist: Microsoft's
  [AIOpsLab](https://www.microsoft.com/en-us/research/publication/aiopslab-a-holistic-framework-for-evaluating-ai-agents-for-enabling-autonomous-cloud)
  (fault injection, detection to mitigation tasks) and IBM's ITBench (SRE, compliance and FinOps
  scenarios) ([comparison](https://arxiv.org/html/2603.00468)).
- Best fit for bash; dogfoods the same observability stack. Appeals to IT/ops more than business.

**D. Business data investigator.** "Why did fees for merchant X jump?" over payments data plus a
written manual: read the docs, explore, compute, verify. Ready-made benchmark:
[DABstep](https://huggingface.co/blog/dabstep) from Adyen and Hugging Face, 450+ tasks from real
operational workloads, CC BY 4.0, with hard tasks that top agents mostly failed at launch. Weak on
web search; best used as an eval for a data-analysis sub-agent.

**E. Cyber threat investigator.** Investigate an alert across security logs, pivoting on
indicators. Benchmark: Microsoft's [ExCyTIn-Bench](https://arxiv.org/abs/2507.14201) (57 Sentinel
log tables, questions generated from incident graphs, partial credit per investigative step).
Strong CISO appeal; least connected to the finance theme.

**F. Counterparty and vendor due diligence.** Resolve an entity, walk its ownership chain, read the
data room (RAG), screen sanctions, litigation and adverse media, compute financial ratios, and
write a red-flag report. Agentic, but free registry data is thin and ground truth is weak.

**G. Procure-to-pay exception resolver.** The agentic slices are invoice exception resolution (a
three-way match fails: contract price change, partial delivery, missing goods receipt, unit
mix-up or duplicate, each needing a different line of inquiry), duplicate and fraudulent payment
recovery (the financial-crime pattern inside the company), and vendor onboarding due diligence
(F). Data: the BPI Challenge 2019 event log is a real purchasing log with match categories, but it
does not record why exceptions happened, so causes must still be planted. Licence not yet checked.
Credible but narrow; its best part overlaps with A.

**Other corporate processes, rated against the same test:**

| Process | Agentic slice | Rating |
|---|---|---|
| Record-to-report / financial close | Account reconciliation breaks; flux (variance) explanations for the close pack | Strong |
| FP&A budgeting and forecasting | Budget-versus-actual variance explanation; driver analysis | Strong |
| Integrated business planning (IBP) | As S&OP, plus the financial reconciliation of the plan | Strong (superset of B) |
| Order-to-cash | Credit holds, deduction and dispute resolution, collections prioritisation | Medium |
| Plan-to-produce | Rescheduling after a machine or material disruption (mostly a solver) | Medium |
| Quote-to-contract | Non-standard clause review against the playbook (mostly retrieval) | Medium–low |
| Hire-to-retire | Few; mostly workflow and policy Q&A | Low |

### 2.3 Candidates that are mostly pipelines

These were the first candidates considered. They still exercise RAG, tools, web search and code,
and they make good pipeline baselines, but the steps are knowable up front.

**Scenario & Opportunity Analyst (markets).** "If oil goes to $110 and the Fed cuts 50bp, which
names on our watchlist are most exposed, which benefit, and why?" → a cited memo with a scenario
table and computed sensitivities. KB: 10-K/10-Q filings and earnings-call transcripts (SEC EDGAR,
free), a research-notes corpus, historical scenario playbooks. Tools: SEC EDGAR XBRL company facts,
FRED, price history (Stooq / yfinance), a watchlist DB. Code: factor regressions, Monte Carlo
scenario P&L. Golden set: the open **FinanceBench** sample (Patronus AI, on Hugging Face) plus
scenario questions with SME rubrics. It becomes agentic only as an open-ended hunt ("find what's
mispriced and why"), which is hard to grade. Position it as a research assistant, not advice.

**Supply Chain Disruption War Room.** "A typhoon is closing Kaohsiung port for 5 days. What's our
stockout risk by SKU, and what are the mitigation options?" The stockout simulation is a pipeline;
the agentic part (hidden multi-tier exposure) is folded into B, which uses the same simulated
company.

**Regulatory Change Impact Analyst.** New regulation → gap analysis against an internal policy and
controls library → remediation tasks. The book's own Example 2 (§4.3.4). Very corporate with a
strong governance story, but mostly retrieval, with little code and weak numeric ground truth.

### 2.4 Scoring and recommendation

More dots is better. For data effort, more dots means less work.

| | Agentic depth | RAG | Tools | Web | Code/bash | Ground truth | Corporate appeal | Data effort |
|---|---|---|---|---|---|---|---|---|
| **A. Financial crime** | ●●● | ●●● | ●●● | ●●○ (simulated) | ●●● | ●●● | ●●● | ●●○ |
| **B. S&OP investigator** | ●●● | ●●○ | ●●● | ●●● | ●●● | ●●● (planted) | ●●● | ●○○ (simulator) |
| C. Incident RCA | ●●● | ●●○ | ●●● | ●●○ | ●●● | ●●● | ●●○ | ●○○ (heavy setup) |
| D. Data investigator | ●●○ | ●●○ | ●●○ | ●○○ | ●●● | ●●● | ●●○ | ●●● (ready-made) |
| E. Threat investigator | ●●● | ●●○ | ●●● | ●●○ | ●●○ | ●●● | ●●● | ●●○ |
| F. Due diligence | ●●● | ●●● | ●●○ | ●●● | ●○○ | ●○○ | ●●○ | ●○○ |
| G. P2P exceptions | ●●○ | ●●○ | ●●○ | ●○○ | ●●○ | ●○○ | ●●○ | ●●○ |
| Scenario Analyst | ●○○ | ●●● | ●●● | ●●● | ●●● | ●●○ | ●●● | ●●● (real, free) |
| Supply Chain War Room | ●○○ | ●●○ | ●●● | ●●○ | ●●● | ●●● | ●●● | ●○○ (synthetic) |
| Regulatory Impact | ●○○ | ●●● | ●○○ | ●●● | ●○○ | ●○○ | ●●○ | ●●● |

**Recommendation:**
- **A** is the fastest route to a credible golden set. It keeps the finance and risk framing, has
  labelled ground truth, and needs human sign-off by nature.
- **B** is the stronger choice for a business audience. One simulated company could also host the
  financial-close and FP&A variance cases, since they share the same data and the same "explain
  the gap" pattern.
- Either way, build a fixed-pipeline version and an agent version and run both on the same cases.
  That makes the book's key architecture question testable: does the autonomy pay for its cost?
- Keep the existing support triage as a smoke test / "hello world" domain.

### 2.5 B in detail

The S&OP investigator's simulation and evaluation plan has its own document:
[sop_investigator_plan.md](sop_investigator_plan.md). In short: a weekly forward simulator of a
small company; root causes injected as interventions, with twin runs (with and without the cause)
giving the answer key; an observation layer that is the only thing the agent can read; a reviewed
catalogue of cause templates in difficulty tiers; and phases that build the Agent Ops practice
alongside the agent, ending with the simulator acting as live traffic with known answers.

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

### 3.1 From pipeline to agent: what each level adds to Agent Ops

Agency is a dial, not a switch. What matters is who picks the next step and how many paths are
possible. Each level keeps the Agent Ops practices of the levels above it and adds the ones in the
last column.

| Level | Who picks the next step | Possible paths | Agent Ops that starts at this level |
|---|---|---|---|
| **1. Fixed pipeline** (prompt chain) | Code | One | Baseline for every level: a span per step, per-step token and cost tracking, component evals per LLM step plus an end-to-end eval, schema validation of outputs, prompt and model versioning, golden set |
| **2. Pipeline with gates and routing** | Code, using model outputs as signals | A few, all listed in advance | Router accuracy (confusion matrix against labelled routes); gate pass and fail rates per step; cost and latency reported per route, since branches differ; golden set must cover every branch |
| **3. Evaluator-optimizer** (accept/reject and redo) | Model chooses from a fixed menu | Bounded, can all be drawn | Iteration cap; first-pass acceptance rate; iterations per run (cost and latency now vary); accept-after-cap rate; critic calibration against expert labels (the critic is a judge); critic independence from the generator |
| **4. Orchestrator-workers** | Model splits the work at run time into predefined worker types | Fixed shape, variable number and content | Plan-quality eval (right subtasks, nothing missing); fan-out limits and per-request budgets; trace trees with parent-child spans; worker-level failure isolation and partial-result handling; concurrency in load tests |
| **5. Agent** (tool loop) | Model: any tool, any arguments, when to stop | Open-ended | Trajectory evals (tool choice, arguments, redundant steps); step and token budgets with loop detection; run each case 3 to 5 times and measure consistency; stop-quality (premature or never-ending); least-privilege tool registry and audit of every call; prompt-injection red-teaming through tool outputs; recorded tool responses for reproducible evals; human approval before consequential actions |
| **6. Multi-agent** (agents calling agents) | Several models, each with its own loop | Open-ended, compounding | Hand-off evals (right agent, enough context passed); attribution of failures and cost to the agent responsible; identity and permission propagation across agents; protection against cascading loops between agents |

Most production systems are hybrids: a pipeline with one agentic node, such as the variance
investigation step inside an S&OP cycle. That keeps agent-level cost and unpredictability where the
problem needs it, and makes a clean experiment possible: swap the agentic node for a fixed version
and measure what the autonomy buys.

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

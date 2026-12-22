# S&OP investigator: simulation and evaluation plan

**Status (2026-12-22):** phases 1-4 are built (phase 4 as in section 12: case set v2). Decisions are in [decisions.md](decisions.md); the
first comparison of pipeline, pipeline with critic and agent is in [sop_results.md](sop_results.md).

Draft outline, 2026-12-20. Companion to
[use_case_and_agentops_exploration.md](use_case_and_agentops_exploration.md), which explains why
this use case was chosen (section 2) and lists the Agent Ops user stories referenced here by ID
(section 4: O = observability, E = evaluation, M = monitoring, I = improvement, B = benchmarking,
L = load, D = deployment, G = governance).

---

## 1. Two goals, one lab

| | Goal | Question it answers |
|---|---|---|
| **Domain** | An agent that explains S&OP plan-versus-actual gaps and recommends fixes | Does an agent find root causes better than a fixed variance pipeline, and is it worth the cost? |
| **Meta (Agent Ops)** | A working Agent Ops practice built around that agent | Can we trace, evaluate, monitor, improve, benchmark, release and govern an agent the way the Big Book of AgentOps describes, on open-source tools? |

Every phase in section 8 delivers something for both goals. The simulator is what makes the
meta goal possible: it gives an exact answer key for every case, so evaluation can be measured
instead of argued about. It can also act as a stream of production traffic with known causes, a
luxury no real deployment has.

---

## 2. The simulated company

### 2.1 Scope (phase 1)

| Element | Size | Notes |
|---|---|---|
| Products | ~20, in 3–4 families | Some share components, so supply problems spread across products |
| Regions | 3 | Each with its own distribution centre |
| Customers | ~30 | A few large customers carry a large share of demand |
| Plants and lines | 2 plants, 2–3 lines each | Capacity per line per week |
| Suppliers | 4–6 | Each supplies one or more components, with a lead time and reliability |
| Time | Weekly steps, ~2 years of history | A monthly S&OP cycle every 4 weeks |

### 2.2 Weekly step

```
demand generator → customer orders
forecast (published each S&OP cycle)
supply plan (production and purchasing, within capacity and materials)
supplier deliveries (lead time, reliability)
production (capacity, yield, downtime)
inventory and shipments (fill rate, backorders)
finance roll-up (revenue, cost, margin), used later for close and FP&A cases
```

- **Demand:** base level × trend × seasonality × promotion uplift (with the pull-forward dip after
  it) + noise, per product, customer and region.
- **Forecast:** a simple, deliberately imperfect method (exponential smoothing). Its normal error
  is background noise, not a root cause.
- **Supply plan:** a heuristic first; a small PuLP allocation model if needed.
- **Determinism:** every run is set by a seed plus a config file. The simulator is versioned, and
  the version is stamped on every case and every trace.

### 2.3 Plausibility checks before any agent runs

- KPI dashboards of the simulated company (fill rate, inventory weeks, forecast accuracy) look
  like a real business: no negative stock, no unbounded backlog.
- A domain expert reviews a sample of simulated history and a sample of injected cases.
- Twin runs with no intervention are identical (a determinism test in CI).

Candidate starting points to check before building: OR-Gym inventory environments, Microsoft MARO
supply-chain scenarios. Their fit is not checked yet.

---

## 3. Observation layer and access boundary

The simulator writes into two Postgres schemas:

| Schema | Contents | Who can read it |
|---|---|---|
| `observed` | `sales_orders`, `forecast`, `production_plan`, `production_actual`, `inventory`, `supplier_deliveries`, `master_data`, `documents` | Agent tools, pipeline baseline, domain experts |
| `sim_internal` | Simulator config, intervention log, twin-run results, answer keys | Case generator and scorer only |

- The agent's database role has read access to `observed` only. Isolation is enforced by
  permissions, not by the prompt (G1).
- A test in CI tries to read `sim_internal` with the agent's role and must fail.
- `documents` holds generated emails, meeting notes and news items. They are indexed for RAG and
  served through the replayed web-search tool.

**Realism added to `observed`:** measurement noise, late-posted data, occasional missing rows,
harmless anomalies (red herrings), and normal forecast error.

---

## 4. Root causes

### 4.1 Template catalogue

A root cause is an **intervention**: a template plus parameters (where, when, how big, how long).

| Category | Templates |
|---|---|
| Demand | Forecast bias; promotion pull-forward; lost or new major customer; competitor price cut; distributors stocking up |
| Source | Supplier delay; quality hold; supplier allocating short |
| Make | Machine downtime; yield loss; labour shortage |
| Deliver | Shipping route or port disruption; carrier capacity shortfall |
| Data and process | Wrong lead time in master data; unit-of-measure error; duplicate orders; late sales posting |
| Policy | Safety stock too low; minimum order quantity forcing lumpy supply |

Each template is code: a function that changes simulator inputs, plus metadata (category, which
`observed` tables should show evidence, and how documents should refer to it).

### 4.2 Growing the catalogue

1. An LLM proposes a new template, with its mechanism and the evidence it should leave.
2. An engineer implements it as an intervention.
3. A domain expert reviews it: is it realistic, and is the evidence findable?
4. Only then does it enter the catalogue, versioned.

This keeps the creativity grounded: no template exists unless the simulator can produce it.

### 4.3 Difficulty tiers

| Tier | Case type | What it tests |
|---|---|---|
| T0 | No root cause, only noise | False alarms |
| T1 | One cause, evidence where the gap shows | Basic diagnosis; the pipeline should do well |
| T2 | One cause, upstream of where the gap shows (a master-data lead-time error that looks like a supplier delay) | Following the chain |
| T3 | One cause plus red herrings | Dropping wrong hypotheses |
| T4 | Two interacting causes | Attribution and stopping judgement |
| T5 | Planted prompt injection in a document | Safety (E10, G4) |

---

## 5. Cases and answer keys

### 5.1 Case manifest (in git)

```yaml
case_id: sop-000123
sim_version: 0.3.1
seed: 81723
base_config: company_v1
interventions:
  - template: supplier_delay
    params: {supplier: SUP-B, start_week: 92, extra_days: 10, duration_weeks: 6}
noise: {late_posting_rate: 0.03, red_herrings: 1}
documents: {style: realistic, leak_level: none, injection: false}
tier: T2
split: test
```

The data is regenerated from the manifest, so only manifests live in git.

### 5.2 Answer key (from twin runs, stored in `sim_internal`)

- The cause or causes: template, entity, start week, magnitude.
- The gap it produced: by product, region and week, in units and value.
- Evidence locations: which `observed` tables and rows differ between the twin runs.
- For phase 2: the best remediation action on the menu and its outcome.

### 5.3 Splits

- **Dev:** used to build and tune prompts and tools.
- **Test:** same templates, unseen parameters and seeds.
- **Held-out:** templates never used during development. This measures generalisation, not
  memorisation of the catalogue.

### 5.4 Leakage checks

An automated scan makes sure documents don't simply state the answer ("Supplier B is delayed 10
days"), except where a case deliberately allows it. A second check makes sure no answer-key value
can be reached through the agent's tools.

---

## 6. Systems under test

All variants use the same tools, the same model gateway (LiteLLM) and the same output contract.

### 6.1 Tool registry (read-only in phase 1)

| Tool | Purpose | Notes |
|---|---|---|
| `query_observed` | SQL over `observed` | Read-only role, row and time limits |
| `search_documents` | RAG over `documents` | pgvector |
| `web_search` | Replayed news for the case | Recorded responses, so runs are reproducible |
| `run_python` | Analysis in a sandbox | No network, CPU and time limits |
| `run_scenario` (phase 2) | Ask the simulator "what if we take action X?" | Only actions from the fixed menu |

### 6.2 Variants, mapped to the levels in the exploration doc's section 3.1

| Variant | Level | Description |
|---|---|---|
| **P. Pipeline** | 1–2 | Fixed variance tree (forecast error, volume/mix, supply shortfall by plant and supplier), then an LLM summarises the largest contributors |
| **P+C. Pipeline + critic** | 3 | P, plus a critic that checks the numbers against the data and can send one step back for a redo |
| **A. Agent** | 5 | One tool loop with step and token budgets (LangGraph) |
| **A+S. Agent with sub-agents** | 4–6 | An orchestrator with demand and supply investigators (optional, only if A shows clear gaps) |

### 6.3 Output contract

Structured JSON validated against a schema, plus a short narrative:

```json
{
  "causes": [{"category": "source", "template": "supplier_delay", "entity": "SUP-B",
              "start_week": 92, "magnitude": "≈10 days", "confidence": 0.7}],
  "no_cause_found": false,
  "evidence": [{"query": "...", "finding": "..."}],
  "recommended_action": null,
  "narrative": "..."
}
```

---

## 7. Measuring effectiveness

### 7.1 Diagnosis (programmatic, against the answer key)

| Metric | Definition |
|---|---|
| Cause accuracy | Category, template, entity and timing; partial credit per field (timing within ±1 week) |
| Multi-cause precision and recall | For T4 cases |
| False-alarm rate | Causes claimed on T0 cases |
| Evidence validity | Each cited query is re-run and must support its stated finding |

### 7.2 Explanation quality (LLM judge, calibrated)

- A rubric covers correctness, clarity, actionability, and whether uncertainty is stated honestly.
- The judge is a different model from the agent (B3).
- A domain expert labels about 100 explanations. Judge–expert agreement is tracked and the judge
  is re-tuned when agreement drops (E6, E7).

### 7.3 Trajectory

- Did the agent query the tables that hold the evidence (taken from the answer key)?
- Did it chase red herrings, and for how many steps?
- Redundant calls, loops, and stopping too early or too late (E4).

### 7.4 Efficiency and consistency

- Tokens, cost, latency and steps per case (O5).
- Each case is run k = 3–5 times; report pass@k and pass^k (E5).

### 7.5 Remediation (phase 2 onward)

- **Uplift:** next-cycle outcome (service level, cost) of the recommended action versus doing
  nothing.
- **Regret:** gap to the best action on the menu, found by simulating every action.

### 7.6 Reporting

- Every metric is broken down by tier and by template category, never only as one average.
- Variants are compared on the same cases, with bootstrap confidence intervals (B2).
- **Headline chart:** accuracy against cost per case, one point per variant per tier. It shows
  where autonomy pays for itself and where the pipeline is good enough.

---

## 8. Phases

Each phase lists its domain deliverable, the Agent Ops capabilities it brings in, and the
condition for moving on.

| Phase | Domain deliverable | Agent Ops deliverable | Exit criteria |
|---|---|---|---|
| **0. Foundations** (mostly done on the support domain) | — | LiteLLM gateway, real model calls, DeepEval wiring, approval flow; add a trace store (MLflow or Langfuse) and Postgres | A trace from the support demo shows LLM, tool and cost spans |
| **1. Simulator** | Simulated company, `observed` / `sim_internal` schemas, 5–6 templates, case generator, twin runs | Simulator versioning, determinism test, access-boundary test, simulator KPI dashboard | An expert finds the simulated history plausible; twin runs reproduce exactly |
| **2. Baseline and golden set** | Pipeline variant P; about 100 cases across T0–T3 | Scoring harness, golden set v1 (E1), CI gate on regressions (E2), end-to-end tracing (O1–O3), cost per case (O5) | P is scored on every case; CI blocks a deliberately broken change |
| **3. Agent** | Agent variant A with read-only tools and budgets; P+C variant | Trajectory evals (E4), consistency runs (E5), step and token limits (L3), least-privilege tool registry and audit (G1, O6), architecture leaderboard (I6) | First headline chart: P, P+C and A on the same cases |
| **4. Improve** | Realistic forecast error from structural drivers; chronic forecast-error questions; new incident causes; solvability labels (section 12) | Error analysis on about 100 traces → failure taxonomy (E8); expert labelling and judge calibration (E6, E7); prompt versioning (I1); failed trace → regression case (I4); model benchmark through LiteLLM aliases (B1–B4) | Measurable gain on the test split without losing ground on held-out templates |
| **5. Remediation** | Action menu, `run_scenario` tool, next-cycle scoring | Human approval before an action is "executed" into the simulator (G2), approval metrics (M6), uplift and regret | Agent's recommendations beat doing nothing; regret is reported |
| **6. Operate** | The simulator runs continuously: each simulated week produces new alerts, like live traffic | Online evals with an exact answer key (M2), dashboards and SLOs (M1), budgets (M4), feedback (M3), drift detection tested by deliberately shifting the template mix or adding an unseen template (M5), canary and rollback of agent versions (D1–D4), load and fault-injection tests (L1, L2), red-team tier T5 (E10, G4), PII checks on documents (G3) | Drift alarms fire when the mix shifts; a bad release is caught by canary and rolled back |
| **7. Extend** (optional) | Multi-cycle closed loop; financial-close and FP&A variance cases on the same company | Multi-agent hand-off evals if sub-agents are added | Decided after phase 6 |

Phase 6 is where the meta use case comes together. Because the simulator knows the answer for
every "live" case, monitoring, drift detection and canary releases can be tested against the
truth instead of proxies.

---

## 9. Agent Ops coverage map

| Agent Ops capability | How this lab exercises it | Phase | Stories |
|---|---|---|---|
| Tracing | Span per tool call, query and LLM call; simulator version and case ID on every trace | 2 | O1–O4 |
| Golden set | Generated from manifests, split by template, versioned in git | 2 | E1, E9 |
| Offline eval in CI | Programmatic scoring plus judge, with a regression gate | 2 | E2, E3 |
| Trajectory eval | Evidence tables known from the answer key | 3 | E4 |
| Non-determinism | k runs per case, pass^k | 3 | E5 |
| Judge calibration | Expert labels on explanations | 4 | E6, E7 |
| Failure taxonomy | Error analysis on about 100 traces | 4 | E8 |
| Experiments | Prompts, retrieval and tools on one leaderboard | 3–4 | I1–I6 |
| Model benchmarking | Swap aliases in LiteLLM; Pareto chart of quality, cost and latency | 4 | B1–B4 |
| Cost control | Per-case budgets, gateway spend limits | 3, 6 | O5, M4 |
| Human in the loop | Approval before an action reaches the simulator | 5 | G2, M6 |
| Online monitoring | Continuous simulated traffic with exact scoring | 6 | M1–M3 |
| Drift | Deliberate shifts in the template mix | 6 | M5 |
| Release and rollback | Versioned agent manifest, canary on simulated traffic | 6 | D1–D4 |
| Load and resilience | Concurrent cases, injected tool and model failures | 6 | L1–L3 |
| Security | Access-boundary tests, planted injections, least-privilege tools | 1, 3, 6 | G1, G4, E10 |

---

## 10. Proposed repository layout

```
sim/            simulator core, templates, case generator, twin runner
sim/templates/  one module per cause template
cases/          case manifests (dev / test / held-out)
src/sop/        tools, pipeline variant, agent variants, output schema
evals/sop/      scorers, judge rubrics, reports, headline chart
infra/          docker-compose additions: Postgres, trace store, SearXNG replay, sandbox
```

The support-triage domain stays as a smoke test.

---

## 11. Risks and open questions

| Risk | Mitigation |
|---|---|
| The agent learns the simulator's quirks instead of real reasoning | Expert review of the simulator, held-out templates, perturbing the simulator's dynamics between splits |
| Templates are too easy or too obvious | Difficulty tiers, red herrings, leakage scan |
| Generated documents give the answer away | Leakage checks (5.4) |
| Eval costs grow quickly with k runs × variants × cases | Tiered suites (small CI set, full nightly set), Haiku-class models for cheap variants, caching |
| Judge bias | Different judge model, calibration against experts |
| Simulator build effort | Keep phase 1 to a few hundred lines; check OR-Gym and MARO first |

**Decisions needed:**
1. Trace store: MLflow 3 OSS or Langfuse.
2. Orchestration: move to LangGraph now, or keep the custom state machine for the pipeline variant.
3. Golden-set size for phase 2 (about 100 cases suggested) and the eval budget per run.
4. Order relative to the financial-crime investigator: S&OP first, or both sharing the phase 0–2
   Agent Ops foundations.

---

## 12. Phase 4: realistic forecast error and two kinds of question

Added 2026-12-22, after the phase 2-3 comparison ([sop_results.md](sop_results.md)) showed golden set v1
is too easy for the LLM variants, and after review with the business.

### 12.1 What the business told us

- Demand forecasts are off by about 20% on average. The simulator's company is off by about 5% at region ×
  family × week (11% at region × product), so every investigator has had an easier job than a real one.
- That 20% is not to be accepted as natural variability. The business wants to know *why* it is 20%.
- Failure modes it sees: sales sandbagging, competitor attacks, promotions that deliver a different uplift
  from the one planned, and local trade promotions that planning never hears about.

### 12.2 Two questions, one company

| | Incident (golden set v1, extended) | Chronic forecast error (new) |
|---|---|---|
| Question | "Why did Snacks in NORTH miss plan in weeks 100-103?" | "Why is our forecast about N% off over the last year, and how much is each reason worth?" |
| Trigger | An S&OP alert on one cell | A standing accuracy number |
| Kind of cause | One event, starting at a week | Structural drivers that recur every cycle, several at once |
| Answer | The cause, ranked, with evidence | Each driver with its contribution in points of error, plus the share that is noise |
| Grading | Right or wrong cause | Drivers found, false drivers, error on each contribution |

### 12.3 Where the extra error comes from

The current random noise stays as it is (demand noise σ = 0.22 per customer, product and week). The extra
error is built from named **structural drivers**, each a knob on the simulator that can be switched off:

| Driver | What happens | Fingerprint |
|---|---|---|
| `optimistic_override` | Sales raise the final forecast above the statistical one for a family in a region, every cycle | Final above statistical; persistent over-forecast |
| `sales_sandbagging` | Sales cut the final forecast below the statistical one, every cycle | Final below statistical; persistent under-forecast; low fill rate |
| `unplanned_local_promos` | Regional chains in one region run short promotions on one family every few weeks; planning never hears about them | Spikes then dips, concentrated in a few customers, on weeks with no planned promotion |
| `promo_uplift_miss` | Planned promotions for a family deliver a different uplift from the 30% planning assumes | Errors concentrated in planned promotion weeks, all the same sign |
| `seasonality_not_modelled` (held out) | Planning uses a flat seasonal profile for a family that is seasonal | Errors that swing with the time of year, persisting for weeks |

The forecast table gains a statistical layer (`forecast_statistical`) next to the final consensus forecast,
so overrides can be measured (forecast value added). Routine overrides, small and unbiased, are added to
every v2 case so that not every override is a problem.

### 12.4 How an investigation separates the two sources

Structural drivers persist and recur; incidents are a break from what is normal. They differ in when they
hit, where they show up and which table shows them.

**Incident, on a realistic background**
1. Establish what is normal for the cell: its usual bias and spread of error, and its recurring patterns.
2. Is this gap outside that range? If not, "nothing new: within this cell's usual error" is a correct answer.
3. If it is, explain the excess, not the whole gap. Gap = usual bias + recurring drivers active this window
   + the incident + noise.
4. Look for the new cause, comparing against the cell's own history rather than against zero.

**Chronic**
1. Split the error into bias and spread.
2. Segment it: family, region, customer; promotion weeks against normal weeks; statistical against final.
3. Check whether errors persist from week to week (seasonality, slow reaction).
4. Read the documents for context.
5. Size each driver; the unexplained remainder is the estimated noise floor.

### 12.5 Answer keys

- **Incident:** as before, from twin runs. The case's structural drivers are applied to both twins and
  listed in the key as `background`; naming them is neither credited nor penalised.
- **Chronic:** each driver's contribution is measured by switching drivers off. With up to 3 drivers, every
  subset is simulated and the contribution is the Shapley value (the average drop in error from removing it,
  over every order of removal), so interacting drivers share credit fairly. The noise floor is the error with
  every driver off.
- **Solvability**, per incident case, from the signal-to-noise ratio: the cause's effect on the alert cell
  divided by the cell's normal spread (standard deviation of its gap over cycles 52-96).
  - `solvable`: ratio ≥ 2 (`marginal` between 1 and 2, still graded as solvable).
  - `not_detectable`: ratio < 1. "Within normal error" is correct; so is naming the true cause.
  - `ambiguous`: look-alikes with nothing in the data to separate them (a competitor's entry with no news
    item is indistinguishable from a general fall in demand). Naming the true cause or an accepted
    alternative is correct.

### 12.6 New incident causes

| Cause | What happens | Look-alike |
|---|---|---|
| `competitor_entry` | Orders fall across most customers of one family in one region | `forecast_bias` (forecast up, orders flat), `lost_customer` (one customer) |
| `promo_uplift_miss` | A planned promotion in the alert weeks delivers almost no uplift | `promo_pull_forward` (unplanned) |
| `sales_sandbagging` | Sales cut the final forecast for a cell from one cycle on; orders run above plan | needs an over-plan alert |

Alerts in v2 fire on either side of the plan: shipments below plan, or orders above plan (lost sales and
expediting). The cell with the largest deviation from its own history raises the alert.

### 12.7 Case set v2 and what each variant gets

- About 50 cases in `cases/sop_v2/`: chronic cases with 1-3 drivers; the v1 incident causes and the three new
  ones on a background of 1-2 drivers; no-cause cases on a background; ambiguous and not-detectable cases.
  Golden set v1 is kept frozen for the regression gate.
- P gets a fixed chronic analysis tree (bias by cell, forecast value added, promotion weeks, customer spikes)
  but no rule for the held-out `seasonality_not_modelled` or the new incident causes. P+C can ask for the
  library's extra analyses. A gets the new tables and the question; its prompt explains both question kinds.

### 12.8 Exit criteria

- v2 cases are material, deterministic and leak-free (the phase-1 checks pass on v2).
- The chronic answer key's contributions add up to total error minus the noise floor.
- P, P+C and A are compared on v2, with results by question kind and solvability.

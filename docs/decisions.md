# Architecture decision log: S&OP investigator lab

Decisions made while building the lab described in
[sop_investigator_plan.md](sop_investigator_plan.md). Each entry says what was decided, why, and
what would make us revisit it. Newest entries at the bottom; superseded entries stay, marked as
such.

| ADR | Decision | Status |
|---|---|---|
| 001 | Phase-1 scope and repository layout | Accepted |
| 002 | Build our own weekly simulator in NumPy | Accepted |
| 003 | Company size, S&OP cycle and the alert | Accepted |
| 004 | Draw all randomness up front | Accepted |
| 005 | Answer key from twin runs; materiality rule | Accepted |
| 006 | Access boundary: separate files, read-only tool | Accepted |
| 007 | Documents from templates; optional reviewed LLM rewrite | Accepted |
| 008 | LLM access: local Qwen first, OpenRouter second | Accepted |
| 009 | Lab registry in SQLite until the trace store is chosen | Accepted |
| 010 | Lab web app: FastAPI and a no-build static page | Accepted |
| 011 | Validation checks and plausibility bands | Accepted |
| 012 | Cause catalogue, tiers and splits for phase 1 | Accepted |
| 013 | Manifests in git, generated data outside it | Accepted |
| 014 | One output contract and cause vocabulary for every variant | Accepted |
| 015 | Programmatic scoring; golden set v1 is the 42 phase-1 cases | Accepted |
| 016 | Tracing with OpenTelemetry into the lab registry; trace store still deferred | Accepted (refines 009) |
| 017 | Pipeline variants: a fixed variance tree (P) and the tree with a critic (P+C) | Accepted |
| 018 | Read-only tool registry; keyword document search; no Python or web tool yet | Accepted |
| 019 | Agent variant: a hand-written tool loop with budgets, not LangGraph | Accepted |
| 020 | Lab model aliases; LiteLLM gateway deferred again | Accepted (amends 008) |
| 021 | Regression gate: deterministic pipeline, case by case | Accepted |
| 022 | LLM judge: Sonnet 5.5, uncalibrated, reported beside the programmatic score | Accepted, with a known bias |
| 023 | Determinism check rebuilds cases the way they were built | Accepted (fixes 011) |
| 024 | Stream responses from the local model | Accepted |
| 025 | Fixes from the first comparison | Accepted |
| 026 | Phase 4: case set v2 beside a frozen v1; error built from structural drivers, current noise kept | Accepted |
| 027 | Three new incident causes and over-plan alerts | Accepted |
| 028 | Chronic forecast-error questions: metric, Shapley answer key, scoring | Accepted |
| 029 | Solvability labels and how background drivers are scored | Accepted |
| 030 | The pipeline's chronic tree; seasonality held out | Accepted |
| 031 | One agent prompt for both question kinds (agent-v3); v1 prompts unchanged | Accepted |
| 032 | Fixes from the v2 comparison: one-off overrides in the answer key; `rescore` | Accepted |
| 033 | Promotion windows: size promotion error over them, measure seasonality outside them | Accepted |
| 034 | Agent budgets: label forced submissions; 50 queries tried for the local model | Accepted (25 stays the default) |

---

## ADR-001: Phase-1 scope and repository layout

**Date:** 2026-12-20

**Decision.** Phase 1 delivers the simulated company, the cause catalogue, the case generator with
twin runs and answer keys, the observation layer, validation checks, LLM access to both providers,
and a lab web app. No agent or pipeline investigator yet; those are phases 2 and 3.

Layout:

| Path | Contents |
|---|---|
| `sim/` | Pure simulation: company, engine, templates, analysis, documents, observation writer, case builder |
| `src/sop/` | Lab code: registry, checks, CLI, investigator tools, LLM document rewriter, web app |
| `src/llm/openai_compat.py` | OpenAI-compatible client for the local model and OpenRouter |
| `cases/sop/` | Case manifests (in git) |
| `data/sop/` | Built cases, registry, reports, rewrite cache (not in git) |
| `tests/sop/` | Fast tests; no LLM calls |

**Why.** `sim/` has no dependency on the lab, so it can be reused by the investigators and tested on
its own. The support-triage domain is untouched and stays as a smoke test.

---

## ADR-002: Build our own weekly simulator in NumPy

**Decision.** A purpose-built weekly time-step simulator (`sim/engine.py`, about 300 lines), not
OR-Gym or Microsoft MARO.

**Why.** The lab needs three things a general environment doesn't give directly: interventions that
only edit time-varying knobs, an observation layer shaped like company systems, and bit-identical
twin runs. A weekly NumPy model is small enough to read in one sitting and runs a two-year
simulation in about 0.05 seconds.

**Not done.** OR-Gym and MARO were not evaluated in depth. If later phases need richer dynamics
(multi-echelon networks, discrete events within a week), check them before extending this engine.

**Model, briefly.**
- Demand per customer and product = base × trend × seasonality × promotions × noise.
- Every 4 weeks, planning publishes a 12-week forecast (8-week level, deseasonalised with the known
  seasonal shape and promotion calendar) and a 4-week production plan, capped by line capacity.
- Purchasing runs weekly: order-up-to on inventory position, using the lead time in master data.
- Production is limited by line availability, staffing and component stock.
- Output is allocated to regional DCs by need and arrives after the lane's transit time.
- Unfilled orders are lost (no backorders).

---

## ADR-003: Company size, S&OP cycle and the alert

**Decision.**
- 20 products in 4 families, 30 customers in 3 regions, 2 plants with 5 lines, 10 components from
  5 suppliers, 104 weeks.
- The investigation is always about the S&OP cycle covering weeks 100–103.
- The alert is the region × family cell whose shipments fell furthest below the sales plan,
  measured as a z-score against that cell's own history (cycles 52–96).

**Why.** Big enough that causes spread through shared components and lines, and that the agent
must choose where to look. Small enough to simulate in well under a second. A fixed analysis cycle
keeps cases comparable. The z-score stops naturally volatile cells from always raising the alert.

**Revisit** if cases need causes that build up over several cycles (phase 7).

---

## ADR-004: Draw all randomness up front

**Decision.** `Noise.draw(seed)` creates every random array (demand noise, minor stoppages, yield,
supplier lead-time jitter, observation noise) with fixed shapes before the simulation runs. The
engine itself is deterministic.

**Why.** The run with the root cause and the run without it then see exactly the same noise, so
their difference is the cause's effect and nothing else. The `twin_identity_no_cause` check
confirms that the two runs are identical when there is no cause.

---

## ADR-005: Answer key from twin runs; materiality rule

**Decision.**
- Every case runs twice:
  - **factual:** with root causes and red herrings;
  - **counterfactual:** red herrings only.
- The answer key is the cause (template, entity, start week, parameters), plus the twin difference:
  the effect on the alert cell, the cells it affected, and the tables where it left traces.
- A cause case is kept only if:
  - the alert cell is at least 5% below plan, and
  - the cause explains at least half of that gap.
- The generator resamples parameters (up to 40 times) until both hold.

**Why.** Nobody has to write down by hand what each cause affects. Keeping red herrings in both runs
means they never count as part of the answer. The materiality rule rules out cases where the "right
answer" barely matters.

---

## ADR-006: Access boundary: separate files, read-only tool

**Decision.**
- Each case has two SQLite files:
  - `observed.sqlite`: what company systems would show;
  - `internal.sqlite`: manifest, answer key, evidence, KPIs for both runs.
- Investigators reach data only through `src/sop/tools.ObservedDB`, which:
  - opens the file read-only;
  - installs an SQLite authorizer that allows only SELECT and READ (no ATTACH, writes, schema
    changes, PRAGMA or extension loading);
  - caps rows and query time.

**Why.** Isolation is enforced in code, not by prompt. A separate file means even a crafted query
has nothing to reach: the `access_boundary` check tries six escape routes and all are blocked. The
lab web app reads `internal.sqlite` directly, as a privileged reviewer.

**Revisit** when moving to Postgres (with schemas and roles), if the trace store needs it.

---

## ADR-007: Documents from templates; optional reviewed LLM rewrite

**Decision.**
- Documents (S&OP minutes, supplier emails, QA notes, maintenance logs, news, IT tickets) come from
  deterministic templates.
- Some hint at the cause without stating it.
- An optional pass (`build --rewrite-docs N`) has the local model rewrite emails, news and notes for
  realism.
- Rewrites are cached by content hash. A rewrite is rejected if it:
  - leaks the answer (forbidden phrases);
  - drops an identifier or number;
  - **adds** an identifier or number that wasn't in the original.
- Cached rewrites are re-reviewed on every build.

**Why.** Templates keep cases reproducible and the leakage scan meaningful. The "adds" rule came from
a real failure: Qwen rewrote a holiday notice from SUP-E and signed it "SUP-D". That plants false
evidence that could send an investigator after the wrong supplier.

**Trade-off.** The review is conservative, so some harmless rewrites are rejected and the original
text is kept.

---

## ADR-008: LLM access: local Qwen first, OpenRouter second

**Decision.**
- **local** (`qwen-local` at `llm.wildenode.com`, Cloudflare Access headers): the default for
  document rewrites now and for the investigator agent in phase 3.
- **openrouter**:
  - default model `anthropic/claude-sonnet-5.5`;
  - requests send `provider.data_collection: "deny"` and `require_parameters: true`;
  - used as the fallback when the local model isn't good enough, and as the LLM judge (a different
    model family from the agent).
- Both go through one OpenAI-compatible client (`src/llm/openai_compat.py`), which records latency,
  tokens, reasoning tokens and cost for every call. Cost is reported by OpenRouter; it is zero for
  local.

**Evidence (2026-12-20 probes, recorded in the registry):**

| | Local Qwen | OpenRouter Claude Sonnet 5.5 |
|---|---|---|
| Chat | Works, about 0.7 s for a short reply | Works, about 1.3 s |
| Tool calling | Works, including parallel calls; drove a 4-step loop | Works |
| Structured output (`json_schema`) | Schema enforced, but the classification was wrong: "deliver" for a late supplier, which should be "source" | Correct |
| Long context | 158k-token prompt answered correctly (48 s) | Not tested |
| Generation speed | About 43 tokens/s; reasoning model, emits `reasoning_content` | — |
| Cost | Free per call | About $0.001 per short call; weekly key limit $50 |

**Consequence.** The local model is capable enough to run the agent loop. Its judgement on
classification is weaker, so phase 3 should benchmark it against Sonnet 5.5 on the dev split before
committing. That comparison is one of the lab's intended experiments anyway.

**Not done yet.** These providers are not yet behind the LiteLLM gateway. The support domain's
gateway config is unchanged. Routing the lab through LiteLLM (aliases for local and OpenRouter
models, budgets, fallbacks) is planned for phase 3, when the agent makes enough calls for budgets to
matter.

---

## ADR-009: Lab registry in SQLite until the trace store is chosen

**Decision.** `data/sop/lab.sqlite` records:
- every run (generate, build, check, LLM probe), with sim version and git commit;
- every built case, with its fingerprint;
- every validation check result;
- every LLM call.

**Why.** Phase 1 has no agent traces yet, and the MLflow vs Langfuse decision (plan, section 11) is
better made in phase 2, against real investigator traces. The registry is small, has no server, and
gives the web app everything it shows today.

---

## ADR-010: Lab web app: FastAPI and a no-build static page

**Decision.** `src/sop/web/app.py` (FastAPI) serves a single `index.html` with plain JavaScript and
hand-drawn SVG charts. It runs separately from the support API, on port 8100
(`python -m src.sop.cli serve`).

**Why.** No Node build step and no chart library to install. It reuses FastAPI, which the repo
already depends on. The page shows:
- the alert as the investigator sees it;
- the answer key, behind a "reveal" button;
- twin-run charts;
- the documents;
- a data explorer that goes through the investigator's own read-only tool;
- the Agent Ops records.

---

## ADR-011: Validation checks and plausibility bands

**Decision.** `python -m src.sop.cli check` runs ten checks and records them:

| Check | Pass condition |
|---|---|
| determinism | Three cases rebuilt twice from their manifests produce identical observed data, matching the registry |
| twin_identity_no_cause | With no cause, the factual and counterfactual runs are identical |
| access_boundary | Six escape attempts are blocked; no internal table is visible |
| plausibility | No-cause company metrics are inside the bands below; no negative stock |
| materiality | Every cause case: gap ≥ 5% below plan, ≥ 50% explained by the cause |
| alert_attribution | Every alert points at a cell the cause moved by ≥ 3 points |
| evidence_visible | Every cause leaves traces in at least one of its declared tables |
| alert_separation | No-cause alert gaps are smaller than cause alert gaps (warn only) |
| document_leakage | No document states the answer |
| split_hygiene | Held-out templates appear only in the held-out split; every active template has cases |

Plausibility bands for the second simulated year, set by judgement for a consumer-goods business:

| Metric | Band |
|---|---|
| Fill rate | 95–99.9% |
| Line utilisation | 60–95% |
| Forecast error (weekly WAPE) | 5–35% |
| DC cover | 0.2–3 weeks |
| Late deliveries | 2–20% |

**Known warning.** `alert_separation` warns because no-cause alerts reach 6.3% below plan while the
smallest cause alert is 5.5%. That is deliberate: deciding "this is noise" should not be trivial.
If the overlap makes scoring ambiguous in phase 2, raise `MIN_GAP`.

---

## ADR-012: Cause catalogue, tiers and splits for phase 1

**Decision.**
- **Active templates (9):** forecast_bias, promo_pull_forward, lost_customer, supplier_delay,
  quality_hold, line_downtime, labour_shortage, lane_disruption, master_data_lead_time.
- **Inactive:** safety_stock_cut. In 12 trials, removing 0.5 weeks of safety stock never produced a
  gap the cause explained.
- **Case set:** 42 cases. Each active template has 3 cases at its base tier plus 1 at T3 (both red
  herrings added). There are also 6 no-cause cases.
- **Tiers:**
  - T0: no cause.
  - T1: evidence where the gap shows.
  - T2: upstream or disguised. For supplier_delay and quality_hold, T2 also drops the hint document.
  - T3: with red herrings.
  - T4 (two interacting causes) and T5 (planted prompt injection) come later.
- **Splits:**
  - labour_shortage and lane_disruption are **held out**: never used while developing the
    investigator.
  - The other templates alternate between dev and test.

**Why.** It covers every category except policy with real, material cases. Held-out templates
measure generalisation rather than memorising the catalogue.

---

## ADR-013: Manifests in git, generated data outside it

**Decision.**
- Case manifests (`cases/sop/*.json`: seed, template, parameters, tier, split, sim version) are
  committed.
- Everything under `data/` is regenerated and ignored by git: case databases, registry, reports and
  the LLM rewrite cache.

**Why.** Manifests are small and reviewable, and rebuilding from them is deterministic. That's the
`determinism` check. The rewrite cache is the one exception to "free to delete": deleting it means
rewriting again, with new LLM calls and different text.

---

## ADR-014: One output contract and cause vocabulary for every variant

**Date:** 2026-12-21

**Decision.** Every investigator returns the same `Diagnosis` (`src/sop/contract.py`):
`no_cause_found`, up to three ranked `causes` (category, template, entity, start week, confidence,
explanation), cited `evidence` (SQL plus a one-line finding) and a `narrative`.

- The cause vocabulary is the catalogue's template names plus `other`, with a fixed way to write each
  entity (`SUP-B`, `C04`, `A2`, `PLT-A->WEST`, `Snacks/NORTH`, `N-C01`).
- Every variant sees the whole vocabulary, including the two held-out templates. The vocabulary is
  the company's list of known failure modes; "held-out" means no variant was built or tuned on those
  cases, not that their names are secret.
- The narrative is required and at least 40 characters (added after the first comparison: 13 of 42
  Sonnet agent diagnoses had an empty narrative).

**Why.** One schema means one scorer and like-for-like comparison. Ranked causes with confidence
allow top-1 accuracy, top-3 recall, false-alarm rate and calibration checks.

**Revisit when** cases have two interacting causes (tier T4): the scorer then needs precision and
recall over the cause list.

---

## ADR-015: Programmatic scoring; golden set v1 is the 42 phase-1 cases

**Decision.**
- **Headline accuracy:** for a cause case, the top-ranked cause has the right template and entity;
  for a no-cause case, the investigator says there is no cause (or claims nothing at 0.3 confidence
  or more).
- **Partial credit:** category 0.2 + template 0.4 + entity 0.3 + start week within 2 weeks 0.1.
- **Entity matching:** identifiers are pulled out of free text and normalised (`supplier sup-d` →
  `SUP-D`, `C4` → `C04`); the answer key's identifiers must all appear.
- **Also reported:** in top 3, false-alarm rate (T0), miss rate, evidence validity (each cited query
  runs on the observed tables and returns rows), evidence-table coverage (share of the answer key's
  evidence tables the investigator queried), queries touching a red herring, duplicate queries.
- **Aggregates:** overall and by split, tier and category, with 95% bootstrap intervals; pass@k and
  pass^k when cases are repeated.
- **Golden set v1:** the 42 phase-1 cases (17 dev, 17 test, 8 held-out), not the 100 the plan
  suggested.

**Why 42.** It is what phase 1 built and validated, and it was enough to separate the variants
that fail (P on held-out templates, transport errors) from those that don't. Agent runs on the local model take about 6 minutes a case at 8 in parallel, so
every 40 extra cases is about 30 minutes per variant. The cost is wide intervals (a 95% range of
roughly ±10 points at 90% accuracy), so small differences between variants are not meaningful yet.

**Weaknesses, known.** Evidence validity only checks that a cited query returns rows, not that the
rows support the finding (that needs the judge or a person). Timing tolerance is generous.

**Revisit when** phase 4 adds harder cases: the first comparison shows the set is too easy for the
better variants (see `docs/sop_results.md`).

---

## ADR-016: Tracing with OpenTelemetry into the lab registry; trace store still deferred

**Date:** 2026-12-21

**Decision.** Investigators are instrumented with the standard OpenTelemetry API. One root span per
investigation (case, variant, model, prompt version, sim version, eval run) has children for every
LLM call (`llm.*`: tokens, cost, latency, output, tool calls), tool call (`tool.*`: SQL, rows,
errors, access denials), pipeline analysis (`analysis.*`) and critic verdict. A small exporter writes
finished spans to the `spans` table in `lab.sqlite`, and the lab web app shows them as a trace next
to the answer key.

**Why not Langfuse or MLflow now.** Both need extra services (Langfuse: Postgres, ClickHouse and
Redis; MLflow: a tracking server for the UI) and neither shows a trace next to the simulator's
answer key, which is the most useful view in this lab. OpenTelemetry keeps the door open: both
accept OTLP, so adding either is a second exporter, not a change to the investigators. Attribute
names follow the OpenTelemetry `gen_ai.*` conventions where they exist.

**Revisit when** traces are needed outside this machine, by several people, or in volume (phase 6
online monitoring). Then add an OTLP exporter to Langfuse (better for annotation queues and human
labelling in phase 4) or MLflow.

---

## ADR-017: Pipeline variants: a fixed variance tree (P) and the tree with a critic (P+C)

**Decision.**
- `src/sop/investigators/analyses.py` is a library of 13 standard S&OP analyses (gap split into
  demand and supply, forecast revisions, order pattern, customer mix, DC inventory, transfer transit
  times, production against plan, line hours, component cover, supplier on-time delivery, quality
  holds, master-data changes, documents). Each is fixed SQL through the same read-only tool the
  agent uses.
- **P** (level 1–2): split the gap; if demand-led, run the three demand analyses, else the five
  supply analyses; apply hand-written rules; one optional LLM call writes the narrative.
- P's rules were written and tuned on the **dev split only**, and only for templates that appear
  there. It has no rule for labour shortage or lane disruption, and no transit-time analysis in its
  tree, as a real variance tree would lack rules for failure modes nobody has met yet. With no rule
  firing on a supply gap it reports `other` at low confidence.
- **P+C** (level 3, evaluator-optimizer): an LLM critic sees the alert, P's analysis results and
  P's diagnosis. It can ask once for up to two more analyses from the library, then accepts or
  revises. Output is JSON constrained by `response_format: json_schema`.

**Why.** It makes the exploration doc's complexity table concrete with three points on it, and tests
the plan's central question: where does autonomy pay for itself?

---

## ADR-018: Read-only tool registry; keyword document search; no Python or web tool yet

**Decision.** `src/sop/investigators/tools.py` declares every tool with a permission level. All are
`read`: `query_observed` (SQL through `ObservedDB`, 60 rows shown to the model, a hint to aggregate
when cut), `search_documents` (term-overlap ranking) and the terminal `submit_diagnosis`. Every call
is an audit span, and every SQL statement is kept for trajectory scoring. A tool call with a
misnamed argument key is tolerated (Qwen once sent `query_observed: ...` instead of `sql: ...`).

**Not built yet, and why.**
- `run_python`: SQL aggregates covered every analysis the agents attempted. A sandbox (no network,
  CPU and time limits) is real work; it comes when cases need statistics SQLite can't do.
- `web_search` (replayed news): news items already sit in `documents`.
- Vector search (pgvector): each case has 6–8 documents; keyword ranking is enough.

**Revisit when** the document corpus grows (phase 6 continuous traffic) or cases need modelling.

---

## ADR-019: Agent variant: a hand-written tool loop with budgets, not LangGraph

**Decision.** `src/sop/investigators/agent.py` is a plain loop over the OpenAI-compatible chat API:
the model calls tools until it calls `submit_diagnosis`.
- **Budget per case:** 25 tool calls, 400k prompt tokens, $0.60, 15 minutes. When one is reached the
  model gets one more turn with only `submit_diagnosis` available.
- **No forced `tool_choice`:** Claude Sonnet 5.5 rejects forced tool choice, so the loop nudges
  instead (at most twice) and accepts a JSON diagnosis written as text.
- An invalid submission gets the validation error back and may resubmit.
- Provider reasoning details (OpenRouter `reasoning_details`) are passed back with each assistant
  turn; Qwen runs with thinking on.
- **Prompt v2** (`PROMPT_VERSION`): company description, table list, a generic investigation method
  (size the gap, follow the chain upstream, compare with normal weeks and peers, rule out events too
  small to matter, name the most upstream provable cause), the catalogue, and the rules. It contains
  no template-specific rules and was written before looking at any test or held-out case.

**Why not LangGraph.** The loop is about 100 lines; LangGraph would add a graph abstraction and
checkpointing that a single read-only agent doesn't use, and its message types would sit between the
lab and two providers with different quirks. LangGraph (or another framework) earns its place with
sub-agents (variant A+S), human approval steps and resumable runs in phase 5.

---

## ADR-020: Lab model aliases; LiteLLM gateway deferred again

**Decision.** Runs name a model by a lab alias (`src/sop/evaluate.py`, `MODELS`): `qwen` (local,
thinking on), `qwen-fast` (thinking off), `sonnet` and `haiku` (OpenRouter). Every call is still
recorded with provider, model, tokens and cost.

**Why not LiteLLM yet** (ADR-008 planned it for phase 3). The aliases already give one-line model
swaps; the OpenRouter key's weekly limit is a hard spend cap; and the whole comparison cost about $5,
so gateway budgets and fallbacks would not have changed anything. Running the gateway adds a process
and a config file to keep in step.

**Revisit when** phase 4 benchmarks several models (the gateway's aliases, fallbacks and spend
tracking then pay off), or when more than one person runs evals against shared keys.

---

## ADR-021: Regression gate: deterministic pipeline, case by case

**Decision.** `python -m src.sop.cli gate` runs P without an LLM on every case and compares case by
case with `evals/sop/gate_baseline.json` (in git). Any case that was right and is now wrong fails
the gate (exit code 1), and the result is recorded as a check. `--update` accepts a new baseline.
A test breaks P's supply rules on purpose and asserts the gate reports the regression.

**Why.** P without an LLM is deterministic, so an exact gate has no flakiness. It guards the shared
pieces every variant relies on: case building, analyses, the tool, the contract and the scorer.

**Not gated yet.** LLM variants vary from run to run; gating them needs k repeats and a tolerance,
which is phase 4 work (E2 for agents).

---

## ADR-022: LLM judge: Sonnet 5.5, uncalibrated, reported beside the programmatic score

**Decision.** With `--judge`, Claude Sonnet 5.5 grades each narrative 1–5 on correctness, evidence,
clarity and calibration, given the answer key. Judge scores are shown beside the programmatic
accuracy and never replace it.

**Known bias.** The plan (B3) says the judge should be a different model from the agent. That holds
for the Qwen runs but not for the Sonnet runs, which Sonnet grades itself. Treat Sonnet's judge
scores as optimistic until phase 4, which calibrates the judge against a person's labels and adds a
judge from another family.

---

## ADR-023: Determinism check rebuilds cases the way they were built

**Date:** 2026-12-21

**Decision.** The determinism check uses the cached document rewrites only if the latest build used
them (recorded per case in the registry).

**Why.** Running `all` without `--rewrite-docs` failed the check: it rebuilt with cached rewrites and
compared against cases built without them. Found when the case set was rebuilt on 2026-12-21.

---

## ADR-024: Stream responses from the local model

**Date:** 2026-12-21

**Decision.** The OpenAI-compatible client streams responses when the provider is configured to
(`ProviderConfig.stream`), and the local provider is. Streamed content, reasoning, tool-call
fragments and usage are reassembled into the same `ChatResult`, which now also carries the assistant
turn to send back (`message`), so callers no longer rebuild it from the raw response.

**Result.** The rerun had no 524s, with single calls lasting up to 124 seconds.

**Why.** The first Qwen agent run lost 3 of 42 cases to HTTP 524. The local model sits behind
Cloudflare, which ends a request when the origin sends nothing for 100 seconds. With 8 cases sharing
the server, a long reasoning step crossed that line. Streaming sends tokens as they are made, so the
connection never idles. The failure showed up in the traces (an `llm.agent_step` span with an error),
not in the accuracy numbers' explanation, which is the point of tracing.

**Also.** Per-case latency on the local model rose to 7 minutes at 8 in parallel (versus about 100
seconds alone). The case budget's 15-minute limit is checked between steps, so one case ran to 20
minutes. Run the local model at lower concurrency, or enforce the time limit inside a call, if
latency matters.

---

## ADR-025: Fixes from the first comparison

**Date:** 2026-12-21

The first full comparison (see `docs/sop_results.md`) turned up these, each fixed and covered by a
test:

| Finding | Where it showed | Fix |
|---|---|---|
| 13 of 42 Sonnet agent diagnoses had an empty narrative | Judge comments; result rows | Narrative required (40+ characters) in the contract and the prompt (agent prompt v2); 0 of 42 empty afterwards |
| The Qwen critic said "request" without naming analyses, then decided without them | Critic spans in the trace | `requests` is required in the critic schema; an empty request gets one retry listing the valid names |
| A case with no diagnosis crashed the run's aggregation on a no-cause case | Run left in `running` state | Scorer treats a missing diagnosis as wrong, not as a false alarm; `summarise` rebuilds a run's summary from stored results |
| Runs with one case wrote NaN into their summary, and the web app returned 500 | Evaluations tab | Bootstrap returns no interval below 2 cases; the app cleans old summaries |
| Tool calls weren't nested under the agent step that made them | Trace view | Tool calls run inside the step's span; the trace view orders spans as a tree |
| Sonnet judged its own agent's narratives (ADR-022) | Design review | A second judge from another family (`gpt`: OpenAI GPT-6.2 Sol) can grade any run after the fact with `rejudge`; both are shown |
| The local model's server dropped all open connections at once (17:46 UTC) | 7 cases of the Qwen critic run errored together | `retry-errors <run>` re-runs only errored cases, in place, and lists them in the run summary. Errors are counted apart from wrong answers (`errors` in every summary) |
| The leaderboard ranked a dev-only consistency run as a variant's result | Evaluations tab | Only full-set runs are ranked (latest per variant and model); repeated runs get their own consistency table |


---

## ADR-026: Phase 4: case set v2 beside a frozen v1; error built from structural drivers, current noise kept

**Date:** 2026-12-22

**Context.** The business says its forecast is off by about 20% on average, and wants to know why rather than
accept it as noise. The simulated company was off by about 5% at region × family × week, so every investigator had
an easier job than a real one, and golden set v1 was saturated (ADR-025, `docs/sop_results.md`). The plan is in
`docs/sop_investigator_plan.md` section 12.

**Decision.**
- Keep the current random noise exactly (demand σ = 0.22 per customer, product and week). The extra error comes from
  named **structural drivers** (`sim/drivers.py`): `optimistic_override`, `sales_sandbagging`,
  `unplanned_local_promos`, `promo_uplift_miss`, `seasonality_not_modelled`. Each is a set of scenario knobs that can
  be switched off on its own. Small unbiased routine overrides (σ = 5% per region, family and cycle, drawn from
  their own random stream) are added to every v2 case, so not every override is a problem.
- The engine gains a statistical forecast layer (`forecast_statistical`), planned promotions that can miss their
  uplift, and the seasonal profile planning believes in. All default to neutral.
- A new case set, v2 (`cases/sop_v2/`, `data/sop/cases_v2/`, ids `sop2-…`), of 47 cases. Golden set v1 is frozen:
  it rebuilds byte for byte (checked against the registry fingerprints), and the regression gate still runs on it.
  v2 cases add two observed tables, `investigation_request` and `forecast_statistical`; v1 cases are written
  exactly as before.
- Drivers are sized so a case with 2-3 of them lands at 12-18% WMAPE against a floor of about 7%. That is short of
  20%, on purpose: the gap to 20% would have to come from making the noise louder, which the business rejected.

**Revisit when** the business can say which drivers it sees most; the driver mix and sizes are guesses.

---

## ADR-027: Three new incident causes and over-plan alerts

**Date:** 2026-12-22

**Decision.**
- `competitor_entry`: orders for one family in one region fall across most customers, ramping over 3 weeks.
  Look-alikes: `forecast_bias` (forecast up, orders flat) and `lost_customer` (one customer).
- `promo_uplift_miss`: a planned promotion in the alert weeks delivers almost no uplift. It uses a new template
  hook, `prepare`, which puts the planned promotion in both twins so the counterfactual has the promotion at its
  planned uplift.
- `sales_sandbagging`: the final forecast for one cell is cut 25-35% from one cycle on.
- Alerts can now fire on either side of plan (v2 only): shipments below plan, or orders above plan (lost sales).
  The cell that deviates most from its own history wins. Materiality for over-plan alerts: orders at least 8% above
  plan, with the cause explaining at least half.
- v1's case generator iterates an explicit list of v1 templates, so adding templates cannot change v1.

---

## ADR-028: Chronic forecast-error questions: metric, Shapley answer key, scoring

**Date:** 2026-12-22

**Decision.**
- **Metric.** WMAPE at region × family × week over weeks 52-103. For week w, the forecast is the final forecast
  published at the latest cycle on or before w-1 (`cycle_week = ((w - 1) / 4) * 4`), against ordered quantity. The
  same definition is in the agent's prompt and in the pipeline's analyses, so all variants measure the same thing.
- **Answer key.** Every subset of the case's drivers is simulated with the same noise (at most 8 runs; about
  0.4 s). Each driver's contribution is its Shapley value, the average rise in WMAPE when it is added over every
  order of adding them. Contributions add up exactly to total minus floor (checked on every case), and interacting
  drivers share credit fairly. The noise floor is the WMAPE with every driver off.
- **Scoring.** Correct means every material driver (worth at least 1 point) is named and no driver is named that
  is not in the case. Drivers under 1 point may be named or not. Also reported: driver recall, false drivers per
  case, and contribution error (mean absolute error of the stated points; an unnamed driver counts its whole
  contribution). Partial credit: 0.6 × recall + 0.2 × no false drivers + 0.2 × contribution accuracy. Two
  incident names are accepted as aliases for the chronic drivers they describe: `forecast_bias` for
  `optimistic_override`, `promo_pull_forward` for `unplanned_local_promos`.
- The output contract gains two optional fields, `Cause.contribution_pct_points` and `Diagnosis.noise_floor_pct`,
  and a `forecast` category.

**Known weakness.** A case whose drivers are all under 1 point (one in 14) is correct for any answer that names no
false driver.

---

## ADR-029: Solvability labels and how background drivers are scored

**Date:** 2026-12-22

**Decision.**
- Every v2 incident case carries 1-2 structural drivers as **background**, applied to both twins. Naming a background
  driver is neither credited nor penalised: it is the usual error, not the answer. A claim that matches the true cause
  is never discarded as background.
- **Signal-to-noise ratio** = the cause's effect on the alert cell ÷ the cell's normal spread (standard deviation of
  its gap over cycles 52-92). `solvable` ≥ 2, `marginal` 1-2 (graded as solvable), `not_detectable` < 1.
- `not_detectable` cases (4) are generated by weakening a cause until it disappears into the noise. "No cause" is
  correct; so is the true cause.
- `ambiguous` cases (2): a competitor's entry with no news item, which looks like any fall in demand. The true
  cause or `other` on the same cell is correct.

---

## ADR-030: The pipeline's chronic tree; seasonality held out

**Date:** 2026-12-22

**Decision.** P gets a fixed forecast-error breakdown. It runs four analyses from a new chronic library
(`error_overview`, `forecast_value_added`, `promotion_weeks`, `customer_spikes`), applies fixed rules (an override
bias of 10 points or more by region or family; a promotion uplift 12 points or more off plan; a region with at
least 20 customer spikes, 4 times any other), and sizes each finding by the error it would remove. The rest is the
noise floor. The library also has `seasonal_error`, which P never runs but P+C's critic can ask for. That mirrors
v1, where the critic could ask for `line_hours` to catch the held-out labour shortage. `seasonality_not_modelled`
appears only in the held-out split.

P gets no rules for the three new incident causes, just as v1's P had none for its held-out templates: a fixed
tree covers the failure modes its designers have seen.

---

## ADR-031: One agent prompt for both question kinds (agent-v3); v1 prompts unchanged

**Date:** 2026-12-22

**Decision.** v2 cases get a new system prompt that states the two question kinds, the forecast-error metric, the
statistical and final forecast layers, a method for each kind, and the extended cause catalogue. For incidents it
adds one instruction: establish what is normal for the cell first, and name only a cause that breaks from it. v1
cases keep the agent-v2 prompt word for word, including the v1 cause catalogue (`catalogue_text(phase4=False)`), so
v1 results stay comparable. The critic gets a short note for each v2 question kind in the same way.

---

## ADR-032: Fixes from the v2 comparison: one-off overrides in the answer key; `rescore`

**Date:** 2026-12-22

**Context.** In the first v2 runs, P+C with Sonnet false-alarmed on 4 of 6 no-cause cases, always naming a
forecast override on the alert cell. In those cases the routine override for that cell in the alert cycle was large
(7-21%), so "the consensus was overridden this cycle" is a fair reading of the data. The answer key treats routine
overrides as noise and could not see them.

**Decision.**
- The answer key records the alert-cycle routine override on the alert cell. When it is 6% or more and pushes the
  plan the way the gap goes (up for a shortfall, down for orders above plan), naming it (`forecast_bias`,
  `optimistic_override` or `sales_sandbagging` on that cell) is treated like naming a background driver.
- `rescore <runs>` re-scores stored diagnoses against current answer keys without calling any model. It keeps
  trajectory metrics from the original scoring and records which cases changed. Every v2 run was rescored after
  the fix.

---

## ADR-033: Promotion windows: size promotion error over them, measure seasonality outside them

**Date:** 2026-12-22

**Context.** On chronic questions, both Sonnet variants named `seasonality_not_modelled` in a case with no
seasonality driver (sop2-chronic-008): Beverages ran a promotion programme every six weeks whose uplift missed the
plan. The traces showed two causes. First, `seasonal_error` averaged bias over 13-week blocks including promotion
weeks, so the promotion misses made Beverages swing 8.6 points against 1.5-3.3 for the other families. Second,
`promotion_weeks` sized the promotion driver at 1.3 points (the answer key: 4.4), because it counted only the
promotion weeks themselves; a wrong uplift also brings a stock-up before and a dip after. The critic saw about four
points of unexplained Beverages error and gave them to seasonality.

**Decision.**
- A promotion window is the week before a promotion, the promotion, and the two weeks after.
- `promotion_weeks` reports one size, `points_caused_by_promotions`: error in the family's promotion windows beyond
  the error rate the same region's other families show outside their own windows. Two competing sizes were tried
  first; the critic picked the smaller, so the old one was removed. The pipeline's promotion rule uses the new size.
- `seasonal_error` measures the statistical forecast's bias swing on clean weeks only (outside every window). It
  reports the swing with promotion weeks too, the share of clean region-weeks, how many regions lean the same way, and
  the other families' median swing as a yardstick. A 13-week block with under 25% clean region-weeks is not measured;
  a family with fewer than two measured blocks is reported as not measurable, with a note, instead of guessed.
- Checked on all 14 chronic cases: true seasonality swings about 35 points with every region agreeing; families
  without it swing 1-7 points; promotion-programme families are now "not measurable" (13-22% clean).
- Seasonality stays held out from the pipeline's own rules (ADR-030); only the critic sees this analysis. The
  agent's tools are unchanged (raw SQL), by choice: the comparison keeps the agent as open investigation.
- A critic reply that revises to "a cause exists" but lists no causes is retried once, then dropped in favour of the
  pipeline's draft. One Sonnet critic reply did this (reason "placeholder") during the reruns. The same single
  retry covers a reply cut off by the token limit and a revision off the schema; the contract now rejects
  contributions outside ±100 points and infinite values (one Qwen reply sized a driver at infinity).

**Why this is realistic, and where it isn't.** Cleansing promotion weeks before fitting a baseline and seasonal
profile is standard demand-planning practice. Real data is harder: promotion calendars miss local trade deals,
promotions cluster in peak season, moving holidays aren't smooth, and orders lag consumer demand. The simulator has
none of those yet, so this check is easier here than it would be on real data.

---

## ADR-034: Agent budgets: label forced submissions; 50 queries tried for the local model

**Date:** 2026-12-22

**Context.** The agent's budget is 25 queries, 400k prompt tokens, $0.60 and 15 minutes per case; when one runs out
it must submit at once. Those forced answers were recorded as ordinary submissions, so the results could not show
which cases ran out. In the v2 run, A Qwen hit the query or time limit in 30 of 47 cases; A Sonnet in none.

**Decision.**
- A forced submission's stop reason is `submitted_at_budget:<limit>` (for example `max_steps`).
- `eval --max-seconds` sets the time limit.
- The 30 cases were re-run with 50 queries and 40 minutes. The default stays 25 queries: Sonnet never needed more,
  and with 50, Qwen ran into the 400k prompt-token limit instead (11 of 30) for a gain within noise (see
  `sop_results.md`).
---

## Known limitations of simulator v0.1.0

- Unfilled orders are lost, not backordered, so a shortage never shows up later as catch-up demand.
- One company-wide component store, not one per plant.
- Planners know the true seasonal shape. Forecast error comes from noise, trend lag, the post-promo
  dip and the causes.
- No-cause companies differ only in noise, so their plausibility metrics vary very little between
  seeds (for example, fill rate 98.8–99.0%).
- The alert always concerns shipments below plan. Causes that mainly show up as excess inventory
  (such as an upward forecast bias) still appear, because shipments fall short of an inflated plan.
  (Phase 4: v2 cases can also alert on orders above plan, ADR-027.)
- Phase 4: the structural drivers' sizes and frequencies are guesses, not calibrated against the business. Total
  error reaches 12-18%, not the 20% the business reports.

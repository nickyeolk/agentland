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

## Known limitations of simulator v0.1.0

- Unfilled orders are lost, not backordered, so a shortage never shows up later as catch-up demand.
- One company-wide component store, not one per plant.
- Planners know the true seasonal shape. Forecast error comes from noise, trend lag, the post-promo
  dip and the causes.
- No-cause companies differ only in noise, so their plausibility metrics vary very little between
  seeds (for example, fill rate 98.8–99.0%).
- The alert always concerns shipments below plan. Causes that mainly show up as excess inventory
  (such as an upward forecast bias) still appear, because shipments fall short of an inflated plan.

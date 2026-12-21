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

## Known limitations of simulator v0.1.0

- Unfilled orders are lost, not backordered, so a shortage never shows up later as catch-up demand.
- One company-wide component store, not one per plant.
- Planners know the true seasonal shape. Forecast error comes from noise, trend lag, the post-promo
  dip and the causes.
- No-cause companies differ only in noise, so their plausibility metrics vary very little between
  seeds (for example, fill rate 98.8–99.0%).
- The alert always concerns shipments below plan. Causes that mainly show up as excess inventory
  (such as an upward forecast bias) still appear, because shipments fall short of an inflated plan.

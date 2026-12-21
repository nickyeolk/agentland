# S&OP investigator: first comparison of pipeline, pipeline with critic, and agent

**Date:** 2026-12-21 · sim 0.1.0 · golden set v1 (42 cases: 17 dev, 17 test, 8 held-out) · each case
run once unless noted. Everything here is in the lab app under **Evaluations**, with a trace for every
case. The decisions behind it are ADR-014 to ADR-025 in [decisions.md](decisions.md).

## The variants

| Variant | Level (exploration doc, 3.1) | What it does |
|---|---|---|
| **P** | 1–2: pipeline | Fixed variance tree: splits the gap into demand and supply, runs 3 or 5 standard analyses, applies hand-written rules. Optional LLM call for the narrative. Rules written on the dev split only, with none for the held-out templates. |
| **P+C** | 3: evaluator-optimizer | P, then an LLM critic reads P's analyses and diagnosis, may ask once for up to two more analyses from the same fixed library, then accepts or revises. |
| **A** | 5: agent | One LLM in a tool loop: writes its own SQL against the observed tables, searches documents, decides when to stop, submits a structured diagnosis. Budget: 25 tool calls, 15 minutes, $0.60. |

Models: **qwen** is the self-hosted Qwen 4 MoE (thinking on, free per call); **sonnet** is Claude
Sonnet 5.5 through OpenRouter.

## Results

<!-- results-table -->
| Variant · model | Accuracy (95% CI) | Dev | Test | Held-out | No-cause cases right | Cost / case | Time / case | Steps | Tokens / case |
|---|---|---|---|---|---|---|---|---|---|
| P · no LLM | 79% (67–90%) | 100% | 94% | 0% | 6 of 6 | $0 | under 1 s | 5 analyses | 0 |
| P · qwen (narrative only) | 79% (67–90%) | 100% | 94% | 0% | 6 of 6 | $0 | 30 s | 5 analyses | 1.5k |
| P+C · qwen | 100% (100–100%) | 100% | 100% | 100% | 6 of 6 | $0 | 6.1 min | 6 analyses | 12k |
| P+C · sonnet | 100% (100–100%) | 100% | 100% | 100% | 6 of 6 | $0.023 | 11 s | 6 analyses | 7k |
| A · qwen | 93% (83–100%) | 88% | 94% | 100% | 3 of 6 | $0 | 6.2 min | 17 tool calls | 79k |
| A · sonnet | 98% (93–100%) | 100% | 94% | 100% | 5 of 6 | $0.078 | 18 s | 9 tool calls | 31k |

"Accuracy" means the top-ranked cause has the right template and entity, or the investigator says "no
cause" on a no-cause case. The agent and Qwen critic rows are each variant's second run, after the
fixes below. In the Qwen critic run, 7 cases hit a server outage and were re-run in place
(`retry-errors`); the run summary lists them.

**Consistency.** Sonnet's agent ran each dev case 3 times: 51 of 51 right (pass@3 and pass^3 both
100%). Across its two full runs, each got one different case wrong (a lost customer ranked second in
the first run; a false alarm on a no-cause case in the second), so its errors are at the margin and
vary from run to run. Qwen was not repeated (about 6 minutes a case).

**Judges.** Sonnet 5.5 and GPT-6.2 Sol (another model family) graded every narrative 1–5. Both agreed
with the programmatic score on every graded case but one (correctness 4 or 5 exactly when the answer
was right). The exception is telling: the Qwen critic named the right cause first but listed a red
herring second at 50% confidence, which the scorer ignores and GPT marked down. That is the kind of
thing judges add; the rest is evidence and calibration, where the two judges differ by up to about a
point. Sonnet did not visibly favour its own agent: GPT gave it 4.8 for
correctness against Sonnet's 4.9, and Sonnet scored its own calibration lower than GPT did.

**Spend.** The whole day's OpenRouter use, including the repeat runs and both judges, was about
$14 of the $50 weekly limit. The local model costs nothing per call.

## What it shows

1. **The fixed pipeline is perfect where it has rules and blind where it doesn't.** It got 33 of
   34 cases from templates it was built for, and 0 of 8 held-out cases. It called a plant-wide labour
   shortage a single line breakdown (right category, wrong cause) and could only say "something in
   delivery" for slow transfers, because its tree has no transit-time analysis. Its one test miss is
   instructive too: an unannounced promotion that coincided with a planned one, which a hand-written
   "ignore planned promotions" rule then suppressed.

2. **A critic on top of the pipeline closes the gap, cheaply.** P+C was right on all 42 with both
   models. With Sonnet it took $0.023 and 11 seconds a case: about a third of the agent's cost and
   two-thirds of its time, and a quarter of its tokens. On the held-out cases the critic revised the
   labour-shortage diagnoses from the line-hours analysis P had already run, and asked for the
   transit-time analysis on the lane cases. On this case set, level 3 matches level 5 for less.

3. **The agent gets there without anyone building the analyses.** Sonnet's agent was 98% and Qwen's
   93%, both 100% on held-out templates, writing their own SQL from a description of the tables. P+C
   only works because its analysis library already covers every template here. Cases whose evidence
   needs an analysis nobody built are what would separate the critic from the agent, and the current
   set has none.

4. **The local model is free but slow, and too quick to name a cause.** Qwen's agent got all 36
   cause cases right but raised a low-confidence cause (35–62%) on 3 of the 6 no-cause cases. It took
   about 6 minutes and 80k tokens a case at 8 in parallel, against Sonnet's 18 seconds.

5. **The case set is now too easy to rank the LLM variants.** Their confidence intervals overlap
   completely. Golden set v1 did its job (it exposed the pipeline's blind spot and every
   infrastructure fault below), but phase 4 needs harder cases before prompt or model changes can be
   measured.

## Agent Ops findings, fixed along the way

Each was found from a trace, a run record or a judge comment, fixed, and covered by a test
(ADR-024 and ADR-025):

| Finding | Effect | Fix |
|---|---|---|
| Cloudflare ended long local-model calls (HTTP 524) | First Qwen agent run lost 3 of 42 cases | Stream responses from the local model; rerun had 0 errors with calls up to 124 s |
| Qwen's critic asked for more analyses without naming any | It then decided without them (2 of 13 cases wrong before the run was stopped) | `requests` required in the critic's schema; one retry that lists the valid names. Rerun: 42 of 42 |
| The local model's server dropped every open connection at once | 7 cases of one run ended in a connection error at the same second | `retry-errors` re-runs only the cases that errored, in place, and records which; errors are reported apart from wrong answers |
| 13 of 42 Sonnet agent diagnoses had an empty narrative | Nothing to read out in the S&OP meeting | Narrative required in the contract and prompt; 0 of 42 empty in the rerun |
| A case with no diagnosis crashed the run summary | Run stuck in "running" | Scorer handles it; `summarise` rebuilds a summary from stored results |
| One-case runs wrote NaN into their summary | Evaluations page returned an error | Fixed in the scorer and the app |
| Tool calls weren't nested under the step that made them | Hard-to-read traces | Fixed in the agent loop and the trace view |
| `all` without document rewrites failed the determinism check | False failure in phase-1 validation | The check rebuilds cases the way they were built (ADR-023) |

## Recommended next steps (phase 4)

1. **Golden set v2, about 100 cases, harder:** two interacting causes (T4); causes whose evidence
   needs an analysis outside P+C's library (a unit-of-measure error, duplicate orders, a carrier
   capacity shortfall); signals near the materiality line; no-cause cases with a real but
   immaterial event; documents carrying a planted prompt injection (T5).
2. **Error analysis on the false alarms**, then a prompt change on the dev split for "is this just
   noise?", measured on test and held-out.
3. **Repeat runs (k=3) for every LLM variant**, and an LLM regression gate with a tolerance.
4. **Judge calibration** on evidence and clarity against a person's labels, and the LiteLLM gateway
   once more models are benchmarked.

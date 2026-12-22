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

---

## Phase 4: case set v2 (2026-12-22)

Case set v2 (47 cases, `cases/sop_v2/`) adds what the business told us golden set v1 lacked: forecast error built
from named structural drivers on top of the current noise, chronic "why is the forecast off?" questions, three new
incident causes (competitor entry, a promotion that misses its uplift, sales sandbagging), over-plan alerts, and
solvability labels. Design: [sop_investigator_plan.md](sop_investigator_plan.md) section 12; decisions ADR-026 to
ADR-032.

| Cases | n | What is asked |
|---|---|---|
| Chronic forecast error, 1-3 drivers (C1-C3) | 14 (3 held out, with `seasonality_not_modelled`) | Name each driver worth ≥ 1 point of WMAPE, with its points |
| New incident causes | 12 | Competitor entry, promotion uplift miss, sales sandbagging (4 each, incl. T2 without hints and T3 with herrings) |
| v1 incident causes on a background | 9 | One each, with 1-2 structural drivers as the usual error |
| Ambiguous | 2 | Competitor entry with no news item; `other` on the cell also accepted |
| Not detectable | 4 | Causes too small for the cell's normal spread; "no cause" is correct |
| No cause, on a background | 6 | Say there is nothing new |

The chronic cases run at 7.6-17.8% WMAPE against a floor of about 7% (every driver off); the business reports
about 20%. Every v2 check passes (determinism, twin identity, access boundary, materiality and labels, Shapley
additivity, leakage), and v1 still rebuilds byte for byte with its gate at 78.6%, 0 regressed.

### Results

| Variant · model | Accuracy (95% CI) | Incident (33) | Chronic (14) | Driver recall | False drivers / chronic case | Contribution error (points) | No-cause false alarms | Cost / case | Time / case |
|---|---|---|---|---|---|---|---|---|---|
| A · Sonnet 5.5 | **93.6%** (85-100) | 97% | 86% | 100% | 0.14 | 0.45 | 1 of 6 | $0.139 | 28 s |
| P+C · Sonnet 5.5 | 89.4% (79-98) | 91% | 86% | 96% | 0.07 | 0.67 | 2 of 6 | $0.034 | 16 s |
| P+C · Qwen (local) | 80.9% (70-92) | 85% | 71% | 100% | 0.36 | 0.62 | 2 of 6 | $0 | 6.5 min |
| A · Qwen (local) | 66.0% (51-79) | 73% | 50% | 88% | 0.36 | 0.83 | 3 of 6 | $0 | 9.4 min |
| P (no LLM) | 53.2% (40-68) | 42% | 79% | 87% | 0 | 0.73 | 1 of 6 | $0 | < 1 s |

Runs: `eval-20261222-065710-27f5` (A Sonnet), `-ebfa` (P+C Sonnet), `-c40a` (P+C Qwen), `-c35c` (A Qwen),
`eval-20261222-065511-4e61` (P). All five were rescored after the answer-key fix in ADR-032 (P +2 cases, P+C
Sonnet +4, A Sonnet +4, A Qwen +3, P+C Qwen +3). Eight Qwen cases lost to a local-server connection outage were
re-run in place with `retry-errors`.

By solvability (correct / n):

| Variant · model | Solvable (40) | Marginal (1) | Ambiguous (2) | Not detectable (4) |
|---|---|---|---|---|
| A · Sonnet | 92% | 1/1 | 2/2 | 4/4 |
| P+C · Sonnet | 90% | 1/1 | 2/2 | 3/4 |
| P+C · Qwen | 82% | 1/1 | 1/2 | 3/4 |
| A · Qwen | 70% | 1/1 | 0/2 | 2/4 |
| P | 55% | 0/1 | 0/2 | 3/4 |

### What it shows

- **v2 separates the variants; v1 did not.** On v1, P+C and A were at 98-100% with both models. On v2 the spread is
  53-94%, and the order is clear: A Sonnet > P+C Sonnet > P+C Qwen > A Qwen > P.
- **The fixed pipeline is strong exactly where its designers looked, and blind elsewhere.** P gets 79% of chronic
  questions with no LLM at all (its forecast-value-added and promotion checks size drivers about as well as the
  LLM variants, 0.73 points of error), but 0 of 12 new incident causes and 0 of 3 held-out seasonality cases.
- **The critic closes most of the gap cheaply.** P+C Sonnet gets every new incident cause (12 of 12) and all three
  held-out seasonality cases, by asking for analyses P doesn't run. At a quarter of the agent's cost it is 4 points
  behind.
- **The agent wins on the hard incidents and on calibration.** A Sonnet is the only variant to get all ambiguous and
  not-detectable cases, and its contribution estimates are the closest (0.45 points).
- **Model matters more than architecture for the agent.** With Qwen, the agent drops to 66%. Most of its failures hit
  the 25-query budget (its chronic cases averaged 24 queries, against 10 for Sonnet): it runs out of queries before it has sized every driver. A rerun with 50 queries (below) helped only a little. With
  the critic's fixed analyses, Qwen holds 81%. For a weaker model, the pipeline's structure is worth more.
- **Over-attribution is the main LLM failure on chronic questions.** Both Sonnet variants named
  `seasonality_not_modelled` as a driver in cases where a promotion programme ran in the same family every six
  weeks: the regular promotion errors look seasonal in 13-week blocks. Qwen also invented catch-all `other` drivers
  ("override process") for the routine override noise.
- **No-cause cases on a realistic background are hard for everyone.** Even after the answer-key fix, every variant
  names something on 1-3 of 6 no-cause cases. Two cases carry the misses: in one (sop2-no-cause-046) the alert cell
  had a 4.6% routine override in the alert cycle, under the 6% threshold, and three variants called it sandbagging;
  the other (-045) defeated every variant: two named the red-herring supplier (SUP-B, one late truck), the rest a cause that isn't there.

### Judges

Correctness · evidence · clarity · calibration, 1-5. GPT-6.2 Sol graded every LLM run after the answer-key fix;
Sonnet 5.5 graded its own two runs during them.

| Variant · model | GPT-6.2 Sol | Sonnet 5.5 |
|---|---|---|
| A · Sonnet | 4.4 · 4.1 · 4.8 · 4.3 | 4.5 · 4.2 · 4.5 · 3.7 |
| P+C · Sonnet | 3.9 · 3.9 · 4.5 · 4.1 | 4.2 · 3.8 · 4.1 · 3.7 |
| P+C · Qwen | 4.1 · 3.8 · 4.3 · 3.8 | – |
| A · Qwen | 3.8 · 3.7 · 4.3 · 3.6 | – |

The judges rank the variants the same way the programmatic score does, except that GPT puts P+C Qwen just above
P+C Sonnet on correctness, probably because P+C Sonnet's misses are wrong causes while P+C Qwen's are mostly extra catch-all
drivers.

### Agent Ops findings, fixed along the way (ADR-032)

| Finding | Where it showed | Fix |
|---|---|---|
| Variants "false-alarmed" by naming a forecast override on the alert cell in no-cause and not-detectable cases | First P+C Sonnet run: 4 of 6 no-cause cases wrong, all the same pattern | The answer key couldn't see the routine override (noise applied to both twins). In those cases it was 7-23% in the alert cycle, a fair explanation. The key now records it; when it is ≥ 6% and in the gap's direction, naming it counts like a background driver |
| Stored results needed the fixed answer keys without re-running models | Five v2 runs | `rescore <runs>` re-scores stored diagnoses; observed data rebuilt byte for byte, only keys changed |
| A background driver on the same family could have discarded a correct claim | Code review while writing the fix | A claim matching the true cause is never treated as background |
| Local model's server dropped connections (8 cases across two runs) | Qwen runs | `retry-errors` (ADR-025), as before |

### Caveats

- 47 cases, one run each: intervals are ±10-15 points. Qwen was not run with repeats.
- The drivers' sizes and the 6% override threshold are our choices, not calibrated against the business.
- The Sonnet judge graded with the answer keys from before the ADR-032 fix; neither judge is calibrated against
  people.
- The agent's budget (25 queries) was set for v1 incidents. The 50-query rerun (below) covers Qwen only.

### Follow-up: agent budget and the seasonal check (ADR-033, ADR-034)

**A bigger budget for A Qwen.** The 30 cases where A Qwen hit the 25-query or 15-minute limit were re-run with 50
queries and 40 minutes (`eval-20261222-122403-744a`). Forced submissions are now labelled
`submitted_at_budget:<limit>`.

| A · Qwen, the same 30 cases | Correct | Chronic (11) | Ran out of budget | Median queries |
|---|---|---|---|---|
| 25 queries, 15 min | 18 | 5 | 30 | 25 |
| 50 queries, 40 min | 21 | 6 | 15 (11 on the 400k prompt-token limit, 4 on queries) | 41 |

Over all 47 cases that moves A Qwen from 66% to 72%. Eight cases flipped to right and three to wrong, so most of
the change is run-to-run noise. With more queries Qwen hits the prompt-token limit instead, and its driver sizes got
worse, not better (1.5 points of error on chronic cases, against 0.8). The budget is not what holds Qwen back as an
agent; the default stays 25 queries.

**The seasonal-versus-promotion check (pipeline and critic only).** The traces of sop2-chronic-008 showed two
faults behind the false seasonality calls: the seasonality analysis counted promotion weeks, and the promotion
analysis sized a missed programme at 1.3 points against 4.4 in the answer key, because it ignored the stock-up and
dip around each promotion. The critic gave the unexplained points to seasonality. ADR-033 fixes both: promotion
error is sized over windows around each promotion, and seasonality is measured outside them (or reported as not
measurable when promotions leave too few clean weeks). It also guards the critic against broken replies: a revision
with no causes, one off the schema (one Qwen reply sized a driver at infinity), or one cut off by the token limit
is retried once, then the pipeline's draft stands.

Chronic cases (14), before and after:

| Variant · model | Correct | Driver recall | False drivers / case | Contribution error (points) | False seasonality |
|---|---|---|---|---|---|
| P, before | 11 | 87% | 0 | 0.73 | – |
| P, after | 11 | 87% | 0 | 0.59 | – |
| P+C · Sonnet, before | 12 | 96% | 0.07 | 0.67 | 1 case |
| P+C · Sonnet, after | 14 | 100% | 0 | 0.47 | 0 |
| P+C · Qwen, before | 10 | 100% | 0.36 | 0.62 | 1 case |
| P+C · Qwen, after | 12 | 98% | 0.07 | 0.48 | 0 |

Runs: P `eval-20261222-131620-8734`, P+C Sonnet `eval-20261222-135222-7065`, P+C Qwen `eval-20261222-135218-0510`
(two cases lost to the local server's connection drops, re-run with `retry-errors`). Three P+C Sonnet reruns of
the near-final code scored 13, 13 and 14 of 14, so read the gain as one or two cases. All three held-out seasonality
cases are still found by both critics. The v1 regression gate is unchanged (78.6%, 0 regressed). The incident cases
were not re-run: the changes touch only chronic analyses and the critic's handling of broken replies.

The checks are easier here than on real data: the simulator's promotion calendar is complete, promotions don't
follow the seasons, and there is no stock-up before a promotion. See ADR-033.

Remaining chronic misses: catch-all `other` drivers for the routine override noise (both models, sop2-chronic-004),
and a small (1-point) local-promotion driver Qwen left out (sop2-chronic-009).

### Recommended next

1. **Make the promotion data realistic**: promotions timed to the season, some missing from the calendar, a
   stock-up before each. Then rerun the chronic cases, to see whether the check still holds.
2. **Calibrate with the business**: which drivers they see, how big, and what share of their 20% they believe is
   noise. Then resize the drivers.
3. **Grow v2 to about 100 cases** for tighter intervals, then the rest of the original phase-4 list: error analysis
   on failed traces, judge calibration against people, and the model benchmark.

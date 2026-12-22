"""The evaluation harness: run a variant over the golden set, trace and score every case (ADR-015, ADR-020).

    run_eval(reg, variant="A", model="qwen", split="dev", k=1)

Each (case, repetition) runs inside one root span, is scored against the answer key, and is written to
the `results` table. The run's aggregate (by tier, split and category, with bootstrap intervals) goes
to the run summary and to `data/sop/reports/eval-<run_id>.json`.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

from sim import SIM_VERSION
from src.llm.openai_compat import ChatClient, load_providers
from src.sop import CASE_SETS, REPORTS_DIR
from src.sop.contract import Diagnosis
from src.sop.investigators.agent import PROMPT_VERSION, investigate_agent
from src.sop.investigators.base import Budget, Investigation, llm, parse_json
from src.sop.investigators.pipeline import investigate_pipeline
from src.sop.registry import Registry
from src.sop.scoring import aggregate, consistency, score
from src.sop.tracing import set_attrs, tracer

VARIANTS = ("P", "P+C", "A")


@dataclass(frozen=True)
class ModelAlias:
    """Lab-level model aliases, so runs name a model the same way whatever the provider (ADR-020)."""
    provider: str | None
    model: str | None = None
    thinking: bool = True


MODELS = {
    "none": ModelAlias(None),
    "qwen": ModelAlias("local", "qwen-local", thinking=True),
    "qwen-fast": ModelAlias("local", "qwen-local", thinking=False),
    "sonnet": ModelAlias("openrouter", "anthropic/claude-sonnet-5.5"),
    "haiku": ModelAlias("openrouter", "anthropic/claude-haiku-5.5"),
    "gpt": ModelAlias("openrouter", "openai/gpt-6.2-sol"),  # a judge from another family (ADR-022)
}
JUDGE_MODEL = "sonnet"
JUDGE_DIMS = ("correctness", "evidence", "clarity", "calibration")


def make_client(alias: str, reg: Registry | None) -> ChatClient | None:
    a = MODELS[alias]
    if a.provider is None:
        return None
    providers = load_providers()
    if a.provider not in providers:
        raise RuntimeError(f"provider {a.provider} is not configured in .env")
    p = providers[a.provider]
    if a.model:
        p.model = a.model
    return ChatClient(p, recorder=reg.record_llm_call if reg else None, timeout=300)


def load_cases(split: str | None = None, tier: str | None = None, ids: list[str] | None = None,
               root: Path | None = None, case_set: str | None = None) -> list[dict]:
    if root is None:
        if case_set is None and ids and all(i.startswith("sop2-") for i in ids):
            case_set = "v2"
        root = CASE_SETS[case_set or "v1"][1] if case_set != "all" else None
    if root is None:  # every set (used to find cases by id)
        return [c for cs in CASE_SETS for c in load_cases(split, tier, ids, case_set=cs)]
    if not root.exists():
        return []
    out = []
    for d in sorted(p for p in root.iterdir() if (p / "internal.sqlite").exists()):
        con = sqlite3.connect(f"file:{(d / 'internal.sqlite').as_posix()}?mode=ro", uri=True)
        m = json.loads(con.execute("SELECT json FROM manifest").fetchone()[0])
        ak = json.loads(con.execute("SELECT json FROM answer_key").fetchone()[0])
        con.close()
        if split and split != "all" and m["split"] not in split.split(","):
            continue
        if tier and m["tier"] not in tier.split(","):
            continue
        if ids and m["case_id"] not in ids:
            continue
        key = ak["causes"][0] if ak["causes"] else None
        kind = ak.get("kind", "incident")
        out.append({"case_id": m["case_id"], "dir": d, "split": m["split"], "tier": m["tier"],
                    "category": ("chronic" if kind == "chronic" else key["category"]) if key else "none",
                    "template": key["template"] if key else "none", "kind": kind,
                    "solvability": ak.get("solvability") or "solvable", "case_set": m.get("case_set", "v1"),
                    "answer_key": ak})
    return out


def investigator(variant: str, alias: str, client: ChatClient | None, budget: dict | None) -> Callable:
    think = MODELS[alias].thinking
    if variant == "P":
        return lambda d, run_id: investigate_pipeline(d, client, run_id=run_id)
    if variant == "P+C":
        if client is None:
            raise ValueError("P+C needs a model")
        return lambda d, run_id: investigate_pipeline(d, client, run_id=run_id, critic=True, thinking=think)
    if variant == "A":
        if client is None:
            raise ValueError("A needs a model")
        # a fresh budget per case: it carries the case's start time
        return lambda d, run_id: investigate_agent(d, client, run_id=run_id, budget=Budget(**(budget or {})),
                                                   thinking=think)
    raise ValueError(variant)


JUDGE_PROMPT = """You grade the written explanation an S&OP root-cause investigator produced. You are given the true
answer (from the simulator) and the investigator's diagnosis. Score 1-5 on each:
- correctness: does the narrative identify the true cause (or correctly say there is none)? For a chronic
  forecast-error question: does it name the true drivers and size them roughly right? Background drivers listed in the
  true answer are the usual error, not the answer; mentioning them is fine. If the true answer is marked
  not_detectable, "within normal variation" is correct; if ambiguous, an accepted alternative is correct.
- evidence: are the claims backed by specific numbers from the data?
- clarity: could a planner act on it in an S&OP meeting?
- calibration: is the stated confidence honest, given whether it is right?
Reply with JSON: {"correctness": n, "evidence": n, "clarity": n, "calibration": n, "comment": "..."}"""


def judge(client: ChatClient, inv: Investigation, case: dict, run_id: str) -> dict | None:
    if inv.diagnosis is None:
        return None
    ak = case["answer_key"]
    fields = ("template", "category", "entity", "start_week", "description", "contribution_pct_points")
    true = {"causes": [{k: c.get(k) for k in fields if c.get(k) is not None} for c in ak["causes"]]}
    if ak.get("kind") == "chronic":
        true |= {"question": "chronic forecast error", "total_error_pct": ak["total_error_pct"],
                 "noise_floor_pct": ak["noise_floor_pct"]}
    else:
        true |= {k: ak[k] for k in ("no_cause", "alert_gap_pct")}
        if ak.get("background"):
            true["background_drivers_not_the_answer"] = ak["background"]
        if ak.get("solvability") in ("ambiguous", "not_detectable"):
            true["solvability"] = ak["solvability"]
            true["accepted_alternatives"] = ak.get("accepted_alternatives")
    payload = {"true_answer": true, "diagnosis": inv.diagnosis.model_dump()}
    r = llm(client, inv, [{"role": "system", "content": JUDGE_PROMPT},
                          {"role": "user", "content": json.dumps(payload, default=str)}],
            purpose="judge", run_id=run_id, max_tokens=800)
    return parse_json(r.content)


def rejudge(reg: Registry, run_id: str, judge_alias: str, workers: int = 6) -> dict:
    """Grade an existing run's diagnoses with another judge, without re-running the investigations.

    Scores are stored per result under `judge_by[<alias>]`; the run summary gets `judges[<alias>]`.
    """
    client = make_client(judge_alias, reg)
    rows = reg.query("SELECT case_id, rep, diagnosis, judge FROM results WHERE run_id=?", (run_id,))
    cases = {c["case_id"]: c for c in load_cases(case_set="all")}

    def one(row):
        if not row["diagnosis"] or row["case_id"] not in cases:
            return None
        inv = Investigation(variant="judge", model=judge_alias,
                            diagnosis=_load_diagnosis(row["diagnosis"]))
        try:
            return row, judge(client, inv, cases[row["case_id"]], run_id)
        except Exception as e:
            return row, {"error": str(e)[:200]}

    out = []
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for res in ex.map(one, rows):
            if res is None:
                continue
            row, j = res
            stored = json.loads(row["judge"]) if row["judge"] else {}
            if stored and "judge_by" not in stored:
                stored = {"judge_by": {JUDGE_MODEL: stored}, **stored}
            stored.setdefault("judge_by", {})[judge_alias] = j
            with reg._con() as con:
                con.execute("UPDATE results SET judge=? WHERE run_id=? AND case_id=? AND rep=?",
                            (json.dumps(stored), run_id, row["case_id"], row["rep"]))
            if isinstance(j, dict) and "correctness" in j:
                out.append(j)
    avg = {d: round(sum(j[d] for j in out) / len(out), 2) for d in JUDGE_DIMS} if out else {}
    with reg._con() as con:
        summary = json.loads(con.execute("SELECT summary FROM runs WHERE run_id=?", (run_id,)).fetchone()[0] or "{}")
        summary.setdefault("judges", {})
        if "judge" in summary:
            summary["judges"].setdefault(JUDGE_MODEL, summary["judge"])
        summary["judges"][judge_alias] = avg
        con.execute("UPDATE runs SET summary=? WHERE run_id=?", (json.dumps(summary, default=str), run_id))
    return {"run_id": run_id, "judge": judge_alias, "graded": len(out), "scores": avg}


def run_one(reg: Registry, run_id: str, variant: str, alias: str, fn: Callable, case: dict, rep: int,
            judge_client: ChatClient | None) -> dict:
    with tracer().start_as_current_span("investigate") as span:
        set_attrs(span, **{"case.id": case["case_id"], "case.split": case["split"], "case.tier": case["tier"],
                           "eval.run_id": run_id, "eval.rep": rep, "investigator.variant": variant,
                           "investigator.model": alias, "investigator.prompt_version": PROMPT_VERSION,
                           "sim.version": SIM_VERSION})
        inv: Investigation = fn(case["dir"], run_id)
        sc = score(inv.diagnosis, case["answer_key"], case["dir"], inv.queries)
        cost_before_judge = inv.usage.cost_usd
        j = None
        if judge_client is not None:
            try:
                j = judge(judge_client, inv, case, run_id)
            except Exception as e:
                j = {"error": str(e)[:200]}
        set_attrs(span, **{"result.correct": sc["correct"], "result.partial": sc["partial"],
                           "result.stop_reason": inv.stop_reason, "result.error": inv.error,
                           "result.diagnosis": inv.diagnosis.model_dump_json() if inv.diagnosis else None})
    row = {
        "run_id": run_id, "case_id": case["case_id"], "rep": rep, "variant": variant, "model": alias,
        "split": case["split"], "tier": case["tier"], "category": case["category"], "template": case["template"],
        "kind": case.get("kind", "incident"), "solvability": case.get("solvability", "solvable"),
        "trace_id": inv.trace_id, "correct": int(sc["correct"]), "partial": sc["partial"], "score": sc,
        "diagnosis": inv.diagnosis.model_dump() if inv.diagnosis else None, "steps": inv.steps,
        "llm_calls": inv.usage.llm_calls, "prompt_tokens": inv.usage.prompt_tokens,
        "completion_tokens": inv.usage.completion_tokens, "reasoning_tokens": inv.usage.reasoning_tokens,
        "cost_usd": round(cost_before_judge, 6), "latency_s": round(inv.latency_s, 2),
        "stop_reason": inv.stop_reason, "error": inv.error, "judge": j,
    }
    reg.record_result(row)
    return row


def run_eval(reg: Registry, *, variant: str, model: str = "none", split: str | None = None, tier: str | None = None,
             ids: list[str] | None = None, k: int = 1, workers: int = 6, budget: dict | None = None,
             with_judge: bool = False, label: str | None = None, progress: Callable[[str], None] = print,
             case_set: str = "v1") -> dict:
    cases = load_cases(split, tier, ids, case_set=case_set)
    if not cases:
        raise ValueError("no cases match; build them first (python -m src.sop.cli all)")
    run_id = reg.start_run("eval", {"variant": variant, "model": model, "case_set": case_set, "split": split,
                                    "tier": tier, "k": k,
                                    "cases": len(cases), "prompt_version": PROMPT_VERSION, "label": label,
                                    "budget": budget, "judge": with_judge})
    client = make_client(model, reg)
    judge_client = make_client(JUDGE_MODEL, reg) if with_judge else None
    fn = investigator(variant, model, client, budget)
    rows = []
    jobs = [(c, rep) for rep in range(k) for c in cases]
    try:
        with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
            futs = {ex.submit(run_one, reg, run_id, variant, model, fn, c, rep, judge_client): (c, rep)
                    for c, rep in jobs}
            for f in as_completed(futs):
                c, rep = futs[f]
                try:
                    row = f.result()
                except Exception as e:  # a harness failure, not an investigator failure
                    progress(f"  {c['case_id']} rep {rep}: harness error {e}")
                    continue
                rows.append(row)
                progress(f"  {row['case_id']:34s} rep {rep} {'OK ' if row['correct'] else 'XX '} "
                         f"{row['stop_reason'] or ''} steps={row['steps']} ${row['cost_usd']:.4f} "
                         f"{row['latency_s']:.0f}s [{len(rows)}/{len(jobs)}]")
    except KeyboardInterrupt:
        reg.finish_run(run_id, "interrupted", {"done": len(rows)})
        raise
    return finalise(reg, run_id, rows, variant, model, with_judge)


def finalise(reg: Registry, run_id: str, rows: list[dict], variant: str, model: str, with_judge: bool) -> dict:
    """Aggregate a run's results into its summary and report file."""
    summary = aggregate(rows)
    summary["consistency"] = consistency(rows)
    summary["variant"], summary["model"], summary["run_id"] = variant, model, run_id
    if with_judge:
        js = [r["judge"] for r in rows if isinstance(r.get("judge"), dict) and "correctness" in r["judge"]]
        if js:
            summary["judge"] = {d: round(sum(j[d] for j in js) / len(js), 2) for d in JUDGE_DIMS}
    reg.finish_run(run_id, "ok", summary)
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    (REPORTS_DIR / f"eval-{run_id}.json").write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
    return summary


def retry_errors(reg: Registry, run_id: str, workers: int = 6, progress: Callable[[str], None] = print) -> dict:
    """Re-run, in place, the cases of a run that ended in an error (an outage, a timeout), not wrong answers.

    The retried case ids are recorded in the run summary, so the report says what was re-run.
    """
    params = json.loads(reg.query("SELECT params FROM runs WHERE run_id=?", (run_id,))[0]["params"])
    failed = reg.query("SELECT case_id, rep FROM results WHERE run_id=? AND error IS NOT NULL", (run_id,))
    if failed:
        cases = {c["case_id"]: c for c in load_cases(ids=[f["case_id"] for f in failed], case_set="all")}
        variant, alias = params["variant"], params["model"]
        client = make_client(alias, reg)
        judge_client = make_client(JUDGE_MODEL, reg) if params.get("judge") else None
        fn = investigator(variant, alias, client, params.get("budget"))
        with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
            futs = [ex.submit(run_one, reg, run_id, variant, alias, fn, cases[f["case_id"]], f["rep"], judge_client)
                    for f in failed if f["case_id"] in cases]
            for fut in as_completed(futs):
                row = fut.result()
                progress(f"  retried {row['case_id']}: {'OK' if row['correct'] else 'XX'} {row['stop_reason']}")
    summary = refinalise(reg, run_id)
    summary.setdefault("retried_after_error", [])
    summary["retried_after_error"] = sorted({*summary["retried_after_error"], *(f["case_id"] for f in failed)})
    with reg._con() as con:
        con.execute("UPDATE runs SET summary=? WHERE run_id=?", (json.dumps(summary, default=str), run_id))
    return summary


def refinalise(reg: Registry, run_id: str) -> dict:
    """Rebuild a run's summary from its stored results (after a crash, or a scorer change)."""
    params = json.loads(reg.query("SELECT params FROM runs WHERE run_id=?", (run_id,))[0]["params"])
    rows = results_for(reg, run_id)
    for r in rows:
        r["judge"] = json.loads(r["judge"]) if r.get("judge") else None
        if isinstance(r["judge"], dict) and "judge_by" in r["judge"]:
            r["judge"] = r["judge"]["judge_by"].get(JUDGE_MODEL)
    old = json.loads(reg.query("SELECT summary FROM runs WHERE run_id=?", (run_id,))[0]["summary"] or "{}")
    summary = finalise(reg, run_id, rows, params["variant"], params["model"], bool(params.get("judge")))
    for keep in ("retried_after_error", "judges", "rescored"):
        if keep in old:
            summary[keep] = old[keep]
    with reg._con() as con:
        con.execute("UPDATE runs SET summary=? WHERE run_id=?", (json.dumps(summary, default=str), run_id))
    return summary


def rescore(reg: Registry, run_id: str) -> dict:
    """Re-score a run's stored diagnoses against the current answer keys (after an answer-key fix), without
    re-running any investigation. Trajectory metrics need the run's queries, so they are kept from the original
    scoring; everything the answer key decides is recomputed. The run summary is rebuilt and records the rescore."""
    rows = reg.query("SELECT case_id, rep, diagnosis, score FROM results WHERE run_id=?", (run_id,))
    cases = {c["case_id"]: c for c in load_cases(ids=sorted({r["case_id"] for r in rows}), case_set="all")}
    changed = []
    with reg._con() as con:
        for r in rows:
            case = cases.get(r["case_id"])
            if case is None:
                continue
            old = json.loads(r["score"] or "{}")
            diag = _load_diagnosis(r["diagnosis"]) if r["diagnosis"] else None
            new = {**old, **score(diag, case["answer_key"], case["dir"])}
            if bool(new["correct"]) != bool(old.get("correct")):
                changed.append({"case_id": r["case_id"], "rep": r["rep"], "now_correct": bool(new["correct"])})
            con.execute("UPDATE results SET score=?, correct=?, partial=? WHERE run_id=? AND case_id=? AND rep=?",
                        (json.dumps(new, default=str), int(new["correct"]), new["partial"], run_id, r["case_id"],
                         r["rep"]))
    summary = refinalise(reg, run_id)
    summary["rescored"] = {"changed": changed}
    with reg._con() as con:
        con.execute("UPDATE runs SET summary=? WHERE run_id=?", (json.dumps(summary, default=str), run_id))
    return summary


def gate_compare(baseline: dict[str, bool], now: dict[str, bool]) -> dict:
    """Case-by-case comparison for the regression gate: any case that was right and is now wrong fails it."""
    return {
        "regressed": sorted(c for c, ok in baseline.items() if ok and not now.get(c, False)),
        "fixed": sorted(c for c, ok in now.items() if ok and not baseline.get(c, False)),
        "missing": sorted(set(baseline) - set(now)),
    }


def results_for(reg: Registry, run_id: str) -> list[dict]:
    rows = reg.query("SELECT * FROM results WHERE run_id=?", (run_id,))
    for r in rows:
        r["score"] = json.loads(r["score"]) if r["score"] else {}
    return rows


def diagnosis_of(row: dict) -> Diagnosis | None:
    return Diagnosis.model_validate(json.loads(row["diagnosis"])) if row.get("diagnosis") else None


def _load_diagnosis(text: str) -> Diagnosis:
    """Stored diagnoses from before a contract change may not validate any more; keep them readable."""
    data = json.loads(text)
    try:
        return Diagnosis.model_validate(data)
    except Exception:
        data["narrative"] = data.get("narrative") or ""
        return Diagnosis.model_validate({**data, "narrative": data["narrative"].ljust(40)})

"""Command line for the S&OP lab.

    python -m src.sop.cli generate      # write validated case manifests to cases/sop/
    python -m src.sop.cli build         # build every case's data into data/sop/cases/
    python -m src.sop.cli build --rewrite-docs 20   # also let the local LLM rewrite up to 20 documents
    python -m src.sop.cli check         # run the phase-1 validation checks
    python -m src.sop.cli llm-probe     # test chat, tool calling and structured output on each provider
    python -m src.sop.cli all           # generate + build + check
    python -m src.sop.cli serve         # lab web app on http://127.0.0.1:8100

Phases 2 and 3 (evaluation):
    python -m src.sop.cli eval --variant P                       # fixed variance tree, no LLM
    python -m src.sop.cli eval --variant A --model qwen --split dev --k 3
    python -m src.sop.cli eval --variant P+C --model sonnet --judge
    python -m src.sop.cli gate          # CI regression gate: P on every case against evals/sop/gate_baseline.json
    python -m src.sop.cli gate --update # accept the current results as the new baseline

Phase 4 (case set v2: chronic forecast error, incidents on a realistic background; see plan section 12):
    python -m src.sop.cli generate --set v2
    python -m src.sop.cli build --set v2
    python -m src.sop.cli check --set v2
    python -m src.sop.cli eval --set v2 --variant A --model sonnet
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from sim.cases import Manifest, build_case, generate_manifests
from src.sop import CASE_SETS, DATA_DIR
from src.sop.registry import Registry


def _manifests(case_set: str = "v1") -> list[Manifest]:
    paths = sorted(CASE_SETS[case_set][0].glob("*.json"))
    if not paths:
        sys.exit(f"no manifests: run `python -m src.sop.cli generate --set {case_set}` first")
    return [Manifest.load(p) for p in paths]


def cmd_generate(reg: Registry, args) -> None:
    manifest_dir = CASE_SETS[args.set][0]
    run = reg.start_run("generate", {"per_template": args.per_template, "no_cause": args.no_cause, "set": args.set})
    for old in manifest_dir.glob("*.json"):
        old.unlink()
    t = time.perf_counter()
    if args.set == "v2":
        from sim.cases_v2 import generate_v2_manifests

        ms = generate_v2_manifests(manifest_dir)
    else:
        ms = generate_manifests(manifest_dir, per_template=args.per_template, no_cause=args.no_cause)
    summary = {"manifests": len(ms), "seconds": round(time.perf_counter() - t, 1)}
    reg.finish_run(run, "ok", summary)
    print(f"generated {len(ms)} manifests in {summary['seconds']}s -> {manifest_dir}")


def cmd_build(reg: Registry, args) -> None:
    rewriter = None
    run = reg.start_run("build", {"rewrite_docs": args.rewrite_docs, "set": args.set})
    if args.rewrite_docs:
        from src.llm.openai_compat import ChatClient, load_providers
        from src.sop.docs_llm import DocumentRewriter

        provider = load_providers()[args.provider]
        client = ChatClient(provider, recorder=reg.record_llm_call)
        rewriter = DocumentRewriter(client, DATA_DIR / "doc_cache", run_id=run, limit=args.rewrite_docs)
    t = time.perf_counter()
    n = 0
    for m in _manifests(args.set):
        s = build_case(m, CASE_SETS[args.set][1], rewrite_documents=rewriter)
        reg.record_case(run, s)
        n += 1
        print(f"  {s['case_id']:32s} {s['tier']}  alert {s['alert']['region']}/{s['alert']['family']} "
              f"{s['alert']['gap_pct']:+.1f}%  {s['seconds']}s")
    summary = {"cases": n, "seconds": round(time.perf_counter() - t, 1)}
    if rewriter:
        summary["document_rewrites"] = rewriter.stats
    reg.finish_run(run, "ok", summary)
    print(f"built {n} cases in {summary['seconds']}s" + (f"; rewrites {rewriter.stats}" if rewriter else ""))


def cmd_check(reg: Registry, args) -> int:
    from src.llm.openai_compat import LOCAL_MODEL
    from src.sop.checks import run_all, run_v2
    from src.sop.docs_llm import DocumentRewriter

    run = reg.start_run("check", {"set": args.set})
    if args.set == "v2":
        results = run_v2(reg, run, _manifests("v2"))
        failed = [r["name"] for r in results if r["status"] == "fail"]
        for r in results:
            print(f"  [{r['status'].upper():4s}] {r['name']}: {r['summary']}")
        reg.finish_run(run, "failed" if failed else "ok",
                       {"pass": sum(r["status"] == "pass" for r in results),
                        "warn": sum(r["status"] == "warn" for r in results), "fail": len(failed)})
        return 1 if failed else 0
    cache = DATA_DIR / "doc_cache"
    # rebuild the way the cases were last built: with the cached rewrites only if that build used them
    built_with_rewrites = reg.query("SELECT MAX(documents_rewritten) AS r FROM cases")[0]["r"]
    rewriter = DocumentRewriter(None, cache, model=LOCAL_MODEL) if built_with_rewrites and cache.exists() else None
    results = run_all(reg, run, _manifests(), rewriter=rewriter)
    failed = [r["name"] for r in results if r["status"] == "fail"]
    for r in results:
        print(f"  [{r['status'].upper():4s}] {r['name']}: {r['summary']}")
    reg.finish_run(run, "failed" if failed else "ok",
                   {"pass": sum(r["status"] == "pass" for r in results),
                    "warn": sum(r["status"] == "warn" for r in results), "fail": len(failed)})
    return 1 if failed else 0


def cmd_llm_probe(reg: Registry, args) -> int:
    from src.llm.openai_compat import ChatClient, load_providers

    run = reg.start_run("llm_probe")
    tools = [{"type": "function", "function": {
        "name": "query_observed", "description": "Run a read-only SQL query over the company's tables.",
        "parameters": {"type": "object", "properties": {"sql": {"type": "string"}}, "required": ["sql"]}}}]
    schema = {"type": "json_schema", "json_schema": {"name": "cause", "strict": True, "schema": {
        "type": "object", "additionalProperties": False, "required": ["category", "entity"],
        "properties": {"category": {"type": "string", "enum": ["demand", "source", "make", "deliver", "data"]},
                       "entity": {"type": "string"}}}}}
    failures = 0
    for name, provider in load_providers().items():
        client = ChatClient(provider, recorder=reg.record_llm_call)
        probes = {
            "chat": lambda client=client: client.chat([{"role": "user", "content": "Reply with the single word: ready"}],
                                        purpose="probe:chat", run_id=run, max_tokens=400),
            "tool_calling": lambda client=client: client.chat(
                [{"role": "user", "content": "How many sales orders are there? Use the tool."}],
                purpose="probe:tool_calling", run_id=run, tools=tools, max_tokens=800),
            "structured_output": lambda client=client: client.chat(
                [{"role": "user", "content": "Supplier SUP-B delivered component C02 three weeks late. Classify the "
                  "cause category and name the entity."}],
                purpose="probe:structured_output", run_id=run, response_format=schema, max_tokens=800),
        }
        for cap, fn in probes.items():
            try:
                r = fn()
                if cap == "tool_calling":
                    ok = bool(r.tool_calls)
                elif cap == "structured_output":
                    parsed = json.loads(r.content or "{}")
                    ok = parsed.get("category") == "source" and "SUP-B" in parsed.get("entity", "")
                else:
                    ok = bool(r.content)
                detail = {"model": r.model, "latency_s": round(r.latency_s, 2), "prompt_tokens": r.prompt_tokens,
                          "completion_tokens": r.completion_tokens, "cost_usd": r.cost_usd,
                          "output": (r.content or json.dumps(r.tool_calls))[:300]}
            except Exception as e:
                ok, detail = False, {"error": f"{type(e).__name__}: {str(e)[:300]}"}
            failures += not ok
            reg.record_check(run, f"llm:{name}:{cap}", "pass" if ok else "warn",
                             f"{provider.model}: {cap} {'works' if ok else 'did not behave as expected'}", detail)
            print(f"  [{'PASS' if ok else 'WARN'}] {name} ({provider.model}) {cap}: {detail}")
    reg.finish_run(run, "ok" if not failures else "warn", {"not_as_expected": failures})
    return 0


def cmd_eval(reg: Registry, args) -> int:
    from src.sop.evaluate import run_eval

    budget = {"max_steps": args.max_steps, "max_cost_usd": args.max_cost, "max_seconds": args.max_seconds}
    print(f"eval: set={args.set} variant={args.variant} model={args.model} split={args.split or 'all'} k={args.k}")
    s = run_eval(reg, variant=args.variant, model=args.model, split=args.split, tier=args.tier,
                 ids=args.ids.split(",") if args.ids else None, k=args.k, workers=args.workers, budget=budget,
                 with_judge=args.judge, label=args.label, case_set=args.set)
    o = s["overall"]
    print(f"run {s['run_id']}: accuracy {o['accuracy']:.1%} {o['accuracy_ci']} partial {o['partial']:.2f} "
          f"cost/case ${o['cost_per_case']:.4f} latency {o['latency_s']}s steps {o['steps']}")
    for sp, v in s["by_split"].items():
        print(f"  {sp:9s} n={v['n']:3d} accuracy {v['accuracy']:.1%}")
    if s.get("consistency"):
        print(f"  consistency: {s['consistency']}")
    return 0


GATE_BASELINE = Path(__file__).resolve().parents[2] / "evals" / "sop" / "gate_baseline.json"


def cmd_gate(reg: Registry, args) -> int:
    """Deterministic regression gate (E2): variant P without an LLM, every case, compared case by case."""
    from src.sop.evaluate import gate_compare, results_for, run_eval

    s = run_eval(reg, variant="P", model="none", workers=4, label="gate", progress=lambda m: None)
    now = {r["case_id"]: bool(r["correct"]) for r in results_for(reg, s["run_id"])}
    if args.update or not GATE_BASELINE.exists():
        GATE_BASELINE.parent.mkdir(parents=True, exist_ok=True)
        GATE_BASELINE.write_text(json.dumps({"variant": "P", "accuracy": s["overall"]["accuracy"],
                                             "cases": dict(sorted(now.items()))}, indent=2) + "\n", encoding="utf-8")
        print(f"gate baseline written: accuracy {s['overall']['accuracy']:.1%} on {len(now)} cases")
        return 0
    base = json.loads(GATE_BASELINE.read_text(encoding="utf-8"))
    cmp = gate_compare(base["cases"], now)
    regressed, fixed, missing = cmp["regressed"], cmp["fixed"], cmp["missing"]
    reg.record_check(s["run_id"], "regression_gate", "FAIL" if regressed or missing else "PASS",
                     f"{len(regressed)} regressed, {len(fixed)} newly correct, {len(missing)} missing",
                     {"regressed": regressed, "fixed": fixed, "missing": missing})
    print(f"gate: accuracy {s['overall']['accuracy']:.1%} (baseline {base['accuracy']:.1%}); "
          f"{len(regressed)} regressed, {len(fixed)} newly correct, {len(missing)} missing")
    for c in regressed:
        print(f"  REGRESSED {c}")
    return 1 if regressed or missing else 0


def cmd_rejudge(reg: Registry, args) -> int:
    from src.sop.evaluate import rejudge

    for run_id in args.run_ids.split(","):
        r = rejudge(reg, run_id, args.judge_model)
        print(f"{r['run_id']}: {r['graded']} graded by {r['judge']}: {r['scores']}")
    return 0


def cmd_summarise(reg: Registry, args) -> int:
    from src.sop.evaluate import refinalise

    for run_id in args.run_ids.split(","):
        o = refinalise(reg, run_id)["overall"]
        print(f"{run_id}: n={o['n']} accuracy {o['accuracy']:.1%} errors {o['errors']}")
    return 0


def cmd_rescore(reg: Registry, args) -> int:
    from src.sop.evaluate import rescore

    for run_id in args.run_ids.split(","):
        s = rescore(reg, run_id)
        print(f"{run_id}: accuracy {s['overall']['accuracy']:.1%}; {len(s['rescored']['changed'])} cases changed")
    return 0


def cmd_retry_errors(reg: Registry, args) -> int:
    from src.sop.evaluate import retry_errors

    s = retry_errors(reg, args.run_id, workers=args.workers)
    o = s["overall"]
    print(f"{args.run_id}: retried {len(s['retried_after_error'])} cases; accuracy now {o['accuracy']:.1%}, "
          f"errors {o['errors']}")
    return 0


def cmd_serve(reg: Registry, args) -> None:
    import uvicorn

    uvicorn.run("src.sop.web.app:app", host="127.0.0.1", port=args.port, reload=False)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m src.sop.cli")
    sub = p.add_subparsers(dest="cmd", required=True)
    def with_set(sp):
        sp.add_argument("--set", default="v1", choices=sorted(CASE_SETS), help="case set (v1 frozen golden set, v2)")
        return sp

    g = with_set(sub.add_parser("generate"))
    g.add_argument("--per-template", type=int, default=4)
    g.add_argument("--no-cause", type=int, default=6)
    b = with_set(sub.add_parser("build"))
    b.add_argument("--rewrite-docs", type=int, default=0, help="max new LLM document rewrites (0 = off)")
    b.add_argument("--provider", default="local")
    with_set(sub.add_parser("check"))
    sub.add_parser("llm-probe")
    a = with_set(sub.add_parser("all"))
    a.add_argument("--per-template", type=int, default=4)
    a.add_argument("--no-cause", type=int, default=6)
    a.add_argument("--rewrite-docs", type=int, default=0)
    a.add_argument("--provider", default="local")
    e = with_set(sub.add_parser("eval"))
    e.add_argument("--variant", choices=["P", "P+C", "A"], required=True)
    e.add_argument("--model", default="none", help="none | qwen | qwen-fast | sonnet | haiku")
    e.add_argument("--split", help="dev, test, held_out or a comma list (default: all)")
    e.add_argument("--tier")
    e.add_argument("--ids", help="comma-separated case ids")
    e.add_argument("--k", type=int, default=1, help="repetitions per case (consistency)")
    e.add_argument("--workers", type=int, default=6)
    e.add_argument("--max-steps", type=int, default=25)
    e.add_argument("--max-cost", type=float, default=0.60, help="USD per case")
    e.add_argument("--max-seconds", type=float, default=900.0, help="wall-clock seconds per case")
    e.add_argument("--judge", action="store_true", help="grade narratives with the LLM judge")
    e.add_argument("--label")
    rj = sub.add_parser("rejudge", help="grade existing eval runs with another judge model")
    rj.add_argument("run_ids", help="comma-separated eval run ids")
    rj.add_argument("--judge-model", default="gpt")
    sm = sub.add_parser("summarise", help="rebuild eval run summaries from stored results")
    sm.add_argument("run_ids", help="comma-separated eval run ids")
    rs = sub.add_parser("rescore", help="re-score stored diagnoses against the current answer keys (no model calls)")
    rs.add_argument("run_ids", help="comma-separated eval run ids")
    rt = sub.add_parser("retry-errors", help="re-run, in place, the cases of a run that ended in an error")
    rt.add_argument("run_id")
    rt.add_argument("--workers", type=int, default=6)
    gt = sub.add_parser("gate")
    gt.add_argument("--update", action="store_true")
    s = sub.add_parser("serve")
    s.add_argument("--port", type=int, default=8100)
    args = p.parse_args(argv)

    reg = Registry()
    if args.cmd == "generate":
        cmd_generate(reg, args)
    elif args.cmd == "build":
        cmd_build(reg, args)
    elif args.cmd == "check":
        return cmd_check(reg, args)
    elif args.cmd == "llm-probe":
        return cmd_llm_probe(reg, args)
    elif args.cmd == "all":
        cmd_generate(reg, args)
        cmd_build(reg, args)
        return cmd_check(reg, args)
    elif args.cmd == "eval":
        return cmd_eval(reg, args)
    elif args.cmd == "rejudge":
        return cmd_rejudge(reg, args)
    elif args.cmd == "summarise":
        return cmd_summarise(reg, args)
    elif args.cmd == "rescore":
        return cmd_rescore(reg, args)
    elif args.cmd == "retry-errors":
        return cmd_retry_errors(reg, args)
    elif args.cmd == "gate":
        return cmd_gate(reg, args)
    elif args.cmd == "serve":
        cmd_serve(reg, args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

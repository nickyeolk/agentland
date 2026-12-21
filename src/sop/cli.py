"""Command line for the S&OP lab.

    python -m src.sop.cli generate      # write validated case manifests to cases/sop/
    python -m src.sop.cli build         # build every case's data into data/sop/cases/
    python -m src.sop.cli build --rewrite-docs 20   # also let the local LLM rewrite up to 20 documents
    python -m src.sop.cli check         # run the phase-1 validation checks
    python -m src.sop.cli llm-probe     # test chat, tool calling and structured output on each provider
    python -m src.sop.cli all           # generate + build + check
    python -m src.sop.cli serve         # lab web app on http://127.0.0.1:8100
"""

from __future__ import annotations

import argparse
import json
import sys
import time

from sim.cases import Manifest, build_case, generate_manifests
from src.sop import CASES_DATA_DIR, DATA_DIR, MANIFEST_DIR
from src.sop.registry import Registry


def _manifests() -> list[Manifest]:
    paths = sorted(MANIFEST_DIR.glob("*.json"))
    if not paths:
        sys.exit("no manifests: run `python -m src.sop.cli generate` first")
    return [Manifest.load(p) for p in paths]


def cmd_generate(reg: Registry, args) -> None:
    run = reg.start_run("generate", {"per_template": args.per_template, "no_cause": args.no_cause})
    for old in MANIFEST_DIR.glob("*.json"):
        old.unlink()
    t = time.perf_counter()
    ms = generate_manifests(MANIFEST_DIR, per_template=args.per_template, no_cause=args.no_cause)
    summary = {"manifests": len(ms), "seconds": round(time.perf_counter() - t, 1)}
    reg.finish_run(run, "ok", summary)
    print(f"generated {len(ms)} manifests in {summary['seconds']}s -> {MANIFEST_DIR}")


def cmd_build(reg: Registry, args) -> None:
    rewriter = None
    run = reg.start_run("build", {"rewrite_docs": args.rewrite_docs})
    if args.rewrite_docs:
        from src.llm.openai_compat import ChatClient, load_providers
        from src.sop.docs_llm import DocumentRewriter

        provider = load_providers()[args.provider]
        client = ChatClient(provider, recorder=reg.record_llm_call)
        rewriter = DocumentRewriter(client, DATA_DIR / "doc_cache", run_id=run, limit=args.rewrite_docs)
    t = time.perf_counter()
    n = 0
    for m in _manifests():
        s = build_case(m, CASES_DATA_DIR, rewrite_documents=rewriter)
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
    from src.sop.checks import run_all
    from src.sop.docs_llm import DocumentRewriter

    run = reg.start_run("check")
    cache = DATA_DIR / "doc_cache"
    rewriter = DocumentRewriter(None, cache, model=LOCAL_MODEL) if cache.exists() else None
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


def cmd_serve(reg: Registry, args) -> None:
    import uvicorn

    uvicorn.run("src.sop.web.app:app", host="127.0.0.1", port=args.port, reload=False)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m src.sop.cli")
    sub = p.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("generate")
    g.add_argument("--per-template", type=int, default=4)
    g.add_argument("--no-cause", type=int, default=6)
    b = sub.add_parser("build")
    b.add_argument("--rewrite-docs", type=int, default=0, help="max new LLM document rewrites (0 = off)")
    b.add_argument("--provider", default="local")
    sub.add_parser("check")
    sub.add_parser("llm-probe")
    a = sub.add_parser("all")
    a.add_argument("--per-template", type=int, default=4)
    a.add_argument("--no-cause", type=int, default=6)
    a.add_argument("--rewrite-docs", type=int, default=0)
    a.add_argument("--provider", default="local")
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
    elif args.cmd == "serve":
        cmd_serve(reg, args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

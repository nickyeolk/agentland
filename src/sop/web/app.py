"""Lab web app: explore the simulated company, the cases and the Agent Ops records.

Run with `python -m src.sop.cli serve` and open http://127.0.0.1:8100.

The app is a privileged view: it reads each case's internal answer key so a person can review it.
The investigator's own view is only the `/query` endpoint, which goes through the same read-only
`ObservedDB` tool the agent will use.
"""

from __future__ import annotations

import json
import sqlite3
import statistics
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

from sim import SIM_VERSION
from sim.cases import HELD_OUT_TEMPLATES, INACTIVE_TEMPLATES
from sim.templates import TEMPLATES
from src.sop import CASE_SETS, MANIFEST_DIR, REPORTS_DIR
from src.sop.registry import Registry, git_commit
from src.sop.tools import AccessDenied, ObservedDB

STATIC = Path(__file__).parent / "static"
app = FastAPI(title="S&OP investigator lab", docs_url="/api/docs")
reg = Registry()

PHASES = [
    {"phase": 0, "name": "Foundations", "status": "partial",
     "note": "LiteLLM gateway, approvals and DeepEval on the support domain. The lab traces with OpenTelemetry into "
             "its own store; Langfuse or MLflow would be an exporter change."},
    {"phase": 1, "name": "Simulator", "status": "done",
     "note": "Simulated company, 9 active cause templates, twin runs, observation layer, case set, validation checks."},
    {"phase": 2, "name": "Baseline and golden set", "status": "done",
     "note": "Output contract, scoring harness, pipeline variant P, OpenTelemetry traces, CI regression gate."},
    {"phase": 3, "name": "Agent", "status": "done",
     "note": "Tool-loop agent A and pipeline-with-critic P+C on Qwen and Sonnet; trajectory metrics, budgets, "
             "consistency runs, leaderboard."},
    {"phase": 4, "name": "Realistic error", "status": "done",
     "note": "Case set v2: structural forecast-error drivers on top of the current noise, chronic forecast-error "
             "questions with Shapley-attributed answer keys, three new incident causes, over-plan alerts, "
             "solvability labels. Still to do: error analysis, judge calibration, model benchmark."},
    {"phase": 5, "name": "Remediation", "status": "planned", "note": "Action menu, approvals, next-cycle scoring."},
    {"phase": 6, "name": "Operate", "status": "planned", "note": "Simulator as live traffic: online evals, drift, canary."},
    {"phase": 7, "name": "Extend", "status": "planned", "note": "Closed loop over cycles; close and FP&A cases."},
]


def _case_dir(case_id: str) -> Path:
    for _, root in CASE_SETS.values():
        d = root / case_id
        if d.is_dir() and d.parent == root:
            return d
    raise HTTPException(404, "unknown case")


def _set_of(case_id: str) -> str:
    return "v2" if case_id.startswith("sop2-") else "v1"


def _internal(case_id: str, table: str):
    con = sqlite3.connect(f"file:{(_case_dir(case_id) / 'internal.sqlite').as_posix()}?mode=ro", uri=True)
    try:
        return json.loads(con.execute(f"SELECT json FROM {table}").fetchone()[0])
    finally:
        con.close()


def _latest_check_run() -> str | None:
    rows = reg.query("SELECT run_id FROM runs WHERE kind='check' AND finished_at IS NOT NULL "
                     "ORDER BY started_at DESC LIMIT 1")
    return rows[0]["run_id"] if rows else None


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/api/overview")
def overview():
    cases = reg.query("SELECT tier, split, templates FROM cases")
    by = lambda key: {k: sum(1 for c in cases if c[key] == k) for k in sorted({c[key] for c in cases})}  # noqa: E731
    by_template: dict[str, int] = {}
    for c in cases:
        for t in json.loads(c["templates"]) or ["no_cause"]:
            by_template[t] = by_template.get(t, 0) + 1
    run = _latest_check_run()
    checks = reg.query("SELECT name, status, summary, at FROM checks WHERE run_id=? ORDER BY rowid", (run,)) if run else []
    probe = reg.query("SELECT run_id FROM runs WHERE kind='llm_probe' ORDER BY started_at DESC LIMIT 1")
    llm_checks = reg.query("SELECT name, status, summary, detail FROM checks WHERE run_id=? ORDER BY rowid",
                           (probe[0]["run_id"],)) if probe else []
    catalogue = [{"name": t.name, "category": t.category, "description": t.description, "base_tier": t.base_tier,
                  "evidence_tables": list(t.evidence_tables), "active": t.name not in INACTIVE_TEMPLATES,
                  "inactive_reason": INACTIVE_TEMPLATES.get(t.name), "held_out": t.name in HELD_OUT_TEMPLATES,
                  "cases": by_template.get(t.name, 0)} for t in TEMPLATES.values()]
    return {
        "sim_version": SIM_VERSION, "git": git_commit(), "manifest_dir": str(MANIFEST_DIR),
        "cases": len(cases), "by_tier": by("tier"), "by_split": by("split"), "by_template": by_template,
        "catalogue": catalogue, "check_run": run, "checks": checks,
        "llm_checks": [{**c, "detail": json.loads(c["detail"])} for c in llm_checks],
        "phases": PHASES,
    }


@app.get("/api/cases")
def cases():
    rows = reg.query("SELECT case_id, tier, split, templates, material, explained_share, alert, documents, "
                     "documents_rewritten, seconds, built_at FROM cases ORDER BY case_id")
    for r in rows:
        r["templates"] = json.loads(r["templates"])
        r["alert"] = json.loads(r["alert"])
        r["case_set"] = _set_of(r["case_id"])
        r["kind"] = "chronic" if r["alert"].get("metric") == "wmape_pct" else "incident"
    return rows


@app.get("/api/cases/{case_id}")
def case_detail(case_id: str):
    d = _case_dir(case_id)
    obs = ObservedDB(d)
    docs = obs.query("SELECT doc_id, week, doc_type, author, subject, body FROM documents ORDER BY week, doc_id")
    tables = obs.tables()
    counts = {t: obs.query(f"SELECT COUNT(*) FROM {t}")["rows"][0][0] for t in tables}
    request = (dict(zip(*[(lambda q: (q["columns"], q["rows"][0]))(obs.query("SELECT * FROM investigation_request"))][0],
                        strict=True)) if "investigation_request" in tables else None)
    obs.close()
    con = sqlite3.connect(f"file:{(d / 'internal.sqlite').as_posix()}?mode=ro", uri=True)
    alert = json.loads(con.execute("SELECT json FROM alert").fetchone()[0])
    cells = [dict(zip(["run", "region", "family", "plan", "shipped", "gap_pct", "fill_rate"], r, strict=True)) for r in con.execute(
        "SELECT run, region, family, plan, shipped, gap_pct, fill_rate FROM kpis WHERE cycle_week=100")]
    con.close()
    return {
        "case_id": case_id,
        "manifest": _internal(case_id, "manifest"),
        "alert": alert,
        "answer_key": _internal(case_id, "answer_key"),
        "evidence": _internal(case_id, "evidence"),
        "documents": [dict(zip(docs["columns"], r, strict=True)) for r in docs["rows"]],
        "tables": {t: {"columns": cols, "rows": counts[t]} for t, cols in tables.items()},
        "analysis_cycle_cells": cells,
        "request": request,
        "case_set": _set_of(case_id),
    }


@app.get("/api/cases/{case_id}/series")
def case_series(case_id: str, region: str | None = None, family: str | None = None):
    d = _case_dir(case_id)
    con = sqlite3.connect(f"file:{(d / 'internal.sqlite').as_posix()}?mode=ro", uri=True)
    weekly = {}
    for run, week, reg_, orders, shipped, inv in con.execute(
            "SELECT run, week, region, orders, shipped, dc_inventory FROM weekly ORDER BY week"):
        if region and reg_ != region:
            continue
        w = weekly.setdefault(run, {}).setdefault(week, {"orders": 0.0, "shipped": 0.0, "inventory": 0.0})
        w["orders"] += orders
        w["shipped"] += shipped
        w["inventory"] += inv
    cycles = {}
    q = "SELECT run, cycle_week, plan, shipped, gap_pct, fill_rate FROM kpis WHERE region=? AND family=? ORDER BY cycle_week"
    if region and family:
        for run, c, plan, shipped, gap, fill in con.execute(q, (region, family)):
            cycles.setdefault(run, []).append({"cycle_week": c, "plan": plan, "shipped": shipped, "gap_pct": gap,
                                               "fill_rate": fill})
    con.close()
    return {
        "weekly": {run: [{"week": k, **v} for k, v in sorted(ws.items())] for run, ws in weekly.items()},
        "cycles": cycles,
    }


class QueryIn(BaseModel):
    sql: str


@app.post("/api/cases/{case_id}/query")
def case_query(case_id: str, body: QueryIn):
    db = ObservedDB(_case_dir(case_id))
    try:
        return db.query(body.sql, max_rows=200)
    except AccessDenied as e:
        raise HTTPException(403, f"blocked by the read-only tool: {e}") from None
    except sqlite3.Error as e:
        raise HTTPException(400, str(e)) from None
    finally:
        db.close()


@app.get("/api/company")
def company():
    path = REPORTS_DIR / "validation-latest.json"
    plaus = None
    if path.exists():
        rep = json.loads(path.read_text(encoding="utf-8"))
        plaus = next((c for c in rep["checks"] if c["name"] == "plausibility"), None)
    t0 = reg.query("SELECT case_id FROM cases WHERE tier='T0' ORDER BY case_id")
    return {"plausibility": plaus, "no_cause_cases": [r["case_id"] for r in t0]}


@app.get("/api/ops/runs")
def ops_runs(limit: int = 50):
    rows = reg.query("SELECT * FROM runs ORDER BY started_at DESC LIMIT ?", (limit,))
    for r in rows:
        r["params"] = json.loads(r["params"] or "{}")
        r["summary"] = _clean(json.loads(r["summary"] or "{}"))
    return rows


@app.get("/api/ops/checks")
def ops_checks(run_id: str | None = None):
    run_id = run_id or _latest_check_run()
    rows = reg.query("SELECT name, status, summary, detail, at FROM checks WHERE run_id=? ORDER BY rowid", (run_id,))
    for r in rows:
        r["detail"] = json.loads(r["detail"])
    history = reg.query("SELECT c.run_id, MIN(c.at) AS at, SUM(c.status='pass') AS pass, SUM(c.status='warn') AS warn, "
                        "SUM(c.status='fail') AS fail FROM checks c JOIN runs r ON r.run_id=c.run_id "
                        "WHERE r.kind='check' GROUP BY c.run_id ORDER BY at DESC LIMIT 20")
    return {"run_id": run_id, "checks": rows, "history": history}


@app.get("/api/ops/llm")
def ops_llm(limit: int = 200):
    calls = reg.query("SELECT at, run_id, provider, model, purpose, latency_s, prompt_tokens, completion_tokens, "
                      "reasoning_tokens, cost_usd, ok, error, request_preview, response_preview FROM llm_calls "
                      "ORDER BY at DESC LIMIT ?", (limit,))
    by_provider: dict[str, dict] = {}
    for c in reg.query("SELECT provider, model, latency_s, prompt_tokens, completion_tokens, cost_usd, ok FROM llm_calls"):
        p = by_provider.setdefault(c["provider"], {"provider": c["provider"], "models": set(), "calls": 0, "errors": 0,
                                                   "latencies": [], "prompt_tokens": 0, "completion_tokens": 0,
                                                   "cost_usd": 0.0})
        p["models"].add(c["model"])
        p["calls"] += 1
        p["errors"] += 0 if c["ok"] else 1
        p["latencies"].append(c["latency_s"] or 0)
        p["prompt_tokens"] += c["prompt_tokens"] or 0
        p["completion_tokens"] += c["completion_tokens"] or 0
        p["cost_usd"] += c["cost_usd"] or 0
    summary = []
    for p in by_provider.values():
        lat = sorted(p.pop("latencies"))
        p["models"] = sorted(p["models"])
        p["p50_latency_s"] = round(statistics.median(lat), 2) if lat else None
        p["p95_latency_s"] = round(lat[min(len(lat) - 1, int(0.95 * len(lat)))], 2) if lat else None
        p["cost_usd"] = round(p["cost_usd"], 5)
        summary.append(p)
    return {"summary": summary, "calls": calls}


# -- phases 2-3: evaluations and traces -------------------------------------------------------------


def _clean(o):
    """Summaries written before the scorer stopped emitting NaN still hold it; JSON can't carry NaN."""
    if isinstance(o, float) and o != o:
        return None
    if isinstance(o, dict):
        return {k: _clean(v) for k, v in o.items()}
    if isinstance(o, list):
        return [_clean(v) for v in o]
    return o


def _eval_runs() -> list[dict]:
    rows = reg.query("SELECT run_id, started_at, finished_at, status, git_commit, params, summary FROM runs "
                     "WHERE kind='eval' ORDER BY started_at DESC")
    for r in rows:
        r["params"] = json.loads(r["params"] or "{}")
        r["summary"] = _clean(json.loads(r["summary"] or "{}"))
    return rows


@app.get("/api/evals")
def evals():
    """Every eval run, and a leaderboard: the latest run of each variant and model on the full case set
    (runs on one split, one tier or chosen cases, such as consistency runs, are listed but not ranked)."""
    runs = _eval_runs()
    board: dict[tuple, dict] = {}
    for r in runs:
        p, sm = r["params"], r["summary"]
        full_set = not p.get("ids") and p.get("split") in (None, "", "all") and not p.get("tier")
        if r["status"] != "ok" or p.get("label") == "smoke" or not full_set or not sm.get("overall"):
            continue
        r["case_set"] = p.get("case_set") or "v1"
        board.setdefault((r["case_set"], p.get("variant"), p.get("model")), r)  # newest first: keep the latest
    lite = [{"run_id": r["run_id"], "started_at": r["started_at"], "status": r["status"], "params": r["params"],
             "overall": (r["summary"] or {}).get("overall"), "consistency": (r["summary"] or {}).get("consistency")}
            for r in runs]
    return {"leaderboard": sorted(board.values(), key=lambda r: (-(r["summary"]["overall"]["accuracy"]),
                                                                  r["summary"]["overall"]["cost_per_case"])),
            "runs": lite}


@app.get("/api/evals/{run_id}")
def eval_run(run_id: str):
    run = reg.query("SELECT * FROM runs WHERE run_id=? AND kind='eval'", (run_id,))
    if not run:
        raise HTTPException(404, "unknown run")
    r = run[0]
    r["params"] = json.loads(r["params"] or "{}")
    r["summary"] = _clean(json.loads(r["summary"] or "{}"))
    rows = reg.query("SELECT case_id, rep, split, tier, category, template, trace_id, correct, partial, score, diagnosis, "
                     "steps, llm_calls, prompt_tokens, completion_tokens, cost_usd, latency_s, stop_reason, error, judge "
                     "FROM results WHERE run_id=? ORDER BY case_id, rep", (run_id,))
    for x in rows:
        for k in ("score", "diagnosis", "judge"):
            x[k] = json.loads(x[k]) if x[k] else None
    return {"run": r, "results": rows}


@app.get("/api/cases/{case_id}/results")
def case_results(case_id: str):
    rows = reg.query("SELECT r.run_id, r.rep, r.variant, r.model, r.trace_id, r.correct, r.partial, r.steps, r.cost_usd, "
                     "r.latency_s, r.diagnosis, r.stop_reason FROM results r JOIN runs u ON u.run_id=r.run_id "
                     "WHERE r.case_id=? ORDER BY u.started_at DESC LIMIT 40", (case_id,))
    for x in rows:
        x["diagnosis"] = json.loads(x["diagnosis"]) if x["diagnosis"] else None
    return rows


@app.get("/api/traces/{trace_id}")
def trace_detail(trace_id: str):
    spans = reg.query("SELECT span_id, parent_id, name, kind, start_ns, end_ns, duration_ms, status, attributes "
                      "FROM spans WHERE trace_id=? ORDER BY start_ns", (trace_id,))
    if not spans:
        raise HTTPException(404, "unknown trace")
    for sp in spans:
        sp["attributes"] = json.loads(sp["attributes"] or "{}")
    result = reg.query("SELECT run_id, case_id, rep, variant, model, correct, partial, score, diagnosis, judge "
                       "FROM results WHERE trace_id=?", (trace_id,))
    res = result[0] if result else None
    if res:
        for k in ("score", "diagnosis", "judge"):
            res[k] = json.loads(res[k]) if res[k] else None
        res["answer_key"] = _internal(res["case_id"], "answer_key")
    return {"trace_id": trace_id, "spans": spans, "result": res}

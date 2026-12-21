"""Programmatic scoring of a diagnosis against the case's answer key (ADR-015).

Per case:
- `correct`: the headline. Cause cases: the top-ranked cause has the right template and entity.
  No-cause cases: the investigator said no cause was found.
- `partial`: category 0.2 + template 0.4 + entity 0.3 + timing 0.1 (start week within 2 weeks).
- `in_top3`: the right template and entity appear anywhere in the listed causes.
- `false_alarm` (no-cause cases) and `missed` (cause cases).
- `evidence_valid`: share of cited queries that run on the observed tables and return rows.
- trajectory: which tables the investigator queried, and whether that covers the answer key's
  evidence tables; how often it touched the red herrings.

Aggregates break every metric down by tier, category and split, with bootstrap intervals.
"""

from __future__ import annotations

import re
from collections import defaultdict

import numpy as np

from src.sop.contract import Diagnosis, entity_matches, entity_tokens
from src.sop.tools import ObservedDB

TIMING_TOLERANCE = 2
OBSERVED_TABLES = (
    "products", "customers", "suppliers", "components", "bom", "lines", "lanes", "promotions",
    "master_data_history", "sales_orders", "forecast", "production_plan", "production_actual", "line_status",
    "inventory", "component_inventory", "purchase_orders", "supplier_deliveries", "transfers", "sop_alerts",
    "documents",
)


def tables_in_sql(sql: str) -> set[str]:
    words = set(re.findall(r"[a-z_]+", sql.lower()))
    return {t for t in OBSERVED_TABLES if t in words}


def score_cause(c, key: dict) -> dict:
    cat = c.category == key["category"]
    tpl = c.template == key["template"]
    ent = entity_matches(c.entity, key["entity"])
    timing = c.start_week is not None and key.get("start_week") is not None and \
        abs(c.start_week - key["start_week"]) <= TIMING_TOLERANCE
    return {"category": cat, "template": tpl, "entity": ent, "timing": bool(timing),
            "partial": 0.2 * cat + 0.4 * tpl + 0.3 * ent + 0.1 * bool(timing)}


def score(diag: Diagnosis | None, answer_key: dict, case_dir=None, queries: list[str] | None = None) -> dict:
    """Score one diagnosis. `queries` is every SQL the investigator ran (for trajectory metrics)."""
    out: dict = {"valid_output": diag is not None}
    if diag is None:  # no valid diagnosis (crash, timeout, budget): wrong, never a false alarm, a miss on cause cases
        nc = answer_key["no_cause"]
        out.update(correct=False, partial=0.0, in_top3=False, false_alarm=False if nc else None,
                   missed=None if nc else True, claimed_causes=0)
        if queries is not None:
            out.update(trajectory(queries, answer_key))
        return out
    claimed = [c for c in diag.causes if c.confidence >= 0.3] if not diag.no_cause_found else []
    out["claimed_causes"] = len(claimed)
    if answer_key["no_cause"]:
        out["correct"] = bool(diag.no_cause_found or not claimed)
        out["partial"] = 1.0 if out["correct"] else 0.0
        out["in_top3"] = out["correct"]
        out["false_alarm"] = not out["correct"]
        out["missed"] = None
    else:
        key = answer_key["causes"][0]
        per = [score_cause(c, key) for c in claimed[:3]]
        top = per[0] if per else None
        out["correct"] = bool(top and top["template"] and top["entity"])
        out["partial"] = round(top["partial"], 2) if top else 0.0
        out["top"] = top
        out["in_top3"] = any(p["template"] and p["entity"] for p in per)
        out["false_alarm"] = None
        out["missed"] = not claimed
    if case_dir is not None:
        out.update(evidence_validity(diag, case_dir))
    if queries is not None:
        out.update(trajectory(queries, answer_key))
    return out


def evidence_validity(diag: Diagnosis, case_dir) -> dict:
    sqls = [e.sql for e in diag.evidence if e.sql.strip()]
    if not sqls:
        return {"evidence_cited": 0, "evidence_valid": None}
    db = ObservedDB(case_dir)
    ok = 0
    try:
        for s in sqls:
            try:
                ok += bool(db.query(s, max_rows=5)["rows"])
            except Exception:
                pass
    finally:
        db.close()
    return {"evidence_cited": len(sqls), "evidence_valid": round(ok / len(sqls), 2)}


def trajectory(queries: list[str], answer_key: dict) -> dict:
    touched: set[str] = set()
    for q in queries:
        touched |= tables_in_sql(q)
    out = {"tables_queried": sorted(touched), "queries": len(queries),
           "duplicate_queries": len(queries) - len({" ".join(q.split()).lower() for q in queries})}
    if not answer_key["no_cause"]:
        want = {t.split(".")[0] for t in answer_key["causes"][0]["evidence_tables"]}
        out["evidence_table_coverage"] = round(len(want & touched) / len(want), 2)
    herring_tokens = set()
    for h in answer_key.get("red_herrings", []):
        herring_tokens |= entity_tokens(h.get("line") or h.get("supplier"))
    if herring_tokens:
        out["herring_queries"] = sum(1 for q in queries if herring_tokens & entity_tokens(q))
    return out


# -- aggregation ---------------------------------------------------------------------------------


def _bootstrap(values: list[float], n: int = 2000, seed: int = 0) -> tuple[float | None, float | None]:
    if len(values) < 2:
        return (None, None)
    rng = np.random.default_rng(seed)
    a = np.asarray(values, dtype=float)
    means = a[rng.integers(0, len(a), (n, len(a)))].mean(axis=1)
    return (round(float(np.percentile(means, 2.5)), 3), round(float(np.percentile(means, 97.5)), 3))


def _mean(values: list) -> float | None:
    vals = [float(v) for v in values if v is not None]
    return round(float(np.mean(vals)), 3) if vals else None


def aggregate(rows: list[dict]) -> dict:
    """rows: [{case_id, tier, split, category, score: {...}, cost_usd, latency_s, steps, ...}]"""

    def summarise(rs: list[dict]) -> dict:
        if not rs:
            return {}
        correct = [float(r["score"]["correct"]) for r in rs]
        partial = [float(r["score"]["partial"]) for r in rs]
        t0 = [r for r in rs if r["tier"] == "T0"]
        causes = [r for r in rs if r["tier"] != "T0"]
        ev = [r["score"]["evidence_valid"] for r in rs if r["score"].get("evidence_valid") is not None]
        cov = [r["score"]["evidence_table_coverage"] for r in rs if "evidence_table_coverage" in r["score"]]
        return {
            "n": len(rs),
            "accuracy": round(float(np.mean(correct)), 3),
            "accuracy_ci": _bootstrap(correct),
            "partial": round(float(np.mean(partial)), 3),
            "in_top3": round(float(np.mean([r["score"]["in_top3"] for r in rs])), 3),
            "false_alarm_rate": _mean([r["score"].get("false_alarm") for r in t0]),
            "miss_rate": _mean([r["score"].get("missed") for r in causes]),
            "errors": sum(1 for r in rs if not r["score"]["valid_output"]),
            "evidence_valid": round(float(np.mean(ev)), 3) if ev else None,
            "evidence_table_coverage": round(float(np.mean(cov)), 3) if cov else None,
            "valid_output": round(float(np.mean([r["score"]["valid_output"] for r in rs])), 3),
            "cost_per_case": round(float(np.mean([r.get("cost_usd") or 0 for r in rs])), 5),
            "latency_s": round(float(np.mean([r.get("latency_s") or 0 for r in rs])), 1),
            "steps": round(float(np.mean([r.get("steps") or 0 for r in rs])), 1),
            "tokens": round(float(np.mean([(r.get("prompt_tokens") or 0) + (r.get("completion_tokens") or 0)
                                           for r in rs])), 0),
        }

    out = {"overall": summarise(rows)}
    for dim in ("tier", "split", "category"):
        groups = defaultdict(list)
        for r in rows:
            groups[r[dim]].append(r)
        out[f"by_{dim}"] = {k: summarise(v) for k, v in sorted(groups.items())}
    return out


def consistency(rows: list[dict]) -> dict:
    """pass@k and pass^k over repeated runs of the same case (E5)."""
    by_case = defaultdict(list)
    for r in rows:
        by_case[r["case_id"]].append(bool(r["score"]["correct"]))
    ks = {len(v) for v in by_case.values()}
    if not by_case or max(ks) < 2:
        return {}
    return {
        "k": min(ks),
        "cases": len(by_case),
        "pass_at_k": round(float(np.mean([any(v) for v in by_case.values()])), 3),
        "pass_hat_k": round(float(np.mean([all(v) for v in by_case.values()])), 3),
        "mean": round(float(np.mean([np.mean(v) for v in by_case.values()])), 3),
    }

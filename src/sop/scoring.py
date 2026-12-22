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
    "documents", "forecast_statistical", "investigation_request",
)
# Chronic questions: names that describe the same structural driver (ADR-028)
CHRONIC_ALIASES = {"forecast_bias": "optimistic_override", "promo_pull_forward": "unplanned_local_promos"}
MATERIAL_DRIVER_POINTS = 1.0  # a chronic driver must be named if it accounts for at least 1 point of WMAPE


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


def matches(c, key: dict, aliases: dict | None = None) -> bool:
    tpl = (aliases or {}).get(c.template, c.template)
    return tpl == key["template"] and entity_matches(c.entity, key["entity"])


def score(diag: Diagnosis | None, answer_key: dict, case_dir=None, queries: list[str] | None = None) -> dict:
    """Score one diagnosis. `queries` is every SQL the investigator ran (for trajectory metrics)."""
    if answer_key.get("kind") == "chronic":
        return score_chronic(diag, answer_key, case_dir, queries)
    out: dict = {"valid_output": diag is not None, "kind": answer_key.get("kind", "incident"),
                 "solvability": answer_key.get("solvability") or "solvable"}
    if diag is None:  # no valid diagnosis (crash, timeout, budget): wrong, never a false alarm, a miss on cause cases
        nc = answer_key["no_cause"]
        out.update(correct=False, partial=0.0, in_top3=False, false_alarm=False if nc else None,
                   missed=None if nc else True, claimed_causes=0)
        if queries is not None:
            out.update(trajectory(queries, answer_key))
        return out
    claimed = [c for c in diag.causes if c.confidence >= 0.3] if not diag.no_cause_found else []
    # phase 4: naming a background driver (the usual error) is neither credited nor penalised (ADR-029)
    background = answer_key.get("background") or []
    truth = answer_key["causes"][:1]
    named_background = [c for c in claimed if any(matches(c, b, CHRONIC_ALIASES) for b in background)
                        and not any(matches(c, k) for k in truth)]
    claimed = [c for c in claimed if c not in named_background]
    out["claimed_causes"] = len(claimed)
    out["background_named"] = len(named_background)
    solv = out["solvability"]
    if not answer_key["no_cause"] and solv in ("not_detectable", "ambiguous"):
        key = answer_key["causes"][0]
        keys = [key] + list(answer_key.get("accepted_alternatives") or [])
        hit = [any(matches(c, k) for k in keys) for c in claimed[:3]]
        if solv == "not_detectable":
            out["correct"] = bool(not claimed or (hit and hit[0]))
        else:
            out["correct"] = bool(hit and hit[0])
        top = score_cause(claimed[0], key) if claimed else None
        out["partial"] = 1.0 if out["correct"] else (round(top["partial"], 2) if top else 0.0)
        out["top"] = top
        out["in_top3"] = out["correct"] or any(hit)
        out["false_alarm"] = None
        out["missed"] = None if solv == "not_detectable" else not claimed
    elif answer_key["no_cause"]:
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


def score_chronic(diag: Diagnosis | None, answer_key: dict, case_dir=None, queries: list[str] | None = None) -> dict:
    """Chronic forecast-error questions (ADR-028).

    - correct: every material driver (>= 1 point of WMAPE) is named, and no driver is named that is not there.
    - driver_recall / false_drivers: over material drivers, and over every claimed driver.
    - contribution_mae: mean absolute error, in points, of the stated contributions of the material drivers (an
      unnamed driver, or one named without a number, counts its whole contribution as error).
    - partial: 0.6 recall + 0.2 no false drivers + 0.2 contribution accuracy.
    """
    keys = answer_key["causes"]
    material = [k for k in keys if k["contribution_pct_points"] >= MATERIAL_DRIVER_POINTS]
    out: dict = {"valid_output": diag is not None, "kind": "chronic",
                 "solvability": answer_key.get("solvability") or "solvable", "false_alarm": None,
                 "material_drivers": len(material)}
    if diag is None:
        out.update(correct=False, partial=0.0, in_top3=False, missed=True, claimed_causes=0, driver_recall=0.0,
                   false_drivers=0, contribution_mae=round(float(np.mean([k["contribution_pct_points"]
                                                                          for k in material] or [0])), 2))
        if queries is not None:
            out.update(trajectory(queries, answer_key))
        return out
    claimed = [c for c in diag.causes if c.confidence >= 0.3] if not diag.no_cause_found else []
    out["claimed_causes"] = len(claimed)
    errors, found = [], 0
    for k in material:
        c = next((c for c in claimed if matches(c, k, CHRONIC_ALIASES)), None)
        if c is not None:
            found += 1
        stated = c.contribution_pct_points if c is not None else None
        errors.append(abs(stated - k["contribution_pct_points"]) if stated is not None else k["contribution_pct_points"])
    false = [c for c in claimed if not any(matches(c, k, CHRONIC_ALIASES) for k in keys)]
    recall = found / len(material) if material else 1.0
    mae = float(np.mean(errors)) if errors else 0.0
    scale = max(1.0, float(np.mean([k["contribution_pct_points"] for k in material] or [1.0])))
    out.update(
        driver_recall=round(recall, 2), false_drivers=len(false), contribution_mae=round(mae, 2),
        correct=bool(recall == 1.0 and not false),
        partial=round(0.6 * recall + 0.2 * (not false) + 0.2 * max(0.0, 1 - mae / scale), 2),
        in_top3=recall == 1.0, missed=found == 0,
    )
    if diag.noise_floor_pct is not None:
        out["noise_floor_error"] = round(abs(diag.noise_floor_pct - answer_key["noise_floor_pct"]), 2)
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
        want = {t.split(".")[0] for c in answer_key["causes"][: (len(answer_key["causes"]) if
                answer_key.get("kind") == "chronic" else 1)] for t in c["evidence_tables"]}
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
        causes = [r for r in rs if r["tier"] != "T0" and r["score"].get("missed") is not None]
        ev = [r["score"]["evidence_valid"] for r in rs if r["score"].get("evidence_valid") is not None]
        cov = [r["score"]["evidence_table_coverage"] for r in rs if "evidence_table_coverage" in r["score"]]
        chronic = [r for r in rs if r["score"].get("kind") == "chronic"]
        extra = {}
        if chronic:
            extra = {"driver_recall": _mean([r["score"].get("driver_recall") for r in chronic]),
                     "false_drivers": _mean([r["score"].get("false_drivers") for r in chronic]),
                     "contribution_mae": _mean([r["score"].get("contribution_mae") for r in chronic])}
        return {
            **extra,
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

    for r in rows:  # phase 4 dimensions live in the score for results stored before they existed
        r.setdefault("kind", r["score"].get("kind", "incident"))
        r.setdefault("solvability", r["score"].get("solvability", "solvable"))
    out = {"overall": summarise(rows)}
    dims = ["tier", "split", "category"]
    if any(r["kind"] == "chronic" or r["solvability"] != "solvable" for r in rows):
        dims += ["kind", "solvability"]
    for dim in dims:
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

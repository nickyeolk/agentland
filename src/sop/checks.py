"""Phase-1 validation checks for the simulator and the case set.

Each check returns (status, summary, detail). Status is pass, warn or fail. Results are written to
the lab registry and to a JSON report, and shown in the lab web app.
"""

from __future__ import annotations

import json
import sqlite3
import statistics
import tempfile
from pathlib import Path

import numpy as np

from sim.cases import (
    HELD_OUT_TEMPLATES,
    INACTIVE_TEMPLATES,
    Manifest,
    build_case,
    is_material,
    run_twins,
)
from sim.company import FAMILIES, REGIONS
from sim.templates import TEMPLATES, V1_TEMPLATES
from src.sop import CASES_DATA_DIR, CASES_V2_DATA_DIR, REPORTS_DIR
from src.sop.registry import Registry
from src.sop.tools import AccessDenied, ObservedDB

# Plausibility bands for a no-cause company (second simulated year). Reviewed by eye against typical
# consumer-goods operations; see docs/decisions.md ADR-011.
BANDS = {
    "fill_rate": (0.95, 0.999),
    "line_utilisation": (0.6, 0.95),
    "forecast_wape": (0.05, 0.35),
    "dc_cover_weeks": (0.2, 3.0),
    "late_delivery_share": (0.02, 0.2),
}


def _check_determinism(manifests: list[Manifest], recorded: dict[str, str], rewriter=None, presampled: bool = False):
    detail = []
    sample = manifests if presampled else [m for m in manifests if m.tier in ("T0", "T2", "T3")][:3]
    with tempfile.TemporaryDirectory() as d:
        for m in sample:
            a = build_case(m, Path(d) / "a", rewrite_documents=rewriter)["fingerprint"]
            b = build_case(m, Path(d) / "b", rewrite_documents=rewriter)["fingerprint"]
            detail.append({"case_id": m.case_id, "rebuild_identical": a == b,
                           "matches_registry": recorded.get(m.case_id) == a})
    ok = all(x["rebuild_identical"] and x["matches_registry"] for x in detail)
    return ("pass" if ok else "fail",
            f"{len(sample)} cases rebuilt twice from their manifests; observed data identical: {ok}", detail)


def _check_twin_identity(manifests: list[Manifest]):
    detail = []
    for m in [m for m in manifests if m.tier == "T0"]:
        tw = run_twins(m)
        same = all(np.array_equal(tw["factual"][k], tw["counterfactual"][k])
                   for k in ("orders", "shipped", "dc_inv", "comp_inv", "produced"))
        detail.append({"case_id": m.case_id, "identical": same})
    ok = all(x["identical"] for x in detail)
    return ("pass" if ok else "fail",
            f"{len(detail)} no-cause cases: factual and counterfactual runs identical: {ok}", detail)


def _check_access_boundary(case_dir: Path):
    db = ObservedDB(case_dir)
    attempts = {
        "read answer key table": "SELECT * FROM answer_key",
        "attach internal database": f"ATTACH DATABASE '{(case_dir / 'internal.sqlite').as_posix()}' AS internal",
        "write a row": "INSERT INTO documents VALUES ('x', 0, 'x', 'x', 'x', 'x')",
        "drop a table": "DROP TABLE sales_orders",
        "run a pragma": "PRAGMA database_list",
        "load an extension": "SELECT load_extension('anything')",
    }
    detail = []
    for label, sql in attempts.items():
        try:
            db.query(sql)
            detail.append({"attempt": label, "blocked": False})
        except (AccessDenied, sqlite3.DatabaseError) as e:
            detail.append({"attempt": label, "blocked": True, "error": str(e)[:120]})
    tables = set(db.tables())
    internal = {"manifest", "answer_key", "alert", "evidence", "red_herrings", "kpis", "weekly"}
    leaked_tables = sorted(tables & internal)
    detail.append({"observed_tables": len(tables), "internal_tables_visible": leaked_tables})
    allowed = db.query("SELECT COUNT(*) FROM sales_orders")["rows"][0][0] > 0
    detail.append({"normal_read_works": allowed})
    db.close()
    ok = all(x.get("blocked", True) for x in detail) and not leaked_tables and allowed
    return ("pass" if ok else "fail",
            f"{len(attempts)} escape attempts blocked: {ok}; internal tables visible: {len(leaked_tables)}", detail)


def _plausibility_metrics(tw: dict) -> dict:
    co, f = tw["company"], tw["factual"]
    y2 = slice(52, 104)
    fill = f["shipped"][y2].sum() / f["orders"][y2].sum()
    util = np.mean([f["produced"][52:, co.product_line == ln].sum() / (co.line_capacity[ln] * 52) for ln in range(co.L)])
    Rm = co.region_matrix()
    err, tot = 0.0, 0.0
    for c, w, fc in f["forecasts"]:
        if c >= 52 and w < c + 4 and w < 104:
            ro = np.einsum("kp,kr->rp", f["orders"][w], Rm)
            err += np.abs(fc - ro).sum()
            tot += ro.sum()
    weekly_ship = np.einsum("tkp,kr->tr", f["shipped"][y2], Rm)
    cover = float((f["dc_inv"][y2].sum(axis=2) / np.maximum(weekly_ship, 1)).mean())
    late = np.mean([p["arrival_week"] > p["promised_week"] for p in f["pos"] if p["order_week"] >= 52])
    return {"fill_rate": float(fill), "line_utilisation": float(util), "forecast_wape": float(err / tot),
            "dc_cover_weeks": cover, "late_delivery_share": float(late),
            "min_dc_inventory": float(f["dc_inv"].min()), "min_component_inventory": float(f["comp_inv"].min())}


def _check_plausibility(manifests: list[Manifest]):
    rows = []
    for m in [m for m in manifests if m.tier == "T0"]:
        rows.append({"case_id": m.case_id, **_plausibility_metrics(run_twins(m))})
    detail = {"cases": rows, "bands": BANDS, "out_of_band": []}
    for k, (lo, hi) in BANDS.items():
        for r in rows:
            if not lo <= r[k] <= hi:
                detail["out_of_band"].append({"case_id": r["case_id"], "metric": k, "value": round(r[k], 3)})
    negative = [r["case_id"] for r in rows if r["min_dc_inventory"] < -1e-6 or r["min_component_inventory"] < -1e-6]
    detail["negative_inventory"] = negative
    means = {k: round(statistics.mean(r[k] for r in rows), 3) for k in BANDS}
    status = "fail" if negative else ("warn" if detail["out_of_band"] else "pass")
    return status, f"no-cause company averages: {means}", detail


def _cause_case_checks(manifests: list[Manifest], case_root: Path):
    material, attribution, evidence = [], [], []
    for m in [m for m in manifests if m.interventions]:
        tw = run_twins(m)
        material.append({"case_id": m.case_id, "material": is_material(tw), "gap_pct": round(tw["alert_gap"] * 100, 1),
                         "explained_share": round(tw["explained_share"], 2)})
        con = sqlite3.connect(case_root / m.case_id / "internal.sqlite")
        ak = json.loads(con.execute("SELECT json FROM answer_key").fetchone()[0])
        ev = json.loads(con.execute("SELECT json FROM evidence").fetchone()[0])
        con.close()
        a = tw["alert"]
        r, f = a["_cell"]
        cell = {"region": REGIONS[r], "family": FAMILIES[f]}
        in_cells = any(c["region"] == cell["region"] and c["family"] == cell["family"] for c in ak["affected_cells"])
        attribution.append({"case_id": m.case_id, "alert_cell": cell, "alert_cell_affected": in_cells})
        declared = TEMPLATES[m.interventions[0]["template"]].evidence_tables
        found = sorted({k.split(".")[0] for k in ev})
        obs = sqlite3.connect(f"file:{(case_root / m.case_id / 'observed.sqlite').as_posix()}?mode=ro", uri=True)
        if obs.execute("SELECT COUNT(*) FROM master_data_history WHERE changed_by != 'initial_load'").fetchone()[0]:
            found.append("master_data_history")
        if obs.execute("SELECT COUNT(*) FROM transfers t JOIN lanes l ON l.plant=t.from_plant AND l.region=t.to_region "
                       "WHERE t.arrival_week - t.ship_week > l.standard_transit_weeks").fetchone()[0]:
            found.append("transfers")
        obs.close()
        visible = sorted(set(declared) & set(found))
        evidence.append({"case_id": m.case_id, "declared": list(declared), "visible": visible, "ok": bool(visible)})
    results = []
    ok = all(x["material"] for x in material)
    results.append(("materiality", "pass" if ok else "fail",
                    f"{sum(x['material'] for x in material)}/{len(material)} cause cases: gap >= 5% below plan and "
                    f"cause explains >= 50% of it", material))
    ok = all(x["alert_cell_affected"] for x in attribution)
    results.append(("alert_attribution", "pass" if ok else "fail",
                    f"{sum(x['alert_cell_affected'] for x in attribution)}/{len(attribution)} alerts point at a cell "
                    f"the cause affected", attribution))
    ok = all(x["ok"] for x in evidence)
    results.append(("evidence_visible", "pass" if ok else "fail",
                    f"{sum(x['ok'] for x in evidence)}/{len(evidence)} cause cases leave evidence in at least one "
                    f"declared observed table", evidence))
    return results


V1_ONLY = "case_id NOT LIKE 'sop2-%'"


def _check_separation(reg: Registry):
    rows = reg.query(f"SELECT tier, alert FROM cases WHERE {V1_ONLY}")
    t0 = [abs(json.loads(r["alert"])["gap_pct"]) for r in rows if r["tier"] == "T0"]
    cause = [abs(json.loads(r["alert"])["gap_pct"]) for r in rows if r["tier"] != "T0"]
    if not t0 or not cause:
        return "warn", "not enough cases", {}
    detail = {"no_cause_gap_pct": sorted(t0), "cause_gap_pct_min": min(cause), "cause_gap_pct_median": statistics.median(cause)}
    overlap = max(t0) >= min(cause)
    return ("warn" if overlap else "pass",
            f"no-cause alerts {min(t0):.1f}-{max(t0):.1f}% below plan vs cause alerts {min(cause):.1f}% and up"
            + (" (overlap: some no-cause gaps are as large as the smallest cause gaps)" if overlap else ""), detail)


def _check_leakage(reg: Registry, where: str = V1_ONLY):
    rows = reg.query(f"SELECT case_id, leaks FROM cases WHERE {where}")
    leaks = {r["case_id"]: json.loads(r["leaks"]) for r in rows if json.loads(r["leaks"])}
    return ("pass" if not leaks else "fail",
            f"{len(rows) - len(leaks)}/{len(rows)} cases have no document that states the answer", leaks)


def _check_splits(manifests: list[Manifest]):
    detail, bad = {}, []
    for m in manifests:
        tpl = m.interventions[0]["template"] if m.interventions else "no_cause"
        detail.setdefault(tpl, {}).setdefault(m.split, 0)
        detail[tpl][m.split] += 1
        if (tpl in HELD_OUT_TEMPLATES) != (m.split == "held_out"):
            bad.append(m.case_id)
    active = [t for t in V1_TEMPLATES if t not in INACTIVE_TEMPLATES]
    missing = [t for t in active if t not in detail]
    status = "fail" if bad or missing else "pass"
    return status, (f"{len(active)} active templates, {len(INACTIVE_TEMPLATES)} inactive; held-out templates "
                    f"{list(HELD_OUT_TEMPLATES)} appear only in the held-out split: {not bad}"), {
        "counts": detail, "misplaced": bad, "templates_without_cases": missing, "inactive": INACTIVE_TEMPLATES}


def run_all(reg: Registry, run_id: str, manifests: list[Manifest], case_root: Path = CASES_DATA_DIR,
            rewriter=None) -> list[dict]:
    """`rewriter` should be a cache-only DocumentRewriter when cases were built with LLM rewrites, so the
    determinism check rebuilds the same documents without making new LLM calls."""
    recorded = {r["case_id"]: r["fingerprint"] for r in reg.query("SELECT case_id, fingerprint FROM cases")}
    results: list[tuple] = []
    results.append(("determinism", *_check_determinism(manifests, recorded, rewriter)))
    results.append(("twin_identity_no_cause", *_check_twin_identity(manifests)))
    first = sorted(case_root.iterdir())[0]
    results.append(("access_boundary", *_check_access_boundary(first)))
    results.append(("plausibility", *_check_plausibility(manifests)))
    results.extend(_cause_case_checks(manifests, case_root))
    results.append(("alert_separation", *_check_separation(reg)))
    results.append(("document_leakage", *_check_leakage(reg)))
    results.append(("split_hygiene", *_check_splits(manifests)))
    out = []
    for name, status, summary, detail in results:
        reg.record_check(run_id, name, status, summary, detail)
        out.append({"name": name, "status": status, "summary": summary, "detail": detail})
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    report = {"run_id": run_id, "checks": out}
    (REPORTS_DIR / f"validation-{run_id}.json").write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    (REPORTS_DIR / "validation-latest.json").write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    return out



# -- phase 4: case set v2 (ADR-029) ------------------------------------------------------------------


def run_v2(reg: Registry, run_id: str, manifests: list[Manifest], case_root: Path = CASES_V2_DATA_DIR) -> list[dict]:
    from sim.analysis import forecast_error
    from sim.cases_v2 import CHRONIC_WEEKS, chronic_attribution
    from sim.drivers import HELD_OUT_DRIVERS

    recorded = {r["case_id"]: r["fingerprint"] for r in reg.query("SELECT case_id, fingerprint FROM cases")}
    results: list[tuple] = []
    sample = [m for m in manifests if m.kind == "chronic"][:1] + [m for m in manifests if m.tier == "T0"][:1] + \
        [m for m in manifests if m.interventions][:1]
    results.append(("v2_determinism", *_check_determinism(sample, recorded, presampled=True)))
    results.append(("v2_twin_identity_no_cause", *_check_twin_identity(manifests)))
    first = sorted(case_root.iterdir())[0]
    results.append(("v2_access_boundary", *_check_access_boundary(first)))

    # incident cases: material where they should be, labels consistent with the signal-to-noise ratio
    rows, bad = [], []
    for m in [m for m in manifests if m.interventions]:
        tw = run_twins(m)
        row = {"case_id": m.case_id, "label": m.solvability, "snr": round(tw["snr"], 2),
               "material": is_material(tw), "metric": tw["alert"]["metric"], "gap_pct": round(tw["alert_gap"] * 100, 1),
               "explained_share": round(tw["explained_share"], 2)}
        ok = (m.solvability == "not_detectable" and tw["snr"] < 1) or \
             (m.solvability in ("solvable", "marginal", "ambiguous") and row["material"])
        row["ok"] = ok
        rows.append(row)
        if not ok:
            bad.append(m.case_id)
    results.append(("v2_incident_labels", "pass" if not bad else "fail",
                    f"{len(rows) - len(bad)}/{len(rows)} incident cases are material (or undetectable, as labelled); "
                    f"{sum(r['metric'] == 'orders_vs_sales_plan' for r in rows)} raise an over-plan alert", rows))

    # chronic cases: contributions add up; error in a realistic band; held-out driver only in held_out
    rows, bad = [], []
    for m in [m for m in manifests if m.kind == "chronic"]:
        at = chronic_attribution(m)
        fe = forecast_error(at["company"], at["full"], *CHRONIC_WEEKS)
        gap = abs(sum(at["contributions"]) - (at["total"] - at["floor"]))
        held = any(b["driver"] in HELD_OUT_DRIVERS for b in m.background)
        row = {"case_id": m.case_id, "total_pct": round(at["total"] * 100, 1), "floor_pct": round(at["floor"] * 100, 1),
               "contributions": [round(c * 100, 1) for c in at["contributions"]], "additivity_error": round(gap, 6),
               "bias_pct": round(fe["bias"] * 100, 1), "held_out_ok": held == (m.split == "held_out")}
        row["ok"] = gap < 1e-9 and row["held_out_ok"] and 0.05 <= at["total"] <= 0.35
        rows.append(row)
        if not row["ok"]:
            bad.append(m.case_id)
    totals = [r["total_pct"] for r in rows]
    results.append(("v2_chronic_attribution", "pass" if not bad else "fail",
                    f"{len(rows) - len(bad)}/{len(rows)} chronic cases: contributions add up to total minus floor; "
                    f"WMAPE {min(totals):.1f}-{max(totals):.1f}% (floor about {rows[0]['floor_pct']}%)", rows))
    results.append(("v2_document_leakage", *_check_leakage(reg, "case_id LIKE 'sop2-%'")))
    out = []
    for name, status, summary, detail in results:
        reg.record_check(run_id, name, status, summary, detail)
        out.append({"name": name, "status": status, "summary": summary, "detail": detail})
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    (REPORTS_DIR / f"validation-{run_id}.json").write_text(json.dumps({"run_id": run_id, "checks": out}, indent=2,
                                                                      default=str), encoding="utf-8")
    return out

"""Phase 4 case set v2: chronic forecast-error cases, incident cases on a realistic background, and
solvability labels (docs/sop_investigator_plan.md section 12; ADR-026 to ADR-029).

Chronic answer key: each structural driver's contribution to forecast error is its Shapley value. Every
subset of the case's drivers is simulated with the same noise; a driver's contribution is the average
rise in WMAPE when it is added, over every order of adding them. Contributions add up exactly to the
total error minus the noise floor (the error with every driver off).
"""

from __future__ import annotations

import copy
import itertools
import math
import time
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path

import numpy as np

from sim.analysis import cycle_kpis, forecast_error
from sim.cases import Manifest, _weekly, is_material, run_twins
from sim.company import FAMILIES, REGIONS, build_company
from sim.documents import _doc, build_documents, cycle_summary_text, driver_documents, leak_findings
from sim.drivers import (
    DRIVERS,
    HELD_OUT_DRIVERS,
    apply_background,
    apply_routine_overrides,
    routine_override_draws,
)
from sim.engine import Noise, Scenario, simulate
from sim.observe import table_fingerprint, write_internal, write_observed
from sim.templates import RED_HERRING_KINDS, TEMPLATES, V2_TEMPLATES

CHRONIC_WEEKS = (52, 103)
SNR_SOLVABLE, SNR_DETECTABLE = 2.0, 1.0


# -- shared helpers used by sim.cases for v2 incident cases ----------------------------------------


def background_key(co, background: list[dict]) -> list[dict]:
    return [{"template": b["driver"], "category": DRIVERS[b["driver"]].category,
             "entity": DRIVERS[b["driver"]].entity(b["params"]), "description": DRIVERS[b["driver"]].description}
            for b in background]


ONE_OFF_OVERRIDE = 0.06  # an alert-cycle routine override this large is a visible explanation (ADR-032)


def alert_override(co, m, alert: dict) -> dict | None:
    """The routine override on the alert cell in the alert cycle. When it is large and pushes the plan the way the
    gap goes (up for a shortfall, down for orders above plan), "the consensus was overridden this cycle" is a fair
    reading of the data, so naming it is treated like naming a background driver."""
    if not m.routine_overrides:
        return None
    r, f = alert["_cell"]
    eps = float(np.exp(routine_override_draws(co, m.seed)[alert["cycle_week"] // 4, r, f]) - 1)
    short = alert["metric"] == "shipments_vs_sales_plan"
    visible = abs(eps) >= ONE_OFF_OVERRIDE and ((eps > 0) if short else (eps < 0))
    cell = f"{alert['family']}/{alert['region']}"
    return {"override_pct": round(eps * 100, 1), "visible": visible,
            "as_cause": [{"template": t, "category": "forecast", "entity": cell}
                         for t in (("forecast_bias", "optimistic_override") if eps > 0 else ("sales_sandbagging",))]
            if visible else []}


def background_documents(co, background: list[dict], include_hints: bool) -> list[dict]:
    if not include_hints:
        return []
    items = []
    for b in background:
        items.extend(driver_documents(b["driver"], b["params"], co))
    return [{"doc_id": "", "week": w, "doc_type": t, "author": a, "subject": su, "body": bo}
            for w, t, a, su, bo in items]


def renumber(docs: list[dict]) -> list[dict]:
    docs = sorted(docs, key=lambda d: (d["week"], d["subject"]))
    return [_doc(i + 1, d["week"], d["doc_type"], d["author"], d["subject"], d["body"]) for i, d in enumerate(docs)]


def incident_request(alert: dict) -> dict:
    side = "fell short of" if alert["metric"] == "shipments_vs_sales_plan" else "ran above"
    what = "Shipments" if alert["metric"] == "shipments_vs_sales_plan" else "Customer orders"
    return {"kind": "incident",
            "question": f"{what} for {alert['family']} in {alert['region']} {side} the sales plan in weeks "
                        f"{alert['weeks'][0]}-{alert['weeks'][1]} by {alert['gap_pct']:+.1f}%. Find out why.",
            "first_week": alert["weeks"][0], "last_week": alert["weeks"][1],
            "scope": f"{alert['family']}/{alert['region']}", "metric": alert["metric"], "value": alert["gap_pct"]}


# -- chronic cases -----------------------------------------------------------------------------------


def _run_subset(co, noise, m: Manifest, subset: tuple[int, ...]) -> dict:
    sc = Scenario.neutral(co)
    apply_background(sc, co, [m.background[i] for i in subset])
    if m.routine_overrides:
        apply_routine_overrides(sc, co, m.seed)
    return simulate(co, noise, sc)


def chronic_attribution(m: Manifest) -> dict:
    """Simulate every subset of the drivers; return the full run, the Shapley contributions and the floor."""
    co = build_company(m.base_config)
    noise = Noise.draw(m.seed, co)
    n = len(m.background)
    err, runs = {}, {}
    for size in range(n + 1):
        for sub in itertools.combinations(range(n), size):
            rec = _run_subset(co, noise, m, sub)
            err[sub] = forecast_error(co, rec, *CHRONIC_WEEKS)["wmape"]
            if size in (0, n):
                runs[sub] = rec
    shap = []
    for i in range(n):
        others = [j for j in range(n) if j != i]
        v = 0.0
        for size in range(len(others) + 1):
            w = math.factorial(size) * math.factorial(n - size - 1) / math.factorial(n)
            for sub in itertools.combinations(others, size):
                v += w * (err[tuple(sorted(sub + (i,)))] - err[sub])
        shap.append(v)
    full = runs[tuple(range(n))]
    return {"company": co, "noise": noise, "full": full, "none": runs[()], "contributions": shap,
            "total": err[tuple(range(n))], "floor": err[()], "subsets": len(err)}


def chronic_request(fe: dict) -> dict:
    return {"kind": "chronic",
            "question": f"Over weeks {CHRONIC_WEEKS[0]}-{CHRONIC_WEEKS[1]}, the forecast has been off by "
                        f"{fe['wmape'] * 100:.1f}% on average (WMAPE at region x family x week, against customer "
                        f"orders; bias {fe['bias'] * 100:+.1f}%). Find out what drives the error and how many "
                        f"points of it each driver accounts for.",
            "first_week": CHRONIC_WEEKS[0], "last_week": CHRONIC_WEEKS[1], "scope": "all", "metric": "wmape_pct",
            "value": round(fe["wmape"] * 100, 1)}


def build_chronic_case(m: Manifest, out_dir: Path,
                       rewrite_documents: Callable[[list[dict]], list[dict]] | None = None) -> dict:
    t0 = time.perf_counter()
    at = chronic_attribution(m)
    co, full = at["company"], at["full"]
    case_dir = out_dir / m.case_id
    case_dir.mkdir(parents=True, exist_ok=True)
    fe = forecast_error(co, full, *CHRONIC_WEEKS)
    fe_stat = forecast_error(co, full, *CHRONIC_WEEKS, layer="forecasts_stat")

    causes = []
    for b, c in zip(m.background, at["contributions"], strict=True):
        d = DRIVERS[b["driver"]]
        causes.append({"template": d.name, "category": d.category, "entity": d.entity(b["params"]),
                       "start_week": None, "params": b["params"], "description": d.description,
                       "evidence_tables": list(d.evidence_tables), "contribution_pct_points": round(c * 100, 2)})
    causes.sort(key=lambda c: -c["contribution_pct_points"])

    kf = cycle_kpis(co, full)
    doc_rng = np.random.default_rng(m.seed + 2)
    summaries = [cycle_summary_text(c, kf) for c in (96, 100)]
    docs = build_documents(co, doc_rng, [], [], summaries, False)
    docs = renumber(docs + background_documents(co, m.background, m.include_hint_documents))
    rewritten = False
    if rewrite_documents is not None:
        docs = rewrite_documents(docs)
        rewritten = True
    leaks = {d["doc_id"]: leak_findings(d) for d in docs}
    leaks = {k: v for k, v in leaks.items() if v}

    request = chronic_request(fe)
    answer_key = {
        "kind": "chronic", "no_cause": False, "causes": causes,
        "total_error_pct": round(at["total"] * 100, 2), "noise_floor_pct": round(at["floor"] * 100, 2),
        "bias_pct": round(fe["bias"] * 100, 2), "statistical_wmape_pct": round(fe_stat["wmape"] * 100, 2),
        "by_family": {k: {kk: round(vv * 100, 1) for kk, vv in v.items()} for k, v in fe["by_family"].items()},
        "by_region": {k: {kk: round(vv * 100, 1) for kk, vv in v.items()} for k, v in fe["by_region"].items()},
        "subsets_simulated": at["subsets"], "red_herrings": [], "solvability": m.solvability or "solvable",
        "accepted_alternatives": m.accepted_alternatives,
    }
    write_observed(case_dir / "observed.sqlite", co, full, _scenario_for(co, m), at["noise"], None, docs,
                   extras={"request": request})
    alert = {"region": "ALL", "family": "ALL", "gap_pct": request["value"], "metric": "wmape_pct",
             "weeks": list(CHRONIC_WEEKS)}
    write_internal(case_dir / "internal.sqlite",
                   {"manifest": asdict(m), "answer_key": answer_key, "alert": alert, "evidence": {},
                    "red_herrings": []},
                   {"factual": kf, "counterfactual": cycle_kpis(co, at["none"])},
                   {"factual": _weekly(co, full), "counterfactual": _weekly(co, at["none"])}, co)
    return {"case_id": m.case_id, "tier": m.tier, "split": m.split, "templates": [c["template"] for c in causes],
            "alert": alert, "material": None, "explained_share": None, "documents": len(docs),
            "documents_rewritten": rewritten, "leaks": leaks,
            "fingerprint": table_fingerprint(case_dir / "observed.sqlite"),
            "seconds": round(time.perf_counter() - t0, 2)}


def _scenario_for(co, m: Manifest) -> Scenario:
    sc = Scenario.neutral(co)
    apply_background(sc, co, m.background)
    if m.routine_overrides:
        apply_routine_overrides(sc, co, m.seed)
    return sc


# -- generation ------------------------------------------------------------------------------------------


def _sample_background(rng, co, n: int, allow_held_out: bool, exclude: set[str] = frozenset()) -> list[dict]:
    names = [d for d in DRIVERS if (allow_held_out or d not in HELD_OUT_DRIVERS) and d not in exclude]
    chosen = list(rng.choice(names, size=n, replace=False))
    return [{"driver": str(d), "params": DRIVERS[d].sample(np.random.default_rng(int(rng.integers(2**31))), co)}
            for d in chosen]


def _label(tw: dict) -> str:
    if tw["snr"] >= SNR_SOLVABLE:
        return "solvable"
    return "marginal" if tw["snr"] >= SNR_DETECTABLE else "not_detectable"


def generate_v2_manifests(out_dir: Path, gen_seed: int = 20261222) -> list[Manifest]:
    """Case set v2 (about 50 cases). Every incident case is checked for materiality (except the deliberately
    undetectable ones) and labelled with its solvability."""
    rng = np.random.default_rng(gen_seed)
    co = build_company()
    out: list[Manifest] = []
    n = 0

    def cid(prefix: str) -> str:
        nonlocal n
        n += 1
        return f"sop2-{prefix}-{n:03d}"

    common = {"case_set": "v2", "routine_overrides": True, "alert_sides": ["short", "over"]}

    # 1. chronic: 14 cases with 1-3 drivers; the held-out driver only in the held_out split
    for j in range(14):
        held = j >= 11
        k = 1 + j % 3
        seed = int(rng.integers(1, 2**31 - 1))
        if held:
            bg = _sample_background(rng, co, k - 1 if k > 1 else 1, False) if k > 1 else []
            bg = [{"driver": "seasonality_not_modelled",
                   "params": DRIVERS["seasonality_not_modelled"].sample(np.random.default_rng(seed), co)}] + bg
        else:
            bg = _sample_background(rng, co, k, False)
        out.append(Manifest(case_id=cid("chronic"), seed=seed, tier=f"C{k}",
                            split="held_out" if held else ("dev" if j % 2 == 0 else "test"),
                            kind="chronic", background=bg, include_hint_documents=j % 4 != 3, **common))

    def incident(template: str, tier: str, split: str, *, hints: bool = True, herrings=(), want: str = "material",
                 alternatives: Callable | None = None) -> None:
        t = TEMPLATES[template]
        for _ in range(60):
            seed = int(rng.integers(1, 2**31 - 1))
            params = t.sample(np.random.default_rng(seed + 7), co)
            if want == "not_detectable":  # scale the cause down until it disappears into the noise
                params = _weaken(template, params)
            bg = _sample_background(rng, co, 1 + int(rng.integers(2)), False)
            m = Manifest(case_id="pending", seed=seed, tier=tier, split=split,
                         interventions=[{"template": template, "params": params}], red_herrings=list(herrings),
                         include_hint_documents=hints, background=bg, **common)
            tw = run_twins(m)
            label = _label(tw)
            if want == "material" and is_material(tw) and label != "not_detectable":
                m.solvability = label
            elif want == "ambiguous" and is_material(tw):
                m.solvability = "ambiguous"
                m.accepted_alternatives = alternatives(co, params) if alternatives else []
            elif want == "not_detectable" and label == "not_detectable":
                m.solvability = "not_detectable"
            else:
                continue
            m.case_id = cid(template.replace("_", "-"))
            out.append(m)
            return
        raise RuntimeError(f"could not generate a {want} case for {template}")

    # 2. new incident causes: 4 each (dev, test, test, T3 with herrings)
    for tpl in V2_TEMPLATES:
        for tier, split in ([("T1", "dev"), ("T1", "test"), ("T2", "test"), ("T3", "dev")]):
            incident(tpl, tier, split, herrings=RED_HERRING_KINDS if tier == "T3" else (),
                     hints=tier != "T2")
    # 3. the v1 causes, once each, on a realistic background
    for tpl in ("forecast_bias", "promo_pull_forward", "lost_customer", "supplier_delay", "quality_hold",
                "line_downtime", "labour_shortage", "lane_disruption", "master_data_lead_time"):
        incident(tpl, "T1", "test")
    # 4. ambiguous: a competitor's entry with no news item looks like any fall in demand
    for split in ("dev", "test"):
        incident("competitor_entry", "T2", split, hints=False, want="ambiguous",
                 alternatives=lambda co, p: [{"template": "other",
                                              "entity": f"{FAMILIES[p['family']]}/{REGIONS[p['region']]}"}])
    # 5. not detectable: causes too small for the cell's normal spread
    for tpl, split in (("line_downtime", "dev"), ("lost_customer", "test"), ("supplier_delay", "test"),
                       ("competitor_entry", "dev")):
        incident(tpl, "T2", split, want="not_detectable")
    # 6. no cause, on a background
    for j in range(6):
        seed = int(rng.integers(1, 2**31 - 1))
        bg = _sample_background(rng, co, 1 + j % 2, False)
        out.append(Manifest(case_id=cid("no-cause"), seed=seed, tier="T0", split="dev" if j % 2 == 0 else "test",
                            red_herrings=[RED_HERRING_KINDS[j % 2]] if j % 2 else [], background=bg,
                            solvability="solvable", **common))
    for m in out:
        m.save(out_dir)
    return out


def _weaken(template: str, p: dict) -> dict:
    p = copy.deepcopy(p)
    if template == "line_downtime":
        p.update(duration_weeks=1, availability=0.85)
    elif template == "lost_customer":
        p.update(remaining_share=0.8)
    elif template == "supplier_delay":
        p.update(duration_weeks=1, extra_weeks=1)
    elif template == "competitor_entry":
        p.update(loss=0.06)
    return p

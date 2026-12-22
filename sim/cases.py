"""Case manifests, twin runs, answer keys and case generation.

A case is fully described by its manifest (kept in git); its data is regenerated from it. Building
a case runs the simulator twice with identical noise and red herrings:
- factual: with the root causes;
- counterfactual: without them.
The difference is the answer key (ADR-005).
"""

from __future__ import annotations

import copy
import json
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path

import numpy as np

from sim import SIM_VERSION
from sim.analysis import affected_cells, cycle_kpis, evidence_diff, make_alert
from sim.company import build_company
from sim.documents import build_documents, cycle_summary_text, leak_findings
from sim.drivers import apply_background, apply_routine_overrides
from sim.engine import Noise, Scenario, simulate
from sim.observe import table_fingerprint, write_internal, write_observed
from sim.templates import (
    RED_HERRING_KINDS,
    TEMPLATES,
    V1_TEMPLATES,
    apply_red_herring,
    entity_label,
)

# Templates that stay out of the active catalogue, with the reason (see docs/decisions.md).
INACTIVE_TEMPLATES = {
    "safety_stock_cut": "Not material at this company's settings: removing 0.5 weeks of safety stock never "
    "produced a gap the cause explained (0 of 12 trials). Revisit when demand variability is higher.",
}
HELD_OUT_TEMPLATES = ("labour_shortage", "lane_disruption")
NO_HINT_T2 = ("supplier_delay", "quality_hold")
MIN_GAP = -0.05  # the alert cell must be at least 5% below plan
MIN_GAP_OVER = 0.08  # or, for an over-plan alert (phase 4), orders at least 8% above plan
MIN_EXPLAINED = 0.5  # and the root cause must explain at least half of that gap


@dataclass
class Manifest:
    case_id: str
    seed: int
    tier: str
    split: str
    interventions: list[dict] = field(default_factory=list)  # [{template, params}]
    red_herrings: list[str] = field(default_factory=list)
    include_hint_documents: bool = True
    base_config: str = "company_v1"
    sim_version: str = SIM_VERSION
    # phase 4 (ADR-026..029); the defaults reproduce v1 exactly
    case_set: str = "v1"
    kind: str = "incident"  # incident | chronic
    background: list[dict] = field(default_factory=list)  # structural drivers [{driver, params}], both twins
    routine_overrides: bool = False
    alert_sides: list[str] = field(default_factory=lambda: ["short"])
    accepted_alternatives: list[dict] = field(default_factory=list)  # [{template, entity}] for ambiguous cases
    solvability: str | None = None  # set by the generator: solvable | marginal | ambiguous | not_detectable

    @classmethod
    def load(cls, path: Path) -> Manifest:
        return cls(**json.loads(Path(path).read_text(encoding="utf-8")))

    def save(self, directory: Path) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{self.case_id}.json"
        path.write_text(json.dumps(asdict(self), indent=2) + "\n", encoding="utf-8")
        return path


def run_twins(m: Manifest) -> dict:
    co = build_company(m.base_config)
    noise = Noise.draw(m.seed, co)
    herring_rng = np.random.default_rng(m.seed + 1)

    counterfactual_sc = Scenario.neutral(co)
    herrings = [apply_red_herring(kind, counterfactual_sc, co, herring_rng) for kind in m.red_herrings]
    apply_background(counterfactual_sc, co, m.background)
    if m.routine_overrides:
        apply_routine_overrides(counterfactual_sc, co, m.seed)
    for iv in m.interventions:
        t = TEMPLATES[iv["template"]]
        if t.prepare is not None:
            t.prepare(counterfactual_sc, co, iv["params"])
    factual_sc = copy.deepcopy(counterfactual_sc)
    for iv in m.interventions:
        TEMPLATES[iv["template"]].apply(factual_sc, co, iv["params"])

    f = simulate(co, noise, factual_sc)
    cf = simulate(co, noise, counterfactual_sc)
    kf, kcf = cycle_kpis(co, f), cycle_kpis(co, cf)
    alert = make_alert(co, kf, sides=tuple(m.alert_sides))
    r, fam = alert["_cell"]
    mk = alert["_metric_key"]
    i = kf["cycles"].index(alert["cycle_week"])
    gap = float(kf[mk][i, r, fam])
    effect = float(kf[mk][i, r, fam] - kcf[mk][i, r, fam])
    # the cell's normal spread on the alert metric, before any incident (cycles 52-92)
    hist = [kf["cycles"].index(c) for c in range(52, 96, 4)]
    spread = float(kf[mk][hist, r, fam].std())
    return {
        "company": co, "noise": noise, "factual": f, "counterfactual": cf, "factual_sc": factual_sc,
        "kpis_f": kf, "kpis_cf": kcf, "alert": alert, "herrings": herrings,
        "alert_gap": gap, "cause_effect": effect,
        "explained_share": effect / gap if gap * effect > 0 else 0.0,
        "spread": spread, "snr": abs(effect) / max(spread, 1e-9),
    }


def is_material(tw: dict) -> bool:
    over = tw["alert"]["metric"] == "orders_vs_sales_plan"
    big = tw["alert_gap"] >= MIN_GAP_OVER if over else tw["alert_gap"] <= MIN_GAP
    return big and tw["explained_share"] >= MIN_EXPLAINED


def _weekly(co, rec):
    Rm = co.region_matrix()
    return {
        "orders": np.einsum("tkp,kr->tr", rec["orders"], Rm),
        "shipped": np.einsum("tkp,kr->tr", rec["shipped"], Rm),
        "dc_inv": rec["dc_inv"].sum(axis=2),
    }


def build_case(m: Manifest, out_dir: Path, rewrite_documents: Callable[[list[dict]], list[dict]] | None = None) -> dict:
    if m.kind == "chronic":
        from sim.cases_v2 import build_chronic_case

        return build_chronic_case(m, out_dir, rewrite_documents)
    t0 = time.perf_counter()
    tw = run_twins(m)
    co = tw["company"]
    case_dir = out_dir / m.case_id
    case_dir.mkdir(parents=True, exist_ok=True)

    causes = []
    for iv in m.interventions:
        t = TEMPLATES[iv["template"]]
        causes.append({
            "template": t.name,
            "category": t.category,
            "entity": entity_label(t.name, iv["params"], co),
            "start_week": iv["params"].get("start_week"),
            "params": iv["params"],
            "description": t.description,
            "evidence_tables": list(t.evidence_tables),
        })

    doc_rng = np.random.default_rng(m.seed + 2)
    summaries = [cycle_summary_text(c, tw["kpis_f"]) for c in (96, 100)]
    docs = build_documents(co, doc_rng, causes, tw["herrings"], summaries, m.include_hint_documents)
    if m.case_set != "v1":
        from sim.cases_v2 import background_documents, renumber

        docs = renumber(docs + background_documents(co, m.background, m.include_hint_documents))
    rewritten = False
    if rewrite_documents is not None:
        docs = rewrite_documents(docs)
        rewritten = True
    leaks = {d["doc_id"]: leak_findings(d) for d in docs}
    leaks = {k: v for k, v in leaks.items() if v}

    alert = {k: v for k, v in tw["alert"].items() if not k.startswith("_")}
    answer_key = {
        "no_cause": not causes,
        "causes": causes,
        "alert_gap_pct": round(tw["alert_gap"] * 100, 1),
        "cause_effect_pct_points": round(tw["cause_effect"] * 100, 1),
        "explained_share": round(tw["explained_share"], 2),
        "affected_cells": affected_cells(tw["kpis_f"], tw["kpis_cf"]),
        "red_herrings": tw["herrings"],
    }
    if m.case_set != "v1":
        from sim.cases_v2 import alert_override, background_key

        ov = alert_override(co, m, tw["alert"])
        answer_key.update(
            kind="incident", alert_metric=tw["alert"]["metric"],
            background=background_key(co, m.background) + (ov["as_cause"] if ov else []),
            alert_cycle_override_pct=ov["override_pct"] if ov else None,
            snr=round(tw["snr"], 2), cell_spread_pct=round(tw["spread"] * 100, 1),
            solvability=m.solvability, accepted_alternatives=m.accepted_alternatives)
    evidence = evidence_diff(co, tw["factual"], tw["counterfactual"]) if causes else {}

    extras = None
    if m.case_set != "v1":
        from sim.cases_v2 import incident_request

        extras = {"request": incident_request(tw["alert"])}
    write_observed(case_dir / "observed.sqlite", co, tw["factual"], tw["factual_sc"], tw["noise"], tw["alert"], docs,
                   extras=extras)
    write_internal(
        case_dir / "internal.sqlite",
        {"manifest": asdict(m), "answer_key": answer_key, "alert": alert, "evidence": evidence,
         "red_herrings": tw["herrings"]},
        {"factual": tw["kpis_f"], "counterfactual": tw["kpis_cf"]},
        {"factual": _weekly(co, tw["factual"]), "counterfactual": _weekly(co, tw["counterfactual"])},
        co,
    )
    return {
        "case_id": m.case_id,
        "tier": m.tier,
        "split": m.split,
        "templates": [c["template"] for c in causes],
        "alert": alert,
        "material": bool(is_material(tw)) if causes else None,
        "explained_share": answer_key["explained_share"],
        "documents": len(docs),
        "documents_rewritten": rewritten,
        "leaks": leaks,
        "fingerprint": table_fingerprint(case_dir / "observed.sqlite"),
        "seconds": round(time.perf_counter() - t0, 2),
    }


def generate_manifests(out_dir: Path, per_template: int = 4, no_cause: int = 6, gen_seed: int = 20261220) -> list[Manifest]:
    """Create a validated case set: every cause case is checked for materiality before it is kept."""
    rng = np.random.default_rng(gen_seed)
    manifests: list[Manifest] = []
    n = 0

    def next_id(prefix: str) -> str:
        nonlocal n
        n += 1
        return f"sop-{prefix}-{n:03d}"

    for name in V1_TEMPLATES:
        t = TEMPLATES[name]
        if name in INACTIVE_TEMPLATES:
            continue
        for j in range(per_template):
            tier = "T3" if j == per_template - 1 else t.base_tier
            herrings = list(RED_HERRING_KINDS) if tier == "T3" else []
            split = "held_out" if name in HELD_OUT_TEMPLATES else ("dev" if j % 2 == 0 else "test")
            for _attempt in range(40):
                seed = int(rng.integers(1, 2**31 - 1))
                params = t.sample(np.random.default_rng(seed + 7), build_company())
                m = Manifest(case_id="pending", seed=seed, tier=tier, split=split,
                             interventions=[{"template": name, "params": params}], red_herrings=herrings,
                             include_hint_documents=not (tier == "T2" and name in NO_HINT_T2))
                if is_material(run_twins(m)):
                    m.case_id = next_id(name.replace("_", "-"))
                    manifests.append(m)
                    break
            else:
                raise RuntimeError(f"could not find a material case for {name}")
    for j in range(no_cause):
        seed = int(rng.integers(1, 2**31 - 1))
        herrings = [RED_HERRING_KINDS[j % 2]] if j % 2 else []
        manifests.append(Manifest(case_id=next_id("no-cause"), seed=seed, tier="T0",
                                  split="dev" if j % 2 == 0 else "test", red_herrings=herrings))
    for m in manifests:
        m.save(out_dir)
    return manifests

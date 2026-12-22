"""Root-cause templates.

A template is an intervention: it edits the `Scenario` knobs and nothing else, so the engine's own
logic decides how the effect spreads. Each template also declares where its evidence should be
visible (`evidence_tables`), which the answer key and the plausibility checks use.

New templates enter the catalogue only after review (see docs/sop_investigator_plan.md, 4.2).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

import numpy as np

from sim.company import FAMILIES, PLANTS, REGIONS, SUPPLIERS, Company
from sim.engine import Scenario

ANALYSIS_CYCLE = 100  # the S&OP cycle the alert is about: weeks 100-103


@dataclass(frozen=True)
class Template:
    name: str
    category: str  # demand | source | make | deliver | data | policy
    description: str
    evidence_tables: tuple[str, ...]
    sample: Callable[[np.random.Generator, Company], dict]
    apply: Callable[[Scenario, Company, dict], None]
    entity: Callable[[dict], str]
    base_tier: str  # T1 (evidence where the gap shows) or T2 (upstream / disguised)
    # Optional: edits applied to BOTH twins before the cause (for example, the planned promotion whose uplift
    # then misses). Without it, the counterfactual would lack the context the cause acts on.
    prepare: Callable[[Scenario, Company, dict], None] | None = None


# -- demand -----------------------------------------------------------------------------------


def _forecast_bias_sample(rng, co):
    return {
        "family": int(rng.integers(len(FAMILIES))),
        "region": int(rng.integers(len(REGIONS))),
        "start_week": 96,
        "bias": float(rng.choice([0.25, 0.3, 0.4])),
    }


def _forecast_bias_apply(sc, co, p):
    cols = co.product_family == p["family"]
    for c in range(p["start_week"], sc.forecast_mult.shape[0], 4):
        sc.forecast_mult[c, p["region"], cols] *= 1 + p["bias"]


def _promo_sample(rng, co):
    return {
        "family": int(rng.integers(len(FAMILIES))),
        "region": int(rng.integers(len(REGIONS))),
        "start_week": int(rng.choice([94, 95, 96])),
        "uplift": float(rng.choice([0.5, 0.7])),
        "dip": float(rng.choice([0.35, 0.45])),
    }


def _promo_apply(sc, co, p):
    """An uncommunicated customer promotion: demand pulled forward, then a dip."""
    cust = co.customer_region == p["region"]
    cols = co.product_family == p["family"]
    s = p["start_week"]
    idx = np.ix_(np.arange(s, s + 2), np.where(cust)[0], np.where(cols)[0])
    sc.demand_mult[idx] *= 1 + p["uplift"]
    end = min(s + 2 + 6, sc.demand_mult.shape[0])
    idx = np.ix_(np.arange(s + 2, end), np.where(cust)[0], np.where(cols)[0])
    sc.demand_mult[idx] *= 1 - p["dip"]


def _lost_customer_sample(rng, co):
    candidates = [k for k, s in enumerate(co.customer_segment) if s in ("key_account", "regional_chain")]
    return {
        "customer": int(rng.choice(candidates)),
        "start_week": int(rng.choice([95, 96, 97])),
        "remaining_share": float(rng.choice([0.0, 0.2])),
    }


def _lost_customer_apply(sc, co, p):
    sc.demand_mult[p["start_week"] :, p["customer"], :] *= p["remaining_share"]


# -- source -----------------------------------------------------------------------------------


def _supplier_delay_sample(rng, co):
    return {
        "supplier": int(rng.integers(len(SUPPLIERS))),
        "start_week": int(rng.choice([95, 96, 97])),
        "duration_weeks": int(rng.choice([4, 5, 6])),
        "extra_weeks": int(rng.choice([2, 3])),
    }


def _supplier_delay_apply(sc, co, p):
    s, n = p["start_week"], p["duration_weeks"]
    sc.supplier_delay[s : s + n, p["supplier"]] += p["extra_weeks"]


def _quality_hold_sample(rng, co):
    return {
        "component": int(rng.integers(co.C)),
        "start_week": int(rng.choice([95, 96, 97])),
        "duration_weeks": int(rng.choice([3, 4])),
        "hold_weeks": int(rng.choice([3, 4])),
    }


def _quality_hold_apply(sc, co, p):
    s, n = p["start_week"], p["duration_weeks"]
    sc.quality_hold[s : s + n, p["component"]] = p["hold_weeks"]


# -- make -------------------------------------------------------------------------------------


def _downtime_sample(rng, co):
    return {
        "line": int(rng.integers(co.L)),
        "start_week": int(rng.choice([98, 99, 100])),
        "duration_weeks": int(rng.choice([2, 3])),
        "availability": float(rng.choice([0.3, 0.45])),
    }


def _downtime_apply(sc, co, p):
    s, n = p["start_week"], p["duration_weeks"]
    sc.line_avail[s : s + n, p["line"]] *= p["availability"]


def _labour_sample(rng, co):
    return {
        "plant": int(rng.integers(len(PLANTS))),
        "start_week": int(rng.choice([98, 99])),
        "duration_weeks": int(rng.choice([3, 4])),
        "staffing": float(rng.choice([0.6, 0.7])),
    }


def _labour_apply(sc, co, p):
    s, n = p["start_week"], p["duration_weeks"]
    sc.labour[s : s + n, p["plant"]] *= p["staffing"]


# -- deliver ----------------------------------------------------------------------------------


def _lane_sample(rng, co):
    return {
        "plant": int(rng.integers(len(PLANTS))),
        "region": int(rng.integers(len(REGIONS))),
        "start_week": int(rng.choice([96, 97, 98])),
        "duration_weeks": int(rng.choice([3, 4])),
        "extra_weeks": int(rng.choice([2, 3])),
    }


def _lane_apply(sc, co, p):
    s, n = p["start_week"], p["duration_weeks"]
    sc.lane_delay[s : s + n, p["plant"], p["region"]] += p["extra_weeks"]


# -- data and policy --------------------------------------------------------------------------


def _md_lead_sample(rng, co):
    # pick a component whose true lead time is long enough for a too-short entry to matter
    long_lead = [c for c in range(co.C) if co.supplier_lead[co.component_supplier[c]] >= 3]
    c = int(rng.choice(long_lead))
    true = int(co.supplier_lead[co.component_supplier[c]])
    return {"component": c, "start_week": int(rng.choice([88, 90, 92])), "old": true, "new": max(1, true - 2)}


def _md_lead_apply(sc, co, p):
    """A bad master-data edit: purchasing now believes the lead time is shorter than it is."""
    sc.planning_lead[p["start_week"] :, p["component"]] = p["new"]
    sc.master_data_changes.append(
        {
            "week": p["start_week"],
            "entity_type": "component",
            "entity_id": co.components[p["component"]],
            "attribute": "lead_time_weeks",
            "old": p["old"],
            "new": p["new"],
            "changed_by": "MDM-BATCH-17",
        }
    )


def _safety_sample(rng, co):
    return {"family": int(rng.integers(len(FAMILIES))), "start_week": int(rng.choice([90, 92])), "new": 0.0}


def _safety_apply(sc, co, p):
    cols = co.product_family == p["family"]
    old = float(sc.safety_weeks[p["start_week"], cols][0])
    sc.safety_weeks[p["start_week"] :, cols] = p["new"]
    for i in np.where(cols)[0]:
        sc.master_data_changes.append(
            {
                "week": p["start_week"],
                "entity_type": "product",
                "entity_id": co.products[i],
                "attribute": "safety_stock_weeks",
                "old": old,
                "new": p["new"],
                "changed_by": "PLN-04",
            }
        )


# -- phase 4 incident causes (ADR-027) -------------------------------------------------------------


def _competitor_sample(rng, co):
    region = int(rng.integers(len(REGIONS)))
    custs = [k for k in range(co.K) if co.customer_region[k] == region]
    return {"family": int(rng.integers(len(FAMILIES))), "region": region,
            "start_week": int(rng.choice([94, 95, 96])), "loss": float(rng.choice([0.3, 0.4])),
            "customer_factor": {str(k): float(rng.uniform(0.5, 1.5)) for k in custs}}


def _competitor_apply(sc, co, p):
    """A competitor's launch takes share from most customers of one family in one region, ramping over 3 weeks."""
    cols = np.where(co.product_family == p["family"])[0]
    T = sc.demand_mult.shape[0]
    for k, f in p["customer_factor"].items():
        for i, w in enumerate(range(p["start_week"], T)):
            ramp = min(1.0, (i + 1) / 3)
            sc.demand_mult[w, int(k), cols] *= max(0.0, 1 - p["loss"] * f * ramp)


def _promo_miss_sample(rng, co):
    return {"family": int(rng.integers(len(FAMILIES))), "region": int(rng.integers(len(REGIONS))),
            "start_week": int(rng.choice([100, 101])), "expected": 0.4, "actual": float(rng.choice([0.0, 0.05]))}


def _promo_miss_prepare(sc, co, p):
    sc.extra_promos.append({"start_week": p["start_week"], "weeks": 2, "family": p["family"], "region": p["region"],
                            "uplift": p["expected"], "actual": p["expected"], "_incident": True})


def _promo_miss_apply(sc, co, p):
    for e in sc.extra_promos:
        if e.get("_incident"):
            e["actual"] = p["actual"]


def _sandbag_incident_sample(rng, co):
    return {"family": int(rng.integers(len(FAMILIES))), "region": int(rng.integers(len(REGIONS))),
            "start_week": 96, "cut": float(rng.choice([0.25, 0.3, 0.35]))}


def _sandbag_incident_apply(sc, co, p):
    cols = co.product_family == p["family"]
    for c in range(p["start_week"], sc.forecast_mult.shape[0], 4):
        sc.forecast_mult[c][p["region"], cols] *= 1 - p["cut"]


TEMPLATES: dict[str, Template] = {
    t.name: t
    for t in [
        Template(
            "forecast_bias", "demand",
            "Sales raised the published forecast for one family in one region well above real demand.",
            ("forecast", "sales_orders", "inventory"),
            _forecast_bias_sample, _forecast_bias_apply,
            lambda p: f"{FAMILIES[p['family']]}/{REGIONS[p['region']]}", "T1",
        ),
        Template(
            "promo_pull_forward", "demand",
            "A customer promotion that planning didn't know about pulled demand forward, then demand dipped.",
            ("sales_orders", "forecast"),
            _promo_sample, _promo_apply,
            lambda p: f"{FAMILIES[p['family']]}/{REGIONS[p['region']]}", "T2",
        ),
        Template(
            "lost_customer", "demand",
            "A large customer stopped (or nearly stopped) ordering.",
            ("sales_orders",),
            _lost_customer_sample, _lost_customer_apply,
            lambda p: f"customer:{p['customer']}", "T1",
        ),
        Template(
            "supplier_delay", "source",
            "A supplier delivered late for several weeks, starving production of its components.",
            ("supplier_deliveries", "component_inventory", "production_actual"),
            _supplier_delay_sample, _supplier_delay_apply,
            lambda p: SUPPLIERS[p["supplier"]], "T2",
        ),
        Template(
            "quality_hold", "source",
            "Incoming lots of one component were quarantined by quality control.",
            ("supplier_deliveries", "component_inventory", "production_actual"),
            _quality_hold_sample, _quality_hold_apply,
            lambda p: f"component:{p['component']}", "T2",
        ),
        Template(
            "line_downtime", "make",
            "An unplanned breakdown cut one production line's availability for a few weeks.",
            ("production_actual",),
            _downtime_sample, _downtime_apply,
            lambda p: f"line:{p['line']}", "T1",
        ),
        Template(
            "labour_shortage", "make",
            "Staff shortages reduced output across one plant.",
            ("production_actual",),
            _labour_sample, _labour_apply,
            lambda p: PLANTS[p["plant"]], "T1",
        ),
        Template(
            "lane_disruption", "deliver",
            "Transfers from one plant to one region took weeks longer than normal.",
            ("transfers", "inventory"),
            _lane_sample, _lane_apply,
            lambda p: f"{PLANTS[p['plant']]}->{REGIONS[p['region']]}", "T1",
        ),
        Template(
            "master_data_lead_time", "data",
            "A master-data edit shortened a component's lead time below reality, so it was ordered too late.",
            ("master_data_history", "purchase_orders", "supplier_deliveries", "component_inventory"),
            _md_lead_sample, _md_lead_apply,
            lambda p: f"component:{p['component']}", "T2",
        ),
        Template(
            "safety_stock_cut", "policy",
            "A planner removed safety stock for one product family.",
            ("master_data_history", "inventory", "sales_orders"),
            _safety_sample, _safety_apply,
            lambda p: FAMILIES[p["family"]], "T2",
        ),
        Template(
            "competitor_entry", "demand",
            "A competitor's launch took share across most customers of one family in one region.",
            ("sales_orders", "customers"),
            _competitor_sample, _competitor_apply,
            lambda p: f"{FAMILIES[p['family']]}/{REGIONS[p['region']]}", "T2",
        ),
        Template(
            "promo_uplift_miss", "forecast",
            "A planned promotion in the alert weeks delivered far less uplift than planning assumed.",
            ("promotions", "sales_orders", "forecast"),
            _promo_miss_sample, _promo_miss_apply,
            lambda p: f"{FAMILIES[p['family']]}/{REGIONS[p['region']]}", "T1",
            prepare=_promo_miss_prepare,
        ),
        Template(
            "sales_sandbagging", "forecast",
            "Sales cut the final forecast for one family in one region well below the statistical forecast.",
            ("forecast", "forecast_statistical", "sales_orders", "inventory"),
            _sandbag_incident_sample, _sandbag_incident_apply,
            lambda p: f"{FAMILIES[p['family']]}/{REGIONS[p['region']]}", "T1",
        ),
    ]
}
V1_TEMPLATES = ("forecast_bias", "promo_pull_forward", "lost_customer", "supplier_delay", "quality_hold",
                "line_downtime", "labour_shortage", "lane_disruption", "master_data_lead_time", "safety_stock_cut")
V2_TEMPLATES = ("competitor_entry", "promo_uplift_miss", "sales_sandbagging")


def entity_label(template: str, params: dict, co: Company) -> str:
    """Human-readable entity using the company's real identifiers."""
    raw = TEMPLATES[template].entity(params)
    if raw.startswith("customer:"):
        return co.customers[int(raw.split(":")[1])]
    if raw.startswith("component:"):
        return co.components[int(raw.split(":")[1])]
    if raw.startswith("line:"):
        return co.lines[int(raw.split(":")[1])]
    return raw


# -- red herrings: real but immaterial events, present in both twin runs -----------------------


def apply_red_herring(kind: str, sc: Scenario, co: Company, rng: np.random.Generator) -> dict:
    if kind == "minor_downtime":
        # the least utilised line loses a little capacity for one week; it has slack to absorb it
        line = 0
        week = int(rng.choice([100, 101, 102]))
        sc.line_avail[week, line] *= 0.85
        return {"kind": kind, "line": co.lines[line], "week": week}
    if kind == "late_delivery":
        s = int(rng.integers(len(SUPPLIERS)))
        week = int(rng.choice([97, 98, 99]))
        sc.supplier_delay[week, s] += 1
        return {"kind": kind, "supplier": SUPPLIERS[s], "week": week}
    raise ValueError(kind)


RED_HERRING_KINDS = ("minor_downtime", "late_delivery")

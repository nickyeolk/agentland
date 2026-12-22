"""Structural forecast-error drivers (phase 4, ADR-026).

A driver is a lasting condition of how the company plans or sells, not an event: it acts on every cycle
of the two simulated years. Drivers are the answer to the chronic question ("why is our forecast N% off?")
and the realistic background of the v2 incident cases, where they are applied to both twins.

Like templates, drivers only edit the `Scenario` knobs. Each one can be switched off on its own, which
is how the answer key measures its contribution (Shapley value over every subset, see sim.cases).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

import numpy as np

from sim.company import FAMILIES, REGIONS, Company
from sim.engine import CYCLE_WEEKS, T_WEEKS, Scenario


@dataclass(frozen=True)
class Driver:
    name: str
    category: str
    description: str
    evidence_tables: tuple[str, ...]
    sample: Callable[[np.random.Generator, Company], dict]
    apply: Callable[[Scenario, Company, dict], None]
    entity: Callable[[dict], str]


# -- overrides on the final forecast ------------------------------------------------------------


def _optimistic_sample(rng, co):
    return {"family": int(rng.integers(len(FAMILIES))), "bias": float(rng.choice([0.25, 0.3, 0.4]))}


def _optimistic_apply(sc, co, p):
    cols = co.product_family == p["family"]
    for c in range(0, T_WEEKS, CYCLE_WEEKS):
        sc.forecast_mult[c][:, cols] *= 1 + p["bias"]


def _sandbag_sample(rng, co):
    return {"region": int(rng.integers(len(REGIONS))), "cut": float(rng.choice([0.2, 0.25, 0.3]))}


def _sandbag_apply(sc, co, p):
    for c in range(0, T_WEEKS, CYCLE_WEEKS):
        sc.forecast_mult[c][p["region"], :] *= 1 - p["cut"]


# -- demand planning never hears about ------------------------------------------------------------


def _local_promos_sample(rng, co):
    region = int(rng.integers(len(REGIONS)))
    chains = [k for k in range(co.K) if co.customer_region[k] == region and co.customer_segment[k] == "regional_chain"]
    events = []
    for k in chains:
        w = int(rng.integers(2, 8))
        while w < T_WEEKS - 2:
            events.append({"customer": k, "family": int(rng.integers(len(FAMILIES))), "start_week": w})
            w += int(rng.integers(3, 6))
    return {"region": region, "uplift": float(rng.choice([1.5, 2.0])), "dip": 0.5, "events": events}


def _local_promos_apply(sc, co, p):
    for e in p["events"]:
        cols = co.product_family == e["family"]
        s = e["start_week"]
        sc.demand_mult[s : s + 2, e["customer"], cols] *= 1 + p["uplift"]
        sc.demand_mult[s + 2 : min(s + 4, T_WEEKS), e["customer"], cols] *= 1 - p["dip"]


# -- planning assumptions -------------------------------------------------------------------------


def _uplift_sample(rng, co):
    fam = int(rng.integers(len(FAMILIES)))
    start = int(rng.integers(3, 8))
    return {"family": fam, "expected": 0.30, "actual": float(rng.choice([0.0, 0.05, 0.8, 0.9])),
            "weeks": list(range(start, T_WEEKS - 2, 6))}


def _uplift_apply(sc, co, p):
    """A promotion programme for one family, in every region, every 6 weeks: planned at 30% uplift."""
    sc.promo_actual_uplift[p["family"]] = p["actual"]  # the yearly calendar promotions miss too
    for w in p["weeks"]:
        for r in range(co.R):
            sc.extra_promos.append({"start_week": w, "weeks": 2, "family": p["family"], "region": r,
                                    "uplift": p["expected"], "actual": p["actual"]})


def _season_sample(rng, co):
    seasonal = [f for f in range(len(FAMILIES)) if co.family_season_amp[f] >= 0.2]
    return {"family": int(rng.choice(seasonal)), "planned_amp": 0.0}


def _season_apply(sc, co, p):
    sc.known_season_amp[p["family"]] = p["planned_amp"]


DRIVERS: dict[str, Driver] = {
    d.name: d
    for d in [
        Driver("optimistic_override", "forecast",
               "Sales raise the final forecast above the statistical forecast for one family, every cycle.",
               ("forecast", "forecast_statistical", "sales_orders"),
               _optimistic_sample, _optimistic_apply, lambda p: FAMILIES[p["family"]]),
        Driver("sales_sandbagging", "forecast",
               "The regional sales team cuts the final forecast below the statistical forecast, every cycle.",
               ("forecast", "forecast_statistical", "sales_orders"),
               _sandbag_sample, _sandbag_apply, lambda p: REGIONS[p["region"]]),
        Driver("unplanned_local_promos", "demand",
               "Regional chains in one region run short promotions every few weeks that planning never hears about.",
               ("sales_orders", "promotions", "customers"),
               _local_promos_sample, _local_promos_apply, lambda p: REGIONS[p["region"]]),
        Driver("promo_uplift_miss", "forecast",
               "Planned promotions for one family deliver a different uplift from the 30% planning assumes.",
               ("promotions", "forecast", "sales_orders"),
               _uplift_sample, _uplift_apply, lambda p: FAMILIES[p["family"]]),
        Driver("seasonality_not_modelled", "forecast",
               "Planning uses a flat seasonal profile for a family whose demand is seasonal.",
               ("forecast", "forecast_statistical", "sales_orders"),
               _season_sample, _season_apply, lambda p: FAMILIES[p["family"]]),
    ]
}
HELD_OUT_DRIVERS = ("seasonality_not_modelled",)


def apply_background(sc: Scenario, co: Company, background: list[dict]) -> None:
    for b in background:
        DRIVERS[b["driver"]].apply(sc, co, b["params"])


ROUTINE_SIGMA = 0.05


def routine_override_draws(co: Company, seed: int, sigma: float = ROUTINE_SIGMA) -> np.ndarray:
    """[cycles, R, F] log-scale routine overrides, from their own stream so the case noise is unchanged."""
    rng = np.random.default_rng(seed + 3)
    return rng.normal(0.0, sigma, (T_WEEKS // CYCLE_WEEKS, co.R, len(FAMILIES)))


def apply_routine_overrides(sc: Scenario, co: Company, seed: int, sigma: float = ROUTINE_SIGMA) -> None:
    """Small, unbiased overrides by region and family at every cycle: what sales input looks like when it is
    neither helping nor systematically hurting."""
    eps = routine_override_draws(co, seed, sigma)
    for i, c in enumerate(range(0, T_WEEKS, CYCLE_WEEKS)):
        sc.forecast_mult[c] *= np.exp(eps[i])[:, co.product_family]


def driver_entity(name: str, params: dict) -> str:
    return DRIVERS[name].entity(params)

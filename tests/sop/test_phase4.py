"""Phase 4: structural drivers, chronic forecast-error cases, over-plan alerts and solvability (plan section 12)."""

from __future__ import annotations

import json
import sqlite3

import numpy as np
import pytest

from sim.cases import Manifest, build_case, run_twins
from sim.cases_v2 import chronic_attribution
from sim.company import build_company
from sim.drivers import DRIVERS
from sim.engine import Noise, Scenario, known_multiplier, true_demand
from src.sop.contract import Cause, Diagnosis
from src.sop.scoring import score

NARR = "A narrative long enough to pass the contract's minimum length check."


def _bg(name: str, seed: int, co) -> dict:
    return {"driver": name, "params": DRIVERS[name].sample(np.random.default_rng(seed), co)}


def test_neutral_phase4_knobs_change_nothing():
    """v1 cases must rebuild byte for byte: the new scenario fields are no-ops when left neutral."""
    co = build_company()
    sc = Scenario.neutral(co)
    weeks = np.arange(120)
    assert np.array_equal(known_multiplier(co, weeks), known_multiplier(co, weeks, sc))
    noise = Noise.draw(7, co)
    a = true_demand(co, noise, sc)
    sc.promo_actual_uplift = {}
    assert np.array_equal(a, true_demand(co, noise, Scenario.neutral(co)))


def test_chronic_contributions_add_up():
    co = build_company()
    m = Manifest(case_id="t-chr", seed=4242, tier="C2", split="dev", case_set="v2", kind="chronic",
                 routine_overrides=True,
                 background=[_bg("sales_sandbagging", 1, co), _bg("optimistic_override", 2, co)])
    at = chronic_attribution(m)
    assert at["subsets"] == 4
    assert sum(at["contributions"]) == pytest.approx(at["total"] - at["floor"], abs=1e-12)
    assert all(c > 0.01 for c in at["contributions"])  # both drivers add at least a point of WMAPE


def test_sandbagging_raises_an_over_plan_alert():
    params = {"family": 1, "region": 0, "start_week": 96, "cut": 0.35}
    m = Manifest(case_id="t-sb", seed=99, tier="T1", split="dev", case_set="v2", routine_overrides=True,
                 alert_sides=["short", "over"], interventions=[{"template": "sales_sandbagging", "params": params}])
    tw = run_twins(m)
    assert tw["alert"]["metric"] == "orders_vs_sales_plan"
    assert (tw["alert"]["region"], tw["alert"]["family"]) == ("NORTH", "Snacks")
    assert tw["alert_gap"] > 0.08 and tw["explained_share"] > 0.5


def _chronic_key():
    return {"kind": "chronic", "no_cause": False, "total_error_pct": 15.0, "noise_floor_pct": 7.0,
            "causes": [{"template": "sales_sandbagging", "category": "forecast", "entity": "SOUTH",
                        "contribution_pct_points": 5.0, "evidence_tables": ["forecast"]},
                       {"template": "optimistic_override", "category": "forecast", "entity": "Snacks",
                        "contribution_pct_points": 2.5, "evidence_tables": ["forecast"]},
                       {"template": "unplanned_local_promos", "category": "demand", "entity": "WEST",
                        "contribution_pct_points": 0.5, "evidence_tables": ["sales_orders"]}]}


def test_chronic_scoring():
    key = _chronic_key()
    good = Diagnosis(no_cause_found=False, narrative=NARR, noise_floor_pct=7.5, causes=[
        Cause(category="forecast", template="sales_sandbagging", entity="SOUTH", confidence=0.8,
              contribution_pct_points=5.5),
        Cause(category="forecast", template="forecast_bias", entity="Snacks", confidence=0.6,  # an accepted alias
              contribution_pct_points=2.0)])
    s = score(good, key)
    assert s["correct"] and s["driver_recall"] == 1.0 and s["false_drivers"] == 0
    assert s["contribution_mae"] == pytest.approx(0.5) and s["noise_floor_error"] == pytest.approx(0.5)

    missing = Diagnosis(no_cause_found=False, narrative=NARR, causes=[good.causes[0]])
    s = score(missing, key)
    assert not s["correct"] and s["driver_recall"] == 0.5

    false = Diagnosis(no_cause_found=False, narrative=NARR, causes=[*good.causes, Cause(
        category="forecast", template="promo_uplift_miss", entity="Beverages", confidence=0.5)])
    s = score(false, key)
    assert not s["correct"] and s["false_drivers"] == 1
    assert score(None, key)["correct"] is False


def test_incident_v2_scoring_background_and_solvability():
    key = {"kind": "incident", "no_cause": False, "solvability": "solvable",
           "causes": [{"template": "competitor_entry", "category": "demand", "entity": "Snacks/WEST",
                       "start_week": 95, "evidence_tables": ["sales_orders"]}],
           "background": [{"template": "sales_sandbagging", "category": "forecast", "entity": "NORTH"}],
           "accepted_alternatives": [{"template": "other", "entity": "Snacks/WEST"}]}
    bg = Cause(category="forecast", template="sales_sandbagging", entity="NORTH", confidence=0.6)
    right = Cause(category="demand", template="competitor_entry", entity="Snacks/WEST", confidence=0.7)
    other = Cause(category="demand", template="other", entity="Snacks WEST", confidence=0.6)
    # a background driver named first is ignored; the true cause behind it still counts as the top claim
    s = score(Diagnosis(no_cause_found=False, narrative=NARR, causes=[bg, right]), key)
    assert s["correct"] and s["background_named"] == 1
    # ambiguous: an accepted alternative is correct; on a solvable case it is not
    assert score(Diagnosis(no_cause_found=False, narrative=NARR, causes=[other]), key | {"solvability": "ambiguous"})["correct"]
    assert not score(Diagnosis(no_cause_found=False, narrative=NARR, causes=[other]), key)["correct"]
    # not detectable: "within normal variation" is correct, and so is the true cause
    nd = key | {"solvability": "not_detectable", "accepted_alternatives": []}
    assert score(Diagnosis(no_cause_found=True, narrative=NARR), nd)["correct"]
    assert score(Diagnosis(no_cause_found=False, narrative=NARR, causes=[right]), nd)["correct"]
    assert not score(Diagnosis(no_cause_found=False, narrative=NARR, causes=[other]), nd)["correct"]
    # no-cause case on a background: naming the background is not a false alarm
    t0 = {"kind": "incident", "no_cause": True, "causes": [], "background": key["background"]}
    s = score(Diagnosis(no_cause_found=False, narrative=NARR, causes=[bg]), t0)
    assert s["correct"] and not s["false_alarm"]


def test_pipeline_chronic_tree_finds_overrides(tmp_path):
    from src.sop.investigators.pipeline import investigate_pipeline

    m = Manifest(case_id="t-chronic", seed=2024, tier="C2", split="dev", case_set="v2", kind="chronic",
                 routine_overrides=True, include_hint_documents=False,
                 background=[{"driver": "sales_sandbagging", "params": {"region": 2, "cut": 0.25}},
                             {"driver": "optimistic_override", "params": {"family": 0, "bias": 0.3}}])
    build_case(m, tmp_path)
    inv = investigate_pipeline(tmp_path / "t-chronic", None)
    assert inv.error is None
    got = {(c.template, c.entity) for c in inv.diagnosis.causes}
    assert {("sales_sandbagging", "WEST"), ("optimistic_override", "Beverages")} <= got
    assert inv.diagnosis.noise_floor_pct is not None
    ak = json.loads(sqlite3.connect(tmp_path / "t-chronic" / "internal.sqlite")
                    .execute("SELECT json FROM answer_key").fetchone()[0])
    s = score(inv.diagnosis, ak)
    assert s["correct"] and s["contribution_mae"] < 1.5


def test_seasonal_error_separates_promotion_misses_from_seasonality(tmp_path):
    """ADR-033: promotion weeks are left out, so a missed promotion programme no longer looks seasonal."""
    from src.sop.investigators import analyses as A
    from src.sop.tools import ObservedDB

    weeks = list(range(5, 104, 6))
    cases = {"t-promo": {"driver": "promo_uplift_miss",
                         "params": {"family": 0, "expected": 0.3, "actual": 0.8, "weeks": weeks}},
             "t-season": {"driver": "seasonality_not_modelled", "params": {"family": 0, "planned_amp": 0.0}}}
    out = {}
    for cid, bg in cases.items():
        build_case(Manifest(case_id=cid, seed=2024, tier="C1", split="dev", case_set="v2", kind="chronic",
                            routine_overrides=True, include_hint_documents=False, background=[bg]), tmp_path)
        out[cid] = A.seasonal_error(A.context(ObservedDB(tmp_path / cid)))["Beverages"]
    promo, season = out["t-promo"], out["t-season"]
    # a programme every six weeks leaves almost no clean weeks: the check says so instead of guessing
    assert promo["clean_cell_share"] < 0.25 and promo["stat_bias_swing_pct"] is None and "note" in promo
    assert promo["stat_bias_swing_with_promo_weeks_pct"] > 3
    assert season["clean_cell_share"] > 0.8
    assert season["stat_bias_swing_pct"] > 5 * season["other_families_median_swing_pct"]
    assert season["regions_agreeing_share"] >= 0.75

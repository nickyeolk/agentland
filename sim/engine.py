"""Weekly forward simulation of the company.

Design rules (see docs/decisions.md, ADR-004 and ADR-005):
- All randomness is drawn up front in `Noise`, from the case seed, with fixed shapes. A run with and
  without a root cause therefore sees identical noise, so any difference between the twin runs is
  caused by the intervention alone.
- Root causes never touch the simulation code. They only change the time-varying knobs in
  `Scenario`, which the engine reads every week.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from sim.company import Company

T_WEEKS = 104
CYCLE_WEEKS = 4
FORECAST_HORIZON = 12
PAD = 40  # room for arrivals scheduled after the last simulated week
BASE_YIELD = 0.985


@dataclass
class Noise:
    demand: np.ndarray  # [T, K, P] multiplicative, mean ~1
    line_avail: np.ndarray  # [T, L] background availability (minor stoppages)
    yield_: np.ndarray  # [T, L] multiplicative around 1
    supplier_jitter: np.ndarray  # [T, C] extra weeks of lead time (0 or 1)
    count_noise: np.ndarray  # [T, R, P] observation noise on DC inventory counts
    comp_count_noise: np.ndarray  # [T, C]
    late_post: np.ndarray  # [T, K, P] bool: shipment posted a week late in the ledger
    missing_row: np.ndarray  # [T, R, P] bool: inventory snapshot row missing

    @classmethod
    def draw(cls, seed: int, company: Company, T: int = T_WEEKS) -> Noise:
        rng = np.random.default_rng(seed)
        K, P, L, C, R = company.K, company.P, company.L, company.C, company.R
        sigma = 0.22
        demand = rng.lognormal(mean=-(sigma**2) / 2, sigma=sigma, size=(T, K, P))
        hit = rng.random((T, L)) < 0.05
        line_avail = np.where(hit, 1.0 - rng.uniform(0.05, 0.2, (T, L)), 1.0)
        yield_ = rng.normal(1.0, 0.004, (T, L))
        supplier_jitter = (rng.random((T, C)) < 0.08).astype(int)
        count_noise = rng.normal(1.0, 0.01, (T, R, P))
        comp_count_noise = rng.normal(1.0, 0.01, (T, C))
        late_post = rng.random((T, K, P)) < 0.02
        missing_row = rng.random((T, R, P)) < 0.003
        return cls(demand, line_avail, yield_, supplier_jitter, count_noise, comp_count_noise, late_post, missing_row)


@dataclass
class Scenario:
    """Time-varying knobs. Neutral by default; interventions edit them."""

    demand_mult: np.ndarray  # [T, K, P] true demand multiplier
    forecast_mult: np.ndarray  # [T, R, P] applied to the forecast published at cycle week t
    supplier_delay: np.ndarray  # [T+PAD, S] extra weeks for deliveries due to arrive at week t
    quality_hold: np.ndarray  # [T+PAD, C] weeks a delivery arriving at week t is quarantined
    line_avail: np.ndarray  # [T, L]
    yield_mult: np.ndarray  # [T, L]
    labour: np.ndarray  # [T, plants]
    lane_delay: np.ndarray  # [T, plants, R] extra transit weeks for transfers shipped at week t
    planning_lead: np.ndarray  # [T, C] lead time in master data, used by purchasing
    safety_weeks: np.ndarray  # [T, P] master data DC safety stock in weeks of cover
    master_data_changes: list[dict] = field(default_factory=list)
    # phase 4 (ADR-026). All neutral by default, so v1 cases are unchanged.
    # Planned promotions added on top of the company calendar: known to planning (expected uplift) and
    # delivering `actual` uplift. {start_week, weeks, family, region, uplift, actual}
    extra_promos: list[dict] = field(default_factory=list)
    # Actual uplift of the company calendar's promotions, by family index, when it differs from the plan.
    promo_actual_uplift: dict = field(default_factory=dict)
    # Seasonal amplitude planning believes in, by family index, when it differs from the true one.
    known_season_amp: dict = field(default_factory=dict)

    @classmethod
    def neutral(cls, company: Company, T: int = T_WEEKS) -> Scenario:
        K, P, L, C, R = company.K, company.P, company.L, company.C, company.R
        S = len(company.supplier_lead)
        n_plants = int(company.line_plant.max()) + 1
        planning_lead = np.tile(company.supplier_lead[company.component_supplier].astype(float), (T, 1))
        return cls(
            demand_mult=np.ones((T, K, P)),
            forecast_mult=np.ones((T, R, P)),
            supplier_delay=np.zeros((T + PAD, S), dtype=int),
            quality_hold=np.zeros((T + PAD, C), dtype=int),
            line_avail=np.ones((T, L)),
            yield_mult=np.ones((T, L)),
            labour=np.ones((T, n_plants)),
            lane_delay=np.zeros((T, n_plants, R), dtype=int),
            planning_lead=planning_lead,
            safety_weeks=np.tile(company.safety_weeks, (T, 1)),
        )


def known_multiplier(company: Company, weeks: np.ndarray, scenario: Scenario | None = None) -> np.ndarray:
    """[len(weeks), R, P] demand shape the planners know about: seasonality and communicated promotions."""
    weeks = np.asarray(weeks)
    season_f = company.season(weeks)
    if scenario is not None and scenario.known_season_amp:
        w = np.asarray(weeks, dtype=float)
        for f, amp in scenario.known_season_amp.items():
            season_f[:, f] = 1.0 + amp * np.sin(2 * np.pi * (w - company.family_season_phase[f]) / 52)
    season = season_f[:, company.product_family]  # [W, P]
    mult = np.repeat(season[:, None, :], company.R, axis=1)
    promos = list(company.promo_calendar) + (list(scenario.extra_promos) if scenario is not None else [])
    for promo in promos:
        for i, w in enumerate(weeks):
            if promo["start_week"] <= w < promo["start_week"] + promo["weeks"]:
                cols = company.product_family == promo["family"]
                mult[i, promo["region"], cols] *= 1 + promo["uplift"]
    return mult


def true_demand(company: Company, noise: Noise, scenario: Scenario, T: int = T_WEEKS) -> np.ndarray:
    weeks = np.arange(T)
    fam = company.product_family
    trend = company.trend(weeks)[:, fam]  # [T, P]
    season = company.season(weeks)[:, fam]
    promo = np.ones((T, company.R, company.P))
    for p in company.promo_calendar:
        cols = fam == p["family"]
        s, n = p["start_week"], p["weeks"]
        promo[s : s + n, p["region"], cols] *= 1 + scenario.promo_actual_uplift.get(p["family"], p["uplift"])
        promo[s + n : s + n + 2, p["region"], cols] *= 0.88  # post-promo dip, not planned for
    for p in scenario.extra_promos:
        cols = fam == p["family"]
        s, n = p["start_week"], p["weeks"]
        promo[s : s + n, p["region"], cols] *= 1 + p["actual"]
        promo[s + n : s + n + 2, p["region"], cols] *= 0.88
    promo_k = promo[:, company.customer_region, :]  # [T, K, P]
    d = company.base_demand[None] * (trend * season)[:, None, :] * promo_k * noise.demand * scenario.demand_mult
    return d


def simulate(company: Company, noise: Noise, scenario: Scenario, T: int = T_WEEKS) -> dict:
    K, P, L, C, R = company.K, company.P, company.L, company.C, company.R
    region_of = company.customer_region
    plant_of_product = company.product_plant()
    Rm = company.region_matrix()  # [K, R]
    # transit weeks from each product's plant to each region, and the average used for planning
    transit_weeks = company.lane_transit[plant_of_product].T.astype(float)  # [R, P]
    pipeline_weeks = transit_weeks.mean(axis=0)  # [P]

    demand = true_demand(company, noise, scenario, T)  # [T, K, P]
    known = known_multiplier(company, np.arange(T + FORECAST_HORIZON + 8), scenario)  # [T+.., R, P]
    base_regional = np.einsum("kp,kr->rp", company.base_demand, Rm)  # [R, P]

    # --- state -------------------------------------------------------------------------------
    dc_inv = company.safety_weeks[None, :] * base_regional * known[0] * 1.0
    dc_arrivals = np.zeros((T + PAD, R, P))
    comp_inv = np.zeros(C)
    comp_arrivals = np.zeros((T + PAD, C))  # usable quantity arriving per week
    comp_release = np.zeros((T + PAD, C))  # quarantined stock released per week
    comp_on_hold = np.zeros(C)
    on_order = np.zeros(C)
    due_by_week: dict[int, list[dict]] = {}
    plan_prod = np.zeros((T + FORECAST_HORIZON + 8, P))
    forecast_latest = np.zeros((T + FORECAST_HORIZON + 8, R, P))

    # initial component stock: 3 weeks of usage
    est_usage = (base_regional.sum(axis=0) @ company.bom)
    comp_inv[:] = 3 * est_usage

    # --- records ------------------------------------------------------------------------------
    rec = {
        "orders": np.zeros((T, K, P)),
        "shipped": np.zeros((T, K, P)),
        "dc_inv": np.zeros((T, R, P)),
        "comp_inv": np.zeros((T, C)),
        "comp_hold": np.zeros((T, C)),
        "planned": np.zeros((T, P)),
        "produced": np.zeros((T, P)),
        "good": np.zeros((T, P)),
        "line_hours": np.zeros((T, L)),
        "forecasts": [],  # (cycle, week, [R, P]) final consensus forecast
        "forecasts_stat": [],  # (cycle, week, [R, P]) statistical forecast, before overrides
        "plans": [],  # (cycle, week, p, qty)
        "pos": [],  # purchase orders
        "transfers": [],  # (ship_week, arrival_week, plant, r, p, qty)
    }

    for t in range(T):
        # ---- S&OP cycle: publish forecast and production plan --------------------------------
        if t % CYCLE_WEEKS == 0:
            if t >= 8:
                # planners only see recorded orders, deseasonalised with the shape they know
                ro = np.einsum("tkp,kr->trp", rec["orders"][t - 8 : t], Rm)
                level = ro.sum(axis=0) / known[t - 8 : t].sum(axis=0)
            else:
                level = base_regional
            weeks = np.arange(t, t + FORECAST_HORIZON)
            stat = level[None] * known[weeks]
            fc = stat * scenario.forecast_mult[t][None]
            forecast_latest[weeks] = fc
            for i, w in enumerate(weeks):
                rec["forecasts"].append((t, int(w), fc[i]))
                rec["forecasts_stat"].append((t, int(w), stat[i]))

            # production plan for the 4 cycle weeks; the rest of the horizon is an estimate for MRP
            sw = scenario.safety_weeks[t]
            cycle_demand = fc[:CYCLE_WEEKS].sum(axis=(0, 1))  # [P]
            next_weekly = fc[CYCLE_WEEKS : 2 * CYCLE_WEEKS].sum(axis=1).mean(axis=0)  # [P]
            target_end = (sw + pipeline_weeks) * next_weekly  # on-hand cover plus stock in transit
            in_transit = dc_arrivals[t:].sum(axis=(0, 1))
            position = dc_inv.sum(axis=0) + in_transit
            need = np.maximum(0.0, cycle_demand + target_end - position)
            weekly = need / CYCLE_WEEKS
            for line in range(L):
                cols = company.product_line == line
                tot = weekly[cols].sum()
                if tot > company.line_capacity[line]:
                    weekly[cols] *= company.line_capacity[line] / tot
            plan_prod[t : t + CYCLE_WEEKS] = weekly
            plan_prod[t + CYCLE_WEEKS : t + FORECAST_HORIZON] = fc[CYCLE_WEEKS:].sum(axis=1)
            for w in range(t, t + CYCLE_WEEKS):
                rec["plans"].append((t, w, weekly.copy()))

        # ---- component receipts ----------------------------------------------------------------
        comp_inv += comp_arrivals[t] + comp_release[t]
        comp_on_hold -= comp_release[t]
        for po in due_by_week.pop(t, []):  # received this week, usable or quarantined
            on_order[po["component"]] -= po["qty"]
            if po["hold_weeks"]:
                comp_on_hold[po["component"]] += po["qty"]

        # ---- purchasing (order-up-to on inventory position, using master-data lead time) ------
        for c in range(C):
            lead_plan = int(round(scenario.planning_lead[t, c]))
            horizon = plan_prod[t : t + lead_plan + 3]
            usage = float((horizon @ company.bom[:, c]).mean()) if len(horizon) else 0.0
            target = (lead_plan + company.component_safety_weeks) * usage
            position = comp_inv[c] + on_order[c] + comp_on_hold[c]
            qty = target - position
            if qty <= 0:
                continue
            qty = float(np.ceil(max(qty, company.moq[c]) / 100.0) * 100)
            s = company.component_supplier[c]
            due = t + int(company.supplier_lead[s]) + int(noise.supplier_jitter[t, c])
            arrival = due + int(scenario.supplier_delay[min(due, T + PAD - 1), s])
            hold = int(scenario.quality_hold[min(arrival, T + PAD - 1), c])
            on_order[c] += qty
            rec["pos"].append(
                {
                    "order_week": t,
                    "component": c,
                    "supplier": int(s),
                    "qty": qty,
                    "promised_week": t + lead_plan,
                    "arrival_week": arrival,
                    "hold_weeks": hold,
                }
            )
            due_by_week.setdefault(arrival, []).append(rec["pos"][-1])
            if arrival < T + PAD:
                if hold:
                    release = min(arrival + hold, T + PAD - 1)
                    comp_release[release, c] += qty  # received at `arrival`, usable only on release
                else:
                    comp_arrivals[arrival, c] += qty

        # ---- production --------------------------------------------------------------------------
        planned = plan_prod[t].copy()
        rec["planned"][t] = planned
        plant_of_line = company.line_plant
        avail = scenario.line_avail[t] * noise.line_avail[t] * scenario.labour[t][plant_of_line]
        cap = company.line_capacity * avail
        prod = planned.copy()
        for line in range(L):
            cols = company.product_line == line
            tot = prod[cols].sum()
            if tot > cap[line]:
                prod[cols] *= cap[line] / tot
        req = prod @ company.bom  # [C]
        ratio = np.where(req > 0, np.minimum(1.0, comp_inv / np.maximum(req, 1e-9)), 1.0)
        factor = np.ones(P)
        for p in range(P):
            used = company.bom[p] > 0
            factor[p] = ratio[used].min()
        prod *= factor
        comp_inv -= prod @ company.bom
        comp_inv = np.maximum(comp_inv, 0.0)
        yld = BASE_YIELD * scenario.yield_mult[t] * noise.yield_[t]
        good = prod * yld[company.product_line]
        rec["produced"][t] = prod
        rec["good"][t] = good
        rec["line_hours"][t] = company.line_hours * avail

        # ---- distribution to regional DCs ----------------------------------------------------------
        fc_now = forecast_latest[t]  # [R, P]
        sw = scenario.safety_weeks[t]
        transit = dc_arrivals[t + 1 :].sum(axis=0)
        target = (sw[None] + transit_weeks) * fc_now
        need = np.maximum(0.0, target - (dc_inv + transit)) + fc_now
        share = need / np.maximum(need.sum(axis=0, keepdims=True), 1e-9)
        for p in range(P):
            if good[p] <= 0:
                continue
            plant = plant_of_product[p]
            for r in range(R):
                q = good[p] * share[r, p]
                if q <= 0:
                    continue
                arr = t + int(company.lane_transit[plant, r]) + int(scenario.lane_delay[t, plant, r])
                if arr < T + PAD:
                    dc_arrivals[arr, r, p] += q
                rec["transfers"].append((t, arr, int(plant), r, p, q))

        # ---- customer orders and fulfilment ---------------------------------------------------------
        dc_inv = dc_inv + dc_arrivals[t]
        orders = demand[t]
        reg_orders = np.einsum("kp,kr->rp", orders, Rm)
        reg_ship = np.minimum(reg_orders, dc_inv)
        fill = np.where(reg_orders > 0, reg_ship / np.maximum(reg_orders, 1e-9), 1.0)
        shipped = orders * fill[region_of]
        dc_inv = dc_inv - reg_ship
        rec["orders"][t] = orders
        rec["shipped"][t] = shipped
        rec["dc_inv"][t] = dc_inv
        rec["comp_inv"][t] = comp_inv
        rec["comp_hold"][t] = comp_on_hold

    rec["demand_true"] = demand
    return rec

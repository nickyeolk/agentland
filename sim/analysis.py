"""S&OP KPIs, the alert that triggers an investigation, and twin-run comparison for the answer key."""

from __future__ import annotations

import numpy as np

from sim.company import FAMILIES, REGIONS, Company
from sim.engine import CYCLE_WEEKS, T_WEEKS

HISTORY_CYCLES = range(52, 100, CYCLE_WEEKS)


def cycle_kpis(co: Company, rec: dict) -> dict:
    """Per cycle, region and family: sales plan (published forecast), orders, shipments.

    Returns arrays shaped [n_cycles, R, F] plus the list of cycle start weeks.
    """
    cycles = list(range(0, T_WEEKS, CYCLE_WEEKS))
    F = len(FAMILIES)
    fam_m = np.zeros((co.P, F))
    fam_m[np.arange(co.P), co.product_family] = 1.0
    Rm = co.region_matrix()
    published = {}
    for c, w, fc in rec["forecasts"]:
        if c <= w < c + CYCLE_WEEKS:
            published.setdefault(c, np.zeros((co.R, co.P)))
            published[c] += fc
    plan = np.zeros((len(cycles), co.R, F))
    orders = np.zeros_like(plan)
    shipped = np.zeros_like(plan)
    revenue_plan = np.zeros_like(plan)
    revenue = np.zeros_like(plan)
    for i, c in enumerate(cycles):
        plan[i] = published[c] @ fam_m
        revenue_plan[i] = (published[c] * co.price[None]) @ fam_m
        o = np.einsum("tkp,kr->rp", rec["orders"][c : c + CYCLE_WEEKS], Rm)
        s = np.einsum("tkp,kr->rp", rec["shipped"][c : c + CYCLE_WEEKS], Rm)
        orders[i] = o @ fam_m
        shipped[i] = s @ fam_m
        revenue[i] = (s * co.price[None]) @ fam_m
    return {
        "cycles": cycles,
        "plan": plan,
        "orders": orders,
        "shipped": shipped,
        "revenue_plan": revenue_plan,
        "revenue": revenue,
        "gap_pct": (shipped - plan) / np.maximum(plan, 1e-9),
        "orders_gap_pct": (orders - plan) / np.maximum(plan, 1e-9),
        "fill_rate": shipped / np.maximum(orders, 1e-9),
    }


def make_alert(co: Company, kpis: dict, cycle_week: int = 100, sides: tuple[str, ...] | list[str] = ("short",)) -> dict:
    """The S&OP exception that starts an investigation: the region x family cell that deviated furthest from plan
    in the analysis cycle, relative to its own history.

    sides: "short" = shipments below plan (v1); "over" = orders above plan, the lost-sales side (phase 4).
    """
    i = kpis["cycles"].index(cycle_week)
    hist_idx = [kpis["cycles"].index(c) for c in HISTORY_CYCLES]
    candidates = []
    if "short" in sides:
        g = kpis["gap_pct"]
        mu, sd = g[hist_idx].mean(axis=0), g[hist_idx].std(axis=0) + 0.01
        z = (g[i] - mu) / sd
        r, f = np.unravel_index(np.argmin(z), z.shape)
        candidates.append((-float(z[r, f]), "shipments_vs_sales_plan", g, r, f, float(z[r, f])))
    if "over" in sides:
        g = kpis["orders_gap_pct"]
        mu, sd = g[hist_idx].mean(axis=0), g[hist_idx].std(axis=0) + 0.01
        z = (g[i] - mu) / sd
        r, f = np.unravel_index(np.argmax(z), z.shape)
        candidates.append((float(z[r, f]), "orders_vs_sales_plan", g, r, f, float(z[r, f])))
    _, metric, g, r, f, zval = max(candidates, key=lambda c: c[0])
    return {
        "cycle_week": cycle_week,
        "weeks": [cycle_week, cycle_week + CYCLE_WEEKS - 1],
        "region": REGIONS[r],
        "family": FAMILIES[f],
        "metric": metric,
        "plan_units": round(float(kpis["plan"][i, r, f]), 0),
        "shipped_units": round(float(kpis["shipped"][i, r, f]), 0),
        "gap_pct": round(float(g[i, r, f]) * 100, 1),
        "revenue_gap": round(float(kpis["revenue"][i, r, f] - kpis["revenue_plan"][i, r, f]), 0),
        "z_score": round(zval, 2),
        "_cell": (int(r), int(f)),
        "_metric_key": "gap_pct" if metric == "shipments_vs_sales_plan" else "orders_gap_pct",
    }


def affected_cells(kpis_f: dict, kpis_cf: dict, cycle_week: int = 100, threshold: float = 0.03) -> list[dict]:
    i = kpis_f["cycles"].index(cycle_week)
    delta = kpis_f["gap_pct"][i] - kpis_cf["gap_pct"][i]
    out = []
    for r in range(delta.shape[0]):
        for f in range(delta.shape[1]):
            if abs(delta[r, f]) >= threshold:
                out.append(
                    {
                        "region": REGIONS[r],
                        "family": FAMILIES[f],
                        "effect_pct_points": round(float(delta[r, f]) * 100, 1),
                    }
                )
    return sorted(out, key=lambda x: x["effect_pct_points"])


def _top_diffs(a: np.ndarray, b: np.ndarray, labels: list[list[str]], top: int = 5, rel_floor: float = 1.0):
    """Largest absolute differences between two arrays, labelled by axis."""
    d = a - b
    flat = np.argsort(-np.abs(d), axis=None)[:top]
    out = []
    for idx in flat:
        pos = np.unravel_index(idx, d.shape)
        if abs(d[pos]) < rel_floor:
            continue
        out.append(
            {
                "key": "/".join(labels[ax][p] for ax, p in enumerate(pos)),
                "factual": round(float(a[pos]), 1),
                "counterfactual": round(float(b[pos]), 1),
            }
        )
    return out


def evidence_diff(co: Company, f: dict, cf: dict, from_week: int = 84) -> dict:
    """Where the root cause left traces: twin-run differences per observed table (true values)."""
    w = slice(from_week, T_WEEKS)
    weeks = [f"wk{x}" for x in range(from_week, T_WEEKS)]
    Rm = co.region_matrix()
    out = {}

    reg = lambda x: np.einsum("tkp,kr->trp", x[w], Rm)  # noqa: E731
    out["sales_orders.ordered"] = _top_diffs(reg(f["orders"]), reg(cf["orders"]), [weeks, REGIONS, co.products])
    out["sales_orders.shipped"] = _top_diffs(reg(f["shipped"]), reg(cf["shipped"]), [weeks, REGIONS, co.products])
    out["inventory"] = _top_diffs(f["dc_inv"][w], cf["dc_inv"][w], [weeks, REGIONS, co.products])
    out["component_inventory"] = _top_diffs(f["comp_inv"][w], cf["comp_inv"][w], [weeks, co.components])
    out["production_actual.produced"] = _top_diffs(f["produced"][w], cf["produced"][w], [weeks, co.products])
    out["production_actual.line_hours"] = _top_diffs(
        f["line_hours"][w], cf["line_hours"][w], [weeks, co.lines], rel_floor=0.5
    )

    def po_lateness(rec):
        m = np.zeros((T_WEEKS, co.C))
        for po in rec["pos"]:
            if from_week <= po["arrival_week"] < T_WEEKS:
                m[po["arrival_week"], po["component"]] += max(0, po["arrival_week"] - po["promised_week"]) + po[
                    "hold_weeks"
                ]
        return m[w]

    out["supplier_deliveries.weeks_late_or_held"] = _top_diffs(
        po_lateness(f), po_lateness(cf), [weeks, co.components], rel_floor=0.5
    )

    def fc(rec):
        m = np.zeros((T_WEEKS, co.R, co.P))
        for c, wk, arr in rec["forecasts"]:
            if c == wk and wk < T_WEEKS:
                m[wk] = arr
        return m[w]

    out["forecast"] = _top_diffs(fc(f), fc(cf), [weeks, REGIONS, co.products])
    return {k: v for k, v in out.items() if v}


def forecast_error(co: Company, rec: dict, first_week: int = 52, last_week: int = T_WEEKS - 1,
                   layer: str = "forecasts") -> dict:
    """Forecast error at region x family x week (phase 4, ADR-028).

    For each week w, the forecast is the one published at the latest cycle on or before week w-1 (a lag of 1-4
    weeks), compared with what customers ordered that week. WMAPE = sum |forecast - orders| / sum orders;
    bias = sum (forecast - orders) / sum orders. `layer` is "forecasts" (final) or "forecasts_stat".
    """
    F = len(FAMILIES)
    fam_m = np.zeros((co.P, F))
    fam_m[np.arange(co.P), co.product_family] = 1.0
    Rm = co.region_matrix()
    by_cw = {(c, w): fc for c, w, fc in rec[layer]}
    weeks = list(range(first_week, last_week + 1))
    fc = np.stack([by_cw[((w - 1) // CYCLE_WEEKS * CYCLE_WEEKS, w)] @ fam_m for w in weeks])  # [W, R, F]
    od = np.stack([Rm.T @ rec["orders"][w] @ fam_m for w in weeks])
    err = fc - od

    def stats(e, o):
        tot = max(float(o.sum()), 1e-9)
        return {"wmape": float(np.abs(e).sum() / tot), "bias": float(e.sum() / tot)}

    return {
        **stats(err, od),
        "by_family": {FAMILIES[f]: stats(err[:, :, f], od[:, :, f]) for f in range(F)},
        "by_region": {REGIONS[r]: stats(err[:, r, :], od[:, r, :]) for r in range(co.R)},
        "weeks": [first_week, last_week],
    }

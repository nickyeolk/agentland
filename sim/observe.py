"""The observation layer: what the company's systems would show, written to SQLite.

`observed.sqlite` is the only thing an investigator (agent or pipeline) may read. The simulator's
truth, the interventions and the answer key go to `internal.sqlite`, which the agent's tools never
open (ADR-006).

Observation noise (inventory count error, late-posted shipments, missing snapshot rows) comes from
the pre-drawn `Noise`, so twin runs get identical noise.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import numpy as np

from sim.company import FAMILIES, PLANTS, REGIONS, SUPPLIERS, Company
from sim.engine import T_WEEKS, Noise, Scenario

OBSERVED_SCHEMA = """
CREATE TABLE products (product TEXT PRIMARY KEY, family TEXT, unit_price REAL, line TEXT, plant TEXT);
CREATE TABLE customers (customer TEXT PRIMARY KEY, region TEXT, segment TEXT);
CREATE TABLE suppliers (supplier TEXT PRIMARY KEY);
CREATE TABLE components (component TEXT PRIMARY KEY, supplier TEXT);
CREATE TABLE bom (product TEXT, component TEXT, qty_per_unit REAL);
CREATE TABLE lines (line TEXT PRIMARY KEY, plant TEXT, capacity_units_per_week REAL, nominal_hours_per_week REAL);
CREATE TABLE lanes (plant TEXT, region TEXT, standard_transit_weeks INTEGER);
CREATE TABLE promotions (start_week INTEGER, end_week INTEGER, region TEXT, family TEXT, expected_uplift_pct REAL);
CREATE TABLE master_data_history (valid_from_week INTEGER, entity_type TEXT, entity_id TEXT, attribute TEXT,
    value REAL, changed_by TEXT);
CREATE TABLE sales_orders (week INTEGER, customer TEXT, region TEXT, product TEXT, ordered_qty INTEGER,
    shipped_qty INTEGER, posted_week INTEGER);
CREATE TABLE forecast (cycle_week INTEGER, week INTEGER, region TEXT, product TEXT, forecast_qty INTEGER);
CREATE TABLE production_plan (cycle_week INTEGER, week INTEGER, line TEXT, product TEXT, planned_qty INTEGER);
CREATE TABLE production_actual (week INTEGER, line TEXT, product TEXT, planned_qty INTEGER, produced_qty INTEGER,
    good_qty INTEGER);
CREATE TABLE line_status (week INTEGER, line TEXT, hours_available REAL, hours_nominal REAL);
CREATE TABLE inventory (week INTEGER, region TEXT, product TEXT, on_hand_qty INTEGER);
CREATE TABLE component_inventory (week INTEGER, component TEXT, on_hand_qty INTEGER, on_hold_qty INTEGER);
CREATE TABLE purchase_orders (po_id TEXT PRIMARY KEY, order_week INTEGER, supplier TEXT, component TEXT,
    qty INTEGER, promised_week INTEGER);
CREATE TABLE supplier_deliveries (po_id TEXT, received_week INTEGER, qty_received INTEGER, qc_status TEXT,
    released_week INTEGER);
CREATE TABLE transfers (ship_week INTEGER, from_plant TEXT, to_region TEXT, product TEXT, qty INTEGER,
    arrival_week INTEGER);
CREATE TABLE sop_alerts (cycle_week INTEGER, first_week INTEGER, last_week INTEGER, region TEXT, family TEXT,
    metric TEXT, plan_units REAL, shipped_units REAL, gap_pct REAL, revenue_gap REAL);
CREATE TABLE documents (doc_id TEXT PRIMARY KEY, week INTEGER, doc_type TEXT, author TEXT, subject TEXT, body TEXT);
CREATE INDEX ix_so ON sales_orders (week, region, product);
CREATE INDEX ix_fc ON forecast (cycle_week, region, product);
CREATE INDEX ix_inv ON inventory (week, region, product);
CREATE INDEX ix_pa ON production_actual (week, line, product);
"""

V2_SCHEMA = """
CREATE TABLE investigation_request (kind TEXT, question TEXT, first_week INTEGER, last_week INTEGER, scope TEXT,
    metric TEXT, value REAL);
CREATE TABLE forecast_statistical (cycle_week INTEGER, week INTEGER, region TEXT, product TEXT, forecast_qty INTEGER);
CREATE INDEX ix_fcs ON forecast_statistical (cycle_week, region, product);
"""

INTERNAL_SCHEMA = """
CREATE TABLE manifest (json TEXT);
CREATE TABLE answer_key (json TEXT);
CREATE TABLE alert (json TEXT);
CREATE TABLE evidence (json TEXT);
CREATE TABLE red_herrings (json TEXT);
CREATE TABLE kpis (run TEXT, cycle_week INTEGER, region TEXT, family TEXT, plan REAL, orders REAL, shipped REAL,
    gap_pct REAL, fill_rate REAL);
CREATE TABLE weekly (run TEXT, week INTEGER, region TEXT, orders REAL, shipped REAL, dc_inventory REAL);
"""


def _connect_new(path: Path, schema: str) -> sqlite3.Connection:
    if path.exists():
        path.unlink()
    con = sqlite3.connect(path)
    con.executescript(schema)
    return con


def write_observed(
    path: Path,
    co: Company,
    rec: dict,
    scenario: Scenario,
    noise: Noise,
    alert: dict | None,
    documents: list[dict],
    extras: dict | None = None,
) -> None:
    """extras (phase 4 cases only): {"request": {...}} adds the investigation_request and forecast_statistical
    tables. v1 cases are written exactly as before."""
    con = _connect_new(path, OBSERVED_SCHEMA)
    if extras is not None:
        con.executescript(V2_SCHEMA)
    T = T_WEEKS
    ins = lambda table, rows: con.executemany(  # noqa: E731
        f"INSERT INTO {table} VALUES ({','.join('?' * len(rows[0]))})", rows
    ) if rows else None

    plant_of_product = co.product_plant()
    ins("products", [(p, FAMILIES[co.product_family[i]], float(co.price[i]), co.lines[co.product_line[i]],
                      PLANTS[plant_of_product[i]]) for i, p in enumerate(co.products)])
    ins("customers", [(c, REGIONS[co.customer_region[k]], co.customer_segment[k]) for k, c in enumerate(co.customers)])
    ins("suppliers", [(s,) for s in SUPPLIERS])
    ins("components", [(c, SUPPLIERS[co.component_supplier[i]]) for i, c in enumerate(co.components)])
    ins("bom", [(co.products[p], co.components[c], float(co.bom[p, c]))
                for p in range(co.P) for c in range(co.C) if co.bom[p, c] > 0])
    ins("lines", [(ln, PLANTS[co.line_plant[i]], float(co.line_capacity[i]), float(co.line_hours[i]))
                  for i, ln in enumerate(co.lines)])
    ins("lanes", [(PLANTS[a], REGIONS[r], int(co.lane_transit[a, r]))
                  for a in range(co.lane_transit.shape[0]) for r in range(co.R)])
    ins("promotions", [(p["start_week"], p["start_week"] + p["weeks"] - 1, REGIONS[p["region"]], FAMILIES[p["family"]],
                        p["uplift"] * 100) for p in list(co.promo_calendar) + list(scenario.extra_promos)
                       if p["start_week"] < T])

    md = []
    for c in range(co.C):
        md.append((0, "component", co.components[c], "lead_time_weeks",
                   float(co.supplier_lead[co.component_supplier[c]]), "initial_load"))
        md.append((0, "component", co.components[c], "min_order_qty", float(co.moq[c]), "initial_load"))
    for p in range(co.P):
        md.append((0, "product", co.products[p], "safety_stock_weeks", float(co.safety_weeks[p]), "initial_load"))
    for ch in scenario.master_data_changes:
        md.append((ch["week"], ch["entity_type"], ch["entity_id"], ch["attribute"], float(ch["new"]), ch["changed_by"]))
    ins("master_data_history", md)

    # sales ledger, with late posting from the noise mask
    rows = []
    orders, shipped = rec["orders"], rec["shipped"]
    for t in range(T):
        ks, ps = np.nonzero(orders[t] > 0.5)
        for k, p in zip(ks, ps, strict=True):
            late = bool(noise.late_post[t, k, p])
            posted = t + 1 if late else t
            ship = int(round(shipped[t, k, p]))
            if posted >= T:  # not posted yet at the time of the investigation
                rows.append((t, co.customers[k], REGIONS[co.customer_region[k]], co.products[p],
                             int(round(orders[t, k, p])), None, None))
            else:
                rows.append((t, co.customers[k], REGIONS[co.customer_region[k]], co.products[p],
                             int(round(orders[t, k, p])), ship, posted))
    ins("sales_orders", rows)

    ins("forecast", [(c, w, REGIONS[r], co.products[p], int(round(fc[r, p])))
                     for c, w, fc in rec["forecasts"] for r in range(co.R) for p in range(co.P)])
    ins("production_plan", [(c, w, co.lines[co.product_line[p]], co.products[p], int(round(q[p])))
                            for c, w, q in rec["plans"] if w < T for p in range(co.P)])
    ins("production_actual", [(t, co.lines[co.product_line[p]], co.products[p], int(round(rec["planned"][t, p])),
                               int(round(rec["produced"][t, p])), int(round(rec["good"][t, p])))
                              for t in range(T) for p in range(co.P)])
    ins("line_status", [(t, co.lines[ln], round(float(rec["line_hours"][t, ln]), 1), float(co.line_hours[ln]))
                        for t in range(T) for ln in range(co.L)])
    ins("inventory", [(t, REGIONS[r], co.products[p], int(round(rec["dc_inv"][t, r, p] * noise.count_noise[t, r, p])))
                      for t in range(T) for r in range(co.R) for p in range(co.P) if not noise.missing_row[t, r, p]])
    ins("component_inventory", [(t, co.components[c], int(round(rec["comp_inv"][t, c] * noise.comp_count_noise[t, c])),
                                 int(round(rec["comp_hold"][t, c]))) for t in range(T) for c in range(co.C)])

    pos, dels = [], []
    for i, po in enumerate(rec["pos"]):
        if po["order_week"] >= T:
            continue
        pid = f"PO-{i + 1:05d}"
        pos.append((pid, po["order_week"], SUPPLIERS[po["supplier"]], co.components[po["component"]], int(po["qty"]),
                    po["promised_week"]))
        if po["arrival_week"] < T:
            held = po["hold_weeks"] > 0
            release = po["arrival_week"] + po["hold_weeks"]
            dels.append((pid, po["arrival_week"], int(po["qty"]), "hold" if held and release >= T else
                         "released_after_hold" if held else "accepted", release if release < T else None))
    ins("purchase_orders", pos)
    ins("supplier_deliveries", dels)

    agg: dict[tuple, float] = {}
    for ship_w, arr_w, plant, r, p, q in rec["transfers"]:
        if ship_w < T:
            key = (ship_w, PLANTS[plant], REGIONS[r], co.products[p], arr_w if arr_w < T else None)
            agg[key] = agg.get(key, 0.0) + q
    ins("transfers", [(k[0], k[1], k[2], k[3], int(round(v)), k[4]) for k, v in agg.items() if v >= 0.5])

    if alert is not None:
        ins("sop_alerts", [(alert["cycle_week"], alert["weeks"][0], alert["weeks"][1], alert["region"],
                            alert["family"], alert["metric"], alert["plan_units"], alert["shipped_units"],
                            alert["gap_pct"], alert["revenue_gap"])])
    if extras is not None:
        rq = extras["request"]
        ins("investigation_request", [(rq["kind"], rq["question"], rq["first_week"], rq["last_week"], rq["scope"],
                                       rq["metric"], rq["value"])])
        ins("forecast_statistical", [(c, w, REGIONS[r], co.products[p], int(round(fc[r, p])))
                                     for c, w, fc in rec["forecasts_stat"] for r in range(co.R) for p in range(co.P)])
    ins("documents", [(d["doc_id"], d["week"], d["doc_type"], d["author"], d["subject"], d["body"]) for d in documents])
    con.commit()
    con.close()


def write_internal(path: Path, payload: dict, kpis: dict[str, dict], weekly: dict[str, dict], co: Company) -> None:
    con = _connect_new(path, INTERNAL_SCHEMA)
    for table in ("manifest", "answer_key", "alert", "evidence", "red_herrings"):
        con.execute(f"INSERT INTO {table} VALUES (?)", (json.dumps(payload[table], default=_json_default),))
    rows = []
    for run, k in kpis.items():
        for i, c in enumerate(k["cycles"]):
            for r in range(co.R):
                for f in range(len(FAMILIES)):
                    rows.append((run, c, REGIONS[r], FAMILIES[f], float(k["plan"][i, r, f]), float(k["orders"][i, r, f]),
                                 float(k["shipped"][i, r, f]), float(k["gap_pct"][i, r, f]),
                                 float(k["fill_rate"][i, r, f])))
    con.executemany("INSERT INTO kpis VALUES (?,?,?,?,?,?,?,?,?)", rows)
    rows = []
    for run, w in weekly.items():
        for t in range(T_WEEKS):
            for r in range(co.R):
                rows.append((run, t, REGIONS[r], float(w["orders"][t, r]), float(w["shipped"][t, r]),
                             float(w["dc_inv"][t, r])))
    con.executemany("INSERT INTO weekly VALUES (?,?,?,?,?,?)", rows)
    con.commit()
    con.close()


def _json_default(o):
    if isinstance(o, (np.integer,)):
        return int(o)
    if isinstance(o, (np.floating,)):
        return float(o)
    if isinstance(o, tuple):
        return list(o)
    raise TypeError(type(o))


def table_fingerprint(path: Path) -> str:
    """Content hash of every table, independent of insertion order. Used by the determinism check."""
    import hashlib

    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    h = hashlib.sha256()
    for (name,) in con.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"):
        h.update(name.encode())
        for row in sorted(con.execute(f"SELECT * FROM {name}"), key=repr):
            h.update(repr(row).encode())
    con.close()
    return h.hexdigest()

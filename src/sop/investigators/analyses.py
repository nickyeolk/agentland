"""A library of standard S&OP variance analyses over the observed tables.

These are the building blocks of the pipeline variants (ADR-017). Each analysis is a fixed set of
read-only queries through the same `ObservedDB` tool the agent uses, and returns a small table plus a
few headline numbers. None of them reads anything the agent cannot read.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from src.sop.tools import ObservedDB

HIST = (76, 95)  # baseline weeks for "normal"
RECENT = (88, 103)  # weeks examined for the cause


@dataclass
class Ctx:
    db: ObservedDB
    region: str
    family: str
    first_week: int
    last_week: int
    cycle_week: int
    products: list[str] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)
    components: list[str] = field(default_factory=list)

    def q(self, sql: str, *args) -> list[list]:
        # analyses build their SQL from identifiers read from the database itself, never from model output
        for a in args:
            sql = sql.replace("?", _lit(a), 1)
        return self.db.query(sql, max_rows=5000)["rows"]

    def in_list(self, items: list[str]) -> str:
        return "(" + ",".join(_lit(x) for x in items) + ")"


def _lit(v) -> str:
    if isinstance(v, (int, float)):
        return str(v)
    return "'" + str(v).replace("'", "''") + "'"


def context(db: ObservedDB) -> Ctx:
    a = db.query("SELECT cycle_week, first_week, last_week, region, family FROM sop_alerts")["rows"][0]
    ctx = Ctx(db, region=a[3], family=a[4], first_week=a[1], last_week=a[2], cycle_week=a[0])
    ctx.products = [r[0] for r in ctx.q("SELECT product FROM products WHERE family=? ORDER BY product", ctx.family)]
    ctx.lines = [r[0] for r in ctx.q(f"SELECT DISTINCT line FROM products WHERE product IN {ctx.in_list(ctx.products)}")]
    ctx.components = [r[0] for r in ctx.q(
        f"SELECT DISTINCT component FROM bom WHERE product IN {ctx.in_list(ctx.products)} ORDER BY component")]
    return ctx


# -- demand side ---------------------------------------------------------------------------------


def gap_split(ctx: Ctx) -> dict:
    """Shipments minus plan = (orders minus plan) + (shipments minus orders)."""
    P = ctx.in_list(ctx.products)
    plan = ctx.q(f"SELECT SUM(forecast_qty) FROM forecast WHERE cycle_week=? AND week BETWEEN ? AND ? "
                 f"AND region=? AND product IN {P}", ctx.cycle_week, ctx.first_week, ctx.last_week, ctx.region)[0][0]
    o, s, op = ctx.q(f"SELECT SUM(ordered_qty), SUM(shipped_qty), SUM(CASE WHEN shipped_qty IS NOT NULL THEN ordered_qty "
                     f"END) FROM sales_orders WHERE week BETWEEN ? AND ? AND region=? AND product IN {P}",
                     ctx.first_week, ctx.last_week, ctx.region)[0]
    fill = (s or 0) / max(op or 1, 1)
    hist = ctx.q(f"SELECT SUM(shipped_qty)*1.0/SUM(CASE WHEN shipped_qty IS NOT NULL THEN ordered_qty END) "
                 f"FROM sales_orders WHERE week BETWEEN ? AND ? AND region=? AND product IN {P}", *HIST, ctx.region)[0][0]
    shipped_est = o * fill
    return {
        "plan": plan, "orders": o, "shipped": round(shipped_est), "fill_rate": round(fill, 3),
        "hist_fill_rate": round(hist or 1, 3),
        "demand_gap": round(o - plan), "supply_gap": round(shipped_est - o),
        "gap_pct": round((shipped_est - plan) / plan * 100, 1),
        "demand_gap_pct": round((o - plan) / plan * 100, 1),
        "supply_gap_pct": round((shipped_est - o) / plan * 100, 1),
    }


def forecast_revisions(ctx: Ctx) -> dict:
    """How the forecast for the alert weeks changed between cycles, here and in the other regions."""
    P = ctx.in_list(ctx.products)
    rows = ctx.q(f"SELECT region, cycle_week, SUM(forecast_qty) FROM forecast WHERE week BETWEEN ? AND ? "
                 f"AND product IN {P} GROUP BY region, cycle_week ORDER BY region, cycle_week",
                 ctx.first_week, ctx.last_week)
    by = {}
    for r, c, v in rows:
        by.setdefault(r, {})[c] = v
    out = {"by_region": by}
    mine = by.get(ctx.region, {})
    cycles = sorted(mine)
    if len(cycles) >= 2:
        first, last = mine[cycles[0]], mine[cycles[-1]]
        out["revision_pct"] = round((last / first - 1) * 100, 1)
        others = [v[max(v)] / v[min(v)] - 1 for r, v in by.items() if r != ctx.region and len(v) >= 2]
        out["other_regions_revision_pct"] = round(sum(others) / len(others) * 100, 1) if others else None
        # first cycle where the forecast jumped more than 10% over the previous one
        out["jump_cycle"] = next((c for a, c in zip(cycles, cycles[1:], strict=False) if mine[c] > mine[a] * 1.10), None)
    trail = ctx.q(f"SELECT SUM(ordered_qty)/4.0 FROM sales_orders WHERE week BETWEEN ? AND ? AND region=? "
                  f"AND product IN {P}", ctx.first_week - 16, ctx.first_week - 1, ctx.region)[0][0]
    out["plan_vs_trailing_orders_pct"] = round((mine.get(ctx.cycle_week, 0) / max(trail, 1) - 1) * 100, 1)
    return out


def order_pattern(ctx: Ctx) -> dict:
    """Weekly orders against the forecast that was live for that week."""
    P = ctx.in_list(ctx.products)
    rows = ctx.q(f"""SELECT o.week, o.q, f.q FROM
        (SELECT week, SUM(ordered_qty) q FROM sales_orders WHERE region=? AND product IN {P} AND week BETWEEN 80 AND 103
         GROUP BY week) o
        JOIN (SELECT week, SUM(forecast_qty) q FROM forecast WHERE region=? AND product IN {P}
              AND cycle_week = week - (week % 4) GROUP BY week) f ON o.week=f.week ORDER BY o.week""",
                 ctx.region, ctx.region)
    weeks = [{"week": w, "orders": o, "forecast": f, "ratio": round(o / max(f, 1), 2)} for w, o, f in rows]
    spike = [w for w in weeks if w["ratio"] >= 1.25 and w["week"] >= 88]
    out = {"weeks": weeks}
    if spike:
        s = spike[0]["week"]
        after = [w["ratio"] for w in weeks if s + 2 <= w["week"] <= s + 7]
        out.update(spike_week=s, spike_ratio=max(w["ratio"] for w in spike),
                   dip_ratio_after=round(sum(after) / len(after), 2) if after else None)
    promos = ctx.q("SELECT start_week, end_week, expected_uplift_pct FROM promotions WHERE region=? AND family=? "
                   "AND end_week >= 84", ctx.region, ctx.family)
    out["planned_promotions"] = promos
    return out


def customer_mix(ctx: Ctx) -> dict:
    """Each customer's weekly orders for the family: baseline versus the alert weeks."""
    P = ctx.in_list(ctx.products)
    rows = ctx.q(f"""SELECT customer,
          SUM(CASE WHEN week BETWEEN ? AND ? THEN ordered_qty ELSE 0 END)/{HIST[1] - HIST[0] + 1}.0,
          SUM(CASE WHEN week BETWEEN ? AND ? THEN ordered_qty ELSE 0 END)/{ctx.last_week - ctx.first_week + 1}.0
        FROM sales_orders WHERE region=? AND product IN {P} GROUP BY customer""",
                 *HIST, ctx.first_week, ctx.last_week, ctx.region)
    total = sum(r[1] for r in rows) or 1
    total_recent = sum(r[2] for r in rows) or 1
    out = [{"customer": c, "base_per_week": round(b), "recent_per_week": round(n), "share": round(b / total, 3),
            "recent_share": round(n / total_recent, 3),
            "change_pct": round((n / b - 1) * 100, 1) if b else None,
            # units lost beyond what the cell as a whole lost (seasonality moves every customer together)
            "excess_lost_per_week": round(b * total_recent / total - n)}
           for c, b, n in rows]
    out.sort(key=lambda x: -x["excess_lost_per_week"])
    first_low = None
    if out and out[0]["change_pct"] is not None and out[0]["change_pct"] < -50:
        c = out[0]["customer"]
        wk = ctx.q(f"SELECT week, SUM(ordered_qty) FROM sales_orders WHERE customer=? AND product IN {P} "
                   f"AND week >= 84 GROUP BY week ORDER BY week", c)
        base = out[0]["base_per_week"]
        first_low = next((w for w, q in wk if q < 0.4 * base), None)
    return {"customers": out[:8], "top_drop_start_week": first_low}


# -- supply side ---------------------------------------------------------------------------------


def dc_inventory(ctx: Ctx) -> dict:
    P = ctx.in_list(ctx.products)
    rows = ctx.q(f"SELECT week, SUM(on_hand_qty) FROM inventory WHERE region=? AND product IN {P} "
                 f"AND week BETWEEN 76 AND 103 GROUP BY week ORDER BY week", ctx.region)
    base = [v for w, v in rows if HIST[0] <= w <= HIST[1]]
    b = sum(base) / max(len(base), 1)
    recent = [v for w, v in rows if w >= ctx.first_week - 4]
    return {"weekly": rows[-12:], "baseline": round(b), "recent_min_vs_base_pct":
            round((min(recent) / max(b, 1) - 1) * 100, 1) if recent else None}


def transfers_transit(ctx: Ctx) -> dict:
    """Transit time of transfers into the alert region, by source plant, against the lane standard."""
    rows = ctx.q("""SELECT t.from_plant, t.ship_week, AVG(COALESCE(t.arrival_week, 104) - t.ship_week), l.standard_transit_weeks
        FROM transfers t JOIN lanes l ON l.plant=t.from_plant AND l.region=t.to_region
        WHERE t.to_region=? AND t.ship_week BETWEEN 84 AND 101 GROUP BY t.from_plant, t.ship_week
        ORDER BY t.from_plant, t.ship_week""", ctx.region)
    out = {}
    for plant, wk, transit, std in rows:
        d = out.setdefault(plant, {"standard": std, "late_weeks": [], "max_excess": 0.0})
        excess = transit - std
        if excess >= 1:
            d["late_weeks"].append(wk)
        d["max_excess"] = max(d["max_excess"], round(excess, 1))
    return out


def production_vs_plan(ctx: Ctx) -> dict:
    rows = ctx.q(f"""SELECT line, SUM(planned_qty), SUM(produced_qty), SUM(good_qty) FROM production_actual
        WHERE week BETWEEN ? AND ? AND line IN {ctx.in_list(ctx.lines)} GROUP BY line""", RECENT[0], RECENT[1])
    base = {r[0]: r[2] / max(r[1], 1) for r in ctx.q(
        "SELECT line, SUM(planned_qty), SUM(produced_qty) FROM production_actual WHERE week BETWEEN ? AND ? "
        "GROUP BY line", *HIST)}
    out = [{"line": ln, "planned": p, "produced": q, "good": g, "attainment": round(q / max(p, 1), 3),
            "base_attainment": round(base.get(ln, 1), 3)} for ln, p, q, g in rows]
    return {"lines": out}


def line_hours(ctx: Ctx, lines: list[str] | None = None) -> dict:
    lines = lines or [r[0] for r in ctx.q("SELECT line FROM lines")]
    rows = ctx.q(f"SELECT line, week, hours_available/hours_nominal FROM line_status WHERE week BETWEEN ? AND ? "
                 f"AND line IN {ctx.in_list(lines)} ORDER BY line, week", *RECENT)
    out = {}
    for ln, wk, a in rows:
        d = out.setdefault(ln, {"low_weeks": [], "min_availability": 1.0, "lost_hours_share": 0.0})
        if a < 0.8:
            d["low_weeks"].append(wk)
        d["min_availability"] = round(min(d["min_availability"], a), 2)
        d["lost_hours_share"] = round(d["lost_hours_share"] + (1 - a) / (RECENT[1] - RECENT[0] + 1), 3)
    plants = {r[0]: r[1] for r in ctx.q("SELECT line, plant FROM lines")}
    return {"lines": out, "plant_of_line": plants}


def component_stock(ctx: Ctx) -> dict:
    """Weeks of cover of each component the family uses, with usage taken from the BOM and production."""
    usage = {r[0]: r[1] for r in ctx.q(
        f"""SELECT b.component, SUM(b.qty_per_unit * a.produced_qty) / {HIST[1] - HIST[0] + 1}.0
        FROM bom b JOIN production_actual a ON a.product=b.product WHERE a.week BETWEEN ? AND ?
        GROUP BY b.component""", *HIST)}
    rows = ctx.q(f"SELECT component, week, on_hand_qty, on_hold_qty FROM component_inventory WHERE week BETWEEN ? AND ? "
                 f"AND component IN {ctx.in_list(ctx.components)} ORDER BY component, week", *RECENT)
    out = {}
    for c, wk, oh, hold in rows:
        cover = oh / max(usage.get(c, 1), 1)
        d = out.setdefault(c, {"min_cover_weeks": 99.0, "short_weeks": [], "max_on_hold": 0})
        d["min_cover_weeks"] = round(min(d["min_cover_weeks"], cover), 2)
        if cover < 0.3:
            d["short_weeks"].append(wk)
        d["max_on_hold"] = max(d["max_on_hold"], hold)
    sup = {r[0]: r[1] for r in ctx.q("SELECT component, supplier FROM components")}
    for c, d in out.items():
        d["supplier"] = sup.get(c)
    return out


def supplier_otd(ctx: Ctx) -> dict:
    """Delivery lateness against the promised week, by supplier and component."""
    rows = ctx.q("""SELECT p.supplier, p.component, d.received_week, d.received_week - p.promised_week
        FROM purchase_orders p JOIN supplier_deliveries d ON d.po_id=p.po_id
        WHERE d.received_week BETWEEN ? AND ?""", *RECENT)
    open_late = ctx.q("""SELECT p.supplier, p.component, p.promised_week FROM purchase_orders p
        LEFT JOIN supplier_deliveries d ON d.po_id=p.po_id WHERE d.po_id IS NULL AND p.promised_week < 103""")
    out = {}

    def entry(s):
        return out.setdefault(s, {"deliveries": 0, "late_2plus": 0, "max_late": 0, "first_late_week": None,
                                  "components": set(), "late_by_component": {}})

    def late_mark(d, c, promised):
        d["late_2plus"] += 1
        d["late_by_component"][c] = d["late_by_component"].get(c, 0) + 1
        d["first_late_week"] = promised if d["first_late_week"] is None else min(d["first_late_week"], promised)

    for s, c, wk, late in rows:
        d = entry(s)
        d["deliveries"] += 1
        d["components"].add(c)
        if late >= 2:
            late_mark(d, c, wk - late)
        d["max_late"] = max(d["max_late"], late)
    for s, c, promised in open_late:
        d = entry(s)
        d["components"].add(c)
        if 103 - promised >= 2:
            late_mark(d, c, promised)
            d["max_late"] = max(d["max_late"], 103 - promised)
    for d in out.values():
        d["components"] = sorted(d["components"])
    return out


def qc_holds(ctx: Ctx) -> dict:
    rows = ctx.q("""SELECT p.component, p.supplier, d.received_week, d.qc_status, d.released_week
        FROM purchase_orders p JOIN supplier_deliveries d ON d.po_id=p.po_id
        WHERE d.qc_status != 'accepted' AND d.received_week BETWEEN ? AND ? ORDER BY d.received_week""", *RECENT)
    out = {}
    for c, s, wk, _st, rel in rows:
        d = out.setdefault(c, {"supplier": s, "held_lots": 0, "first_week": wk, "max_hold_weeks": 0})
        d["held_lots"] += 1
        d["max_hold_weeks"] = max(d["max_hold_weeks"], (rel if rel is not None else 104) - wk)
    return out


def master_data_changes(ctx: Ctx) -> list[dict]:
    rows = ctx.q("""SELECT h.valid_from_week, h.entity_type, h.entity_id, h.attribute, h.value, h.changed_by,
        (SELECT p.value FROM master_data_history p WHERE p.entity_id=h.entity_id AND p.attribute=h.attribute
         AND p.valid_from_week < h.valid_from_week ORDER BY p.valid_from_week DESC LIMIT 1)
        FROM master_data_history h WHERE h.valid_from_week > 0 ORDER BY h.valid_from_week""")
    return [{"week": w, "entity_type": t, "entity": e, "attribute": a, "new": v, "old": old, "changed_by": by}
            for w, t, e, a, v, by, old in rows]


def documents(ctx: Ctx) -> list[dict]:
    return [{"doc_id": d, "week": w, "type": t, "subject": s, "body": b} for d, w, t, s, b in ctx.q(
        "SELECT doc_id, week, doc_type, subject, body FROM documents WHERE week >= 84 ORDER BY week")]


LIBRARY = {
    "gap_split": gap_split,
    "forecast_revisions": forecast_revisions,
    "order_pattern": order_pattern,
    "customer_mix": customer_mix,
    "dc_inventory": dc_inventory,
    "transfers_transit": transfers_transit,
    "production_vs_plan": production_vs_plan,
    "line_hours": line_hours,
    "component_stock": component_stock,
    "supplier_otd": supplier_otd,
    "qc_holds": qc_holds,
    "master_data_changes": master_data_changes,
    "documents": documents,
}

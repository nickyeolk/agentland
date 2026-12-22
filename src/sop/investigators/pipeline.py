"""Variant P (fixed variance tree) and variant P+C (the tree plus an LLM critic), ADR-017.

P is a level 1-2 system in the exploration doc's complexity table: a fixed sequence of standard
analyses, hand-written rules that map their results to a cause, then (optionally) one LLM call that
writes the narrative. Its rules were written and tuned on the dev split only, and only for the
templates that appear there; it has no rule for the held-out templates (labour shortage, lane
disruption), just as a real variance tree has no rule for a failure mode nobody has seen yet.

P+C (level 3, evaluator-optimizer) adds a critic: an LLM reads the alert, the analyses P ran and P's
diagnosis, may ask for up to two more analyses from the same fixed library, then accepts or revises.
"""

from __future__ import annotations

import json
import time

from src.llm.openai_compat import ChatClient
from src.sop.contract import Cause, Diagnosis, Evidence, catalogue_text, inline_schema
from src.sop.investigators import analyses as A
from src.sop.investigators.base import Investigation, llm, parse_json
from src.sop.investigators.tools import AuditedDB
from src.sop.tracing import current_trace_id, set_attrs, tracer

DEMAND_ANALYSES = ("forecast_revisions", "order_pattern", "customer_mix")
CHRONIC_TREE = ("error_overview", "forecast_value_added", "promotion_weeks", "customer_spikes")
SUPPLY_ANALYSES = ("production_vs_plan", "line_hours", "supplier_otd", "qc_holds", "master_data_changes")


def _library(ctx: A.Ctx) -> dict:
    return A.CHRONIC_LIBRARY if ctx.kind == "chronic" else A.LIBRARY


def _run(ctx: A.Ctx, inv: Investigation, name: str, results: dict) -> dict:
    with tracer().start_as_current_span(f"analysis.{name}") as span:
        out = _library(ctx)[name](ctx)
        set_attrs(span, **{"analysis.output": json.dumps(out, default=str)[:3000]})
    inv.steps += 1
    results[name] = out
    return out


def _demand_rules(ctx: A.Ctx, r: dict) -> list[tuple[float, Cause, Evidence]]:
    P = ctx.in_list(ctx.products)
    out = []
    fr, op, cm = r["forecast_revisions"], r["order_pattern"], r["customer_mix"]
    rev, others = fr.get("revision_pct") or 0, fr.get("other_regions_revision_pct") or 0
    if rev >= 15 and rev - others >= 10:
        out.append((rev / 15, Cause(
            category="demand", template="forecast_bias", entity=f"{ctx.family}/{ctx.region}",
            start_week=fr.get("jump_cycle") or ctx.cycle_week, confidence=min(0.9, 0.5 + rev / 100),
            explanation=f"Forecast for weeks {ctx.first_week}-{ctx.last_week} was revised up {rev}% across cycles, "
                        f"versus {others}% in other regions."),
            Evidence(sql=f"SELECT cycle_week, SUM(forecast_qty) FROM forecast WHERE region='{ctx.region}' AND "
                         f"product IN {P} AND week BETWEEN {ctx.first_week} AND {ctx.last_week} GROUP BY cycle_week",
                     finding=f"Forecast for the alert weeks rose {rev}% between cycles.")))
    spike, dip = op.get("spike_ratio"), op.get("dip_ratio_after")
    planned = any(s <= (op.get("spike_week") or -1) <= e for s, e, _ in op.get("planned_promotions", []))
    if spike and dip is not None and spike >= 1.4 and dip <= 0.75 and not planned:
        out.append(((1 - dip) / 0.25, Cause(
            category="demand", template="promo_pull_forward", entity=f"{ctx.family}/{ctx.region}",
            start_week=op["spike_week"], confidence=0.7,
            explanation=f"Orders spiked to {spike}x forecast in week {op['spike_week']} with no planned promotion, "
                        f"then fell to {dip}x."),
            Evidence(sql=f"SELECT week, SUM(ordered_qty) FROM sales_orders WHERE region='{ctx.region}' AND product "
                         f"IN {P} AND week BETWEEN 88 AND 103 GROUP BY week",
                     finding=f"Order spike in week {op['spike_week']} then a dip.")))
    top = (cm.get("customers") or [None])[0]
    if top and top["share"] >= 0.015 and top["recent_share"] < 0.5 * top["share"]:
        cell_week = sum(c["base_per_week"] for c in cm["customers"]) or 1
        strength = top["excess_lost_per_week"] / (0.03 * cell_week)
        if strength >= 1:
            out.append((strength, Cause(
                category="demand", template="lost_customer", entity=top["customer"],
                start_week=cm.get("top_drop_start_week"), confidence=0.75,
                explanation=f"{top['customer']} fell from {top['share']:.0%} to {top['recent_share']:.0%} of the "
                            f"cell's orders."),
                Evidence(sql=f"SELECT week, SUM(ordered_qty) FROM sales_orders WHERE customer='{top['customer']}' "
                             f"AND week >= 84 GROUP BY week", finding=f"{top['customer']} orders collapsed.")))
    return out


def _supply_rules(ctx: A.Ctx, r: dict) -> list[tuple[float, Cause, Evidence]]:
    out = []
    lh = r["line_hours"]["lines"]
    for ln in ctx.lines:
        d = lh.get(ln)
        low = [w for w in (d or {}).get("low_weeks", []) if w >= 94]
        if d and len(low) >= 2:
            out.append((3 + d["lost_hours_share"] * 10, Cause(
                category="make", template="line_downtime", entity=ln, start_week=low[0], confidence=0.75,
                explanation=f"Line {ln} ran at {d['min_availability']:.0%} of nominal hours in weeks {low}."),
                Evidence(sql=f"SELECT week, hours_available, hours_nominal FROM line_status WHERE line='{ln}' "
                             f"AND week >= 94", finding=f"Line {ln} lost hours in weeks {low}.")))
    for c, d in r["qc_holds"].items():
        if c in ctx.components and d["held_lots"] >= 2:
            out.append((2 + d["held_lots"], Cause(
                category="source", template="quality_hold", entity=c, start_week=d["first_week"], confidence=0.7,
                explanation=f"{d['held_lots']} lots of {c} were put on quality hold from week {d['first_week']}."),
                Evidence(sql=f"SELECT p.po_id, d.received_week, d.qc_status, d.released_week FROM purchase_orders p "
                             f"JOIN supplier_deliveries d ON d.po_id=p.po_id WHERE p.component='{c}' AND "
                             f"d.received_week >= 88", finding=f"{c} lots held by QC.")))
    md = {m["entity"]: m for m in r["master_data_changes"] if m["attribute"] == "lead_time_weeks"}
    fam_suppliers = {s for s, d in r["supplier_otd"].items() if set(d["components"]) & set(ctx.components)}
    for s in fam_suppliers:
        d = r["supplier_otd"][s]
        if d["late_2plus"] < 3:
            continue
        by_c = d["late_by_component"]
        top_c = max(by_c, key=by_c.get)
        concentrated = by_c[top_c] >= 0.7 * d["late_2plus"]
        if concentrated and top_c in md and md[top_c]["new"] < (md[top_c]["old"] or 99):
            m = md[top_c]
            out.append((2 + d["late_2plus"] / 3, Cause(
                category="data", template="master_data_lead_time", entity=top_c, start_week=m["week"],
                confidence=0.7,
                explanation=f"{top_c}'s lead time was changed from {m['old']} to {m['new']} weeks in week {m['week']}; "
                            f"its deliveries then arrived after the (too early) promised dates."),
                Evidence(sql=f"SELECT * FROM master_data_history WHERE entity_id='{top_c}'",
                         finding=f"Lead time of {top_c} cut to {m['new']} weeks.")))
        else:
            out.append((1.5 + d["late_2plus"] / 3, Cause(
                category="source", template="supplier_delay", entity=s, start_week=d["first_late_week"],
                confidence=0.7,
                explanation=f"{s} delivered {d['late_2plus']} lots two or more weeks late (up to {d['max_late']})."),
                Evidence(sql=f"SELECT p.component, d.received_week - p.promised_week AS weeks_late FROM "
                             f"purchase_orders p JOIN supplier_deliveries d ON d.po_id=p.po_id WHERE "
                             f"p.supplier='{s}' AND d.received_week >= 88", finding=f"{s} deliveries late.")))
    return out


def chronic_tree(ctx: A.Ctx, inv: Investigation) -> tuple[Diagnosis, dict]:
    """Phase 4 (ADR-030): a fixed forecast-error breakdown. It checks overrides (by region and by family), planned
    promotions and unplanned customer spikes, sizes each finding by the error it would remove, and calls the rest
    the noise floor. It has no check for seasonality, which nobody on the team had seen go wrong (held out)."""
    r: dict = {}
    for name in CHRONIC_TREE:
        _run(ctx, inv, name, r)
    ov, fva, pw, cs = (r[n] for n in CHRONIC_TREE)
    found: list[tuple[float, Cause, Evidence]] = []
    lag = "f.cycle_week = ((f.week - 1) / 4) * 4"
    for reg, d in fva["by_region"].items():
        if d["override_bias_pct"] <= -10:
            pts = max(d["points_if_statistical_used"], 0.0)
            found.append((pts, Cause(
                category="forecast", template="sales_sandbagging", entity=reg, confidence=0.8,
                contribution_pct_points=round(pts, 1),
                explanation=f"In {reg} the final forecast sits {d['override_bias_pct']}% below the statistical one, "
                            f"every cycle; using the statistical forecast would remove {pts:.1f} points of error."),
                Evidence(sql=f"SELECT f.region, SUM(f.forecast_qty) AS final_qty, (SELECT SUM(s.forecast_qty) FROM "
                             f"forecast_statistical s WHERE s.region=f.region AND s.week BETWEEN {ctx.first_week} AND "
                             f"{ctx.last_week} AND s.cycle_week = ((s.week - 1) / 4) * 4) AS stat_qty FROM forecast f "
                             f"WHERE f.region='{reg}' AND f.week BETWEEN {ctx.first_week} AND {ctx.last_week} AND {lag} "
                             f"GROUP BY f.region", finding=f"{reg}: final forecast below statistical.")))
    for fam, d in fva["by_family"].items():
        if d["override_bias_pct"] >= 10:
            pts = max(d["points_if_statistical_used"], 0.0)
            found.append((pts, Cause(
                category="forecast", template="optimistic_override", entity=fam, confidence=0.8,
                contribution_pct_points=round(pts, 1),
                explanation=f"For {fam} the final forecast sits {d['override_bias_pct']}% above the statistical one; "
                            f"using the statistical forecast would remove {pts:.1f} points of error."),
                Evidence(sql=f"SELECT p.family, SUM(f.forecast_qty) FROM forecast f JOIN products p ON "
                             f"p.product=f.product WHERE p.family='{fam}' AND f.week BETWEEN {ctx.first_week} AND "
                             f"{ctx.last_week} AND {lag} GROUP BY p.family", finding=f"{fam}: final above statistical.")))
    for fam, d in pw.items():
        # sized over the promotion windows (ADR-033): a wrong uplift also brings a stock-up before and a dip after
        pts = d.get("points_caused_by_promotions") or 0
        if abs(d.get("implied_uplift_vs_planned") or 0) >= 0.12 and pts >= 0.3:
            found.append((pts, Cause(
                category="forecast", template="promo_uplift_miss", entity=fam, confidence=0.7,
                contribution_pct_points=round(pts, 1),
                explanation=f"In {fam}'s {d['promotion_weeks']} planned promotion weeks, orders ran "
                            f"{d['implied_uplift_vs_planned']:+.0%} against the forecast compared with normal weeks."),
                Evidence(sql=f"SELECT start_week, end_week, region, expected_uplift_pct FROM promotions WHERE "
                             f"family='{fam}'", finding=f"{fam}: promotions miss their planned uplift.")))
    counts = {reg: sum(v.values()) for reg, v in cs["spikes_by_region_and_segment"].items()}
    for reg, n in counts.items():
        others = [c for g, c in counts.items() if g != reg] or [0]
        if n >= 20 and n >= 4 * max(others):
            pts = max(cs["points_if_spikes_removed"].get(reg, 0.0), 0.0)
            found.append((pts + 0.1, Cause(
                category="demand", template="unplanned_local_promos", entity=reg, confidence=0.6,
                contribution_pct_points=round(pts, 1),
                explanation=f"{n} customer-family weeks in {reg} spiked above 1.8x normal outside planned promotions "
                            f"(other regions: {max(others)})."),
                Evidence(sql=f"SELECT s.customer, c.segment, COUNT(*) FROM sales_orders s JOIN customers c ON "
                             f"c.customer=s.customer WHERE s.region='{reg}' AND s.week BETWEEN {ctx.first_week} AND "
                             f"{ctx.last_week} GROUP BY s.customer", finding=f"{reg}: unplanned customer spikes.")))
    found.sort(key=lambda x: -x[0])
    explained = sum(c.contribution_pct_points or 0 for _, c, _ in found)
    floor = round(max(ov["wmape_pct"] - explained, 0.0), 1)
    head = (f"Forecast error is {ov['wmape_pct']}% WMAPE (bias {ov['bias_pct']:+}%) over weeks {ctx.first_week}-"
            f"{ctx.last_week}; the statistical forecast alone would be {ov['stat_wmape_pct']}%.")
    if not found:
        return Diagnosis(no_cause_found=True, noise_floor_pct=ov["wmape_pct"],
                         narrative=f"{head} No override, promotion or customer-spike driver stands out."), r
    causes = [c for _, c, _ in found[:3]]
    return Diagnosis(no_cause_found=False, causes=causes, evidence=[e for _, _, e in found[:3]],
                     noise_floor_pct=floor,
                     narrative=f"{head} Drivers: " + "; ".join(c.explanation for c in causes) +
                               f" The remaining {floor}% is treated as noise."), r


def fixed_tree(ctx: A.Ctx, inv: Investigation) -> tuple[Diagnosis, dict]:
    if ctx.kind == "chronic":
        return chronic_tree(ctx, inv)
    r: dict = {}
    g = _run(ctx, inv, "gap_split", r)
    demand_led = g["demand_gap_pct"] <= g["supply_gap_pct"]
    for name in (DEMAND_ANALYSES if demand_led else SUPPLY_ANALYSES):
        _run(ctx, inv, name, r)
    found = _demand_rules(ctx, r) if demand_led else _supply_rules(ctx, r)
    found.sort(key=lambda x: -x[0])
    head = (f"Shipments were {g['gap_pct']}% against plan: {g['demand_gap_pct']} points from orders versus plan, "
            f"{g['supply_gap_pct']} points from shipments versus orders (fill rate {g['fill_rate']:.1%}).")
    if found:
        causes = [c for _, c, _ in found[:3]]
        evidence = [e for _, _, e in found[:3]]
        return Diagnosis(no_cause_found=False, causes=causes, evidence=evidence,
                         narrative=f"{head} Most likely cause: {causes[0].explanation}"), r
    if not demand_led and g["supply_gap_pct"] <= -5:
        # supply shortfall that none of the rules explain: report it, with low confidence
        c = Cause(category="deliver", template="other", entity=ctx.region, confidence=0.3,
                  explanation="Shipments fell short of orders but no production, supplier or quality rule fired.")
        return Diagnosis(no_cause_found=False, causes=[c], narrative=f"{head} {c.explanation}"), r
    return Diagnosis(no_cause_found=True, narrative=f"{head} No specific cause found; within normal variation."), r


NARRATIVE_PROMPT = """You write the root-cause note for an S&OP meeting. Use only the facts given. 3-5 sentences, plain
language, numbers from the facts, say how confident the finding is. No headings."""


def investigate_pipeline(case_dir, client: ChatClient | None, *, run_id: str | None = None,
                         critic: bool = False, thinking: bool = True) -> Investigation:
    variant = "P+C" if critic else "P"
    inv = Investigation(variant=variant, model=client.provider.model if client else None)
    t0 = time.perf_counter()
    db = AuditedDB(case_dir, inv)
    try:
        ctx = A.context(db)
        alert = ({"question": ctx.question} if ctx.kind == "chronic" else
                 {"region": ctx.region, "family": ctx.family, "weeks": [ctx.first_week, ctx.last_week]})
        diag, results = fixed_tree(ctx, inv)
        if critic and client is not None:
            diag = _critic(ctx, inv, client, alert, diag, results, run_id, thinking)
        elif client is not None:
            facts = {"alert": alert, "diagnosis": diag.model_dump(exclude={"narrative"}), "summary": diag.narrative}
            r = llm(client, inv, [{"role": "system", "content": NARRATIVE_PROMPT},
                                  {"role": "user", "content": json.dumps(facts, default=str)}],
                    purpose="narrative", run_id=run_id, max_tokens=4000, **_thinking(client, False))
            if r.content:
                diag.narrative = r.content.strip()
        inv.diagnosis = diag
        inv.stop_reason = "done"
    except Exception as e:
        inv.error = f"{type(e).__name__}: {e}"
        inv.stop_reason = "error"
    finally:
        db.close()
        inv.latency_s = time.perf_counter() - t0
        inv.trace_id = current_trace_id()
    return inv


def _thinking(client: ChatClient, on: bool) -> dict:
    if client.provider.name == "local" and not on:
        return {"extra_body": {"chat_template_kwargs": {"enable_thinking": False}}}
    return {}


CRITIC_SYSTEM = """You are the reviewer in an S&OP root-cause pipeline. A fixed variance tree has analysed an alert
and proposed a diagnosis. Check it against the analysis results: are the numbers consistent with the claimed cause?
Could another cause explain the gap better? Is a 'no cause' verdict justified, or is there a real signal?{kind_note}
Cause catalogue (use these template names and entity formats; 'other' if none fits):
{catalogue}

You may ask for up to {max_requests} more analyses from this library before deciding: {library}.
Reply with JSON only, matching the schema. verdict: "accept" keeps the proposed diagnosis, "revise" replaces it with
yours, "request" asks for analyses (then you will get their results and must accept or revise)."""




CHRONIC_NOTE = """
This is a chronic question, not an alert: why is the forecast off on average, and how many points of WMAPE does each
driver account for? Several drivers can act at once. List each real driver as a cause with contribution_pct_points,
and set noise_floor_pct to the error that would remain with every driver fixed. Name a driver only if the numbers
show it; drivers worth less than about 1 point may be left out.
"""
INCIDENT_NOTE = """
The company's forecast is normally off by several percent for known, structural reasons (biased overrides, promotions,
local deals). A cause you name must be new in the alert weeks, a break from the cell's own history, not the usual
error. If the gap is within the cell's normal range, no_cause_found is a correct answer.
"""


def _critic(ctx, inv, client, alert, diag, results, run_id, thinking) -> Diagnosis:
    remaining = [n for n in _library(ctx) if n not in results]
    schema = {
        "type": "object",
        "properties": {
            "verdict": {"type": "string", "enum": ["accept", "revise", "request"]},
            "requests": {"type": "array", "items": {"type": "string", "enum": remaining},
                         "description": "With verdict 'request': the analyses to run (1 or 2). Otherwise empty."},
            "reason": {"type": "string"},
            "diagnosis": inline_schema(Diagnosis),
        },
        "required": ["verdict", "requests", "reason", "diagnosis"],
    }
    v2 = ctx.kind == "chronic" or _is_v2(ctx)
    kind_note = CHRONIC_NOTE if ctx.kind == "chronic" else (INCIDENT_NOTE if v2 else "")
    sys_msg = CRITIC_SYSTEM.format(catalogue=catalogue_text(phase4=v2), max_requests=2, library=", ".join(remaining),
                                   kind_note=kind_note)
    msgs = [{"role": "system", "content": sys_msg},
            {"role": "user", "content": json.dumps({"alert": alert, "analysis_results": results,
                                                    "proposed_diagnosis": diag.model_dump()}, default=str)}]
    retried_empty = retried_broken = False
    round_ = 0
    while round_ < 2:
        r = llm(client, inv, msgs, purpose="critic", run_id=run_id, max_tokens=12000,
                response_format={"type": "json_schema", "json_schema": {"name": "critic", "schema": schema}},
                **_thinking(client, thinking))
        data = parse_json(r.content) or {}
        verdict = data.get("verdict")
        with tracer().start_as_current_span("critic.verdict") as span:
            set_attrs(span, **{"critic.round": round_, "critic.verdict": verdict,
                               "critic.reason": str(data.get("reason"))[:1000],
                               "critic.requests": data.get("requests")})
        if verdict == "request" and round_ == 0:
            names = [n for n in (data.get("requests") or []) if n in _library(ctx) and n not in results][:2]
            msgs.append({"role": "assistant", "content": r.content or ""})
            if not names and not retried_empty:
                # asked for more without naming any: say which names are valid and let it ask again once
                retried_empty = True
                msgs.append({"role": "user", "content": "You asked for more analyses but named none. Put 1 or 2 of "
                             f"these names in 'requests': {', '.join(remaining)}. Or accept or revise now."})
                continue
            extra = {name: _run(ctx, inv, name, results) for name in names}
            msgs.append({"role": "user", "content": "Requested analyses:\n" + json.dumps(extra, default=str) +
                         "\nNow reply with verdict accept or revise."})
            round_ += 1
            continue
        problem = None
        if verdict not in ("accept", "request", "revise"):
            problem = ("Your reply was not a complete JSON object with a verdict (it may have run out of tokens). "
                       "Reply again, briefly, with verdict accept or revise.")
        elif verdict == "revise":
            revised = dict(data.get("diagnosis") or {})
            if len(str(revised.get("narrative") or "")) < 40:
                revised["narrative"] = f"{diag.narrative} Reviewer: {data.get('reason', '')}"
            if not revised.get("no_cause_found") and not revised.get("causes"):
                problem = ("Your revision has no_cause_found false but lists no causes. Reply again with verdict "
                           "accept, or revise with the full diagnosis and every cause.")
            else:
                try:
                    return Diagnosis.model_validate(revised)
                except Exception as e:
                    problem = (f"Your revised diagnosis does not match the schema: {str(e)[:600]}. Fix it and reply "
                               "again with verdict revise, or accept.")
        else:
            return diag
        # a broken reply (unparseable, a revision with no causes, or one off the schema) is retried once with the
        # reason; after that the pipeline's draft stands (ADR-033)
        if retried_broken:
            return diag
        retried_broken = True
        msgs.append({"role": "assistant", "content": r.content or ""})
        msgs.append({"role": "user", "content": problem})
    return diag


def _is_v2(ctx: A.Ctx) -> bool:
    return bool(ctx.q("SELECT COUNT(*) FROM sqlite_master WHERE name='investigation_request'")[0][0])

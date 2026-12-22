"""Variant A: a single tool-using agent (ADR-019).

A level-5 system in the exploration doc's complexity table: the model decides which queries to run,
in which order, and when to stop. It has read-only tools from the registry, a step, token, cost and
time budget, and must finish by calling `submit_diagnosis` with the shared output contract.

The prompt describes the company's data and a generic investigation method. It names the cause
catalogue (the output vocabulary) but contains no template-specific rules, and it was tuned on the dev
split only.
"""

from __future__ import annotations

import json
import time

from pydantic import ValidationError

from src.llm.openai_compat import ChatClient
from src.sop.contract import Diagnosis, catalogue_text
from src.sop.investigators.base import Budget, Investigation, llm, parse_json
from src.sop.investigators.tools import AuditedDB, run_tool, tool_specs
from src.sop.tracing import current_trace_id, set_attrs, tracer

AGENT_TOOLS = ["query_observed", "search_documents", "submit_diagnosis"]
PROMPT_VERSION = "agent-v3"  # v3 adds the phase-4 prompt; the v1-case prompt is unchanged from v2

SYSTEM = """You are a root-cause investigator for the Sales and Operations Planning (S&OP) team of a consumer-goods
company. An S&OP alert says shipments for one region and product family fell short of the sales plan in the latest
4-week cycle. Find out why, using the company's data, and report the root cause.

## The company
- Products belong to 4 families (Beverages, Snacks, HomeCare, PersonalCare). Each product is made on one line.
- Customers (key accounts, regional chains, distributors) sit in 3 regions (NORTH, SOUTH, WEST); each region has a
  distribution centre (DC) that ships customer orders from its stock.
- 2 plants (PLT-A with lines A1-A3, PLT-B with lines B1-B2) make products from components (bill of materials) and
  ship them to the regional DCs by transfer; each plant-region lane has a standard transit time.
- Components come from suppliers (one supplier per component). Purchasing orders components using the lead times in
  master data; quality control can put incoming lots on hold.
- Data is weekly, weeks 0-103. Every 4 weeks (an S&OP cycle) a 12-week forecast is published (forecast.cycle_week
  is the publication week); the sales plan for a week is the forecast published at the start of its cycle.

## Tables (SQLite; read-only)
{schema}

Notes: sales_orders.shipped_qty is what was shipped against the order (NULL if not yet posted); posted_week can lag.
supplier_deliveries.qc_status is accepted, hold or released_after_hold. inventory has occasional missing rows and
count noise. Documents are emails, news, IT tickets, maintenance logs and S&OP minutes; most are routine.

## Method
1. Size the gap: orders versus plan (a demand problem) and shipments versus orders (a supply problem).
2. Follow the chain from the symptom upstream. Demand: forecast revisions, customer order patterns, promotions.
   Supply: DC inventory, transfers and transit times, production versus plan, line hours, component stock,
   supplier deliveries and quality holds, master-data changes.
3. Compare against normal weeks (for example weeks 76-95) and against other regions, families, lines or suppliers,
   to separate a real cause from noise. Small blips happen every week.
4. Check the documents for context, but trust the data over the documents.
5. A real root cause is big enough and timed right to explain most of the gap. Rule out events that are real but
   too small. If the gap is ordinary variation with no abnormal driver, say no_cause_found.
6. Name the most upstream cause you can prove, not a symptom (a stock-out is a symptom; what caused it is the cause).

## Cause catalogue (use these template names and entity formats; 'other' if none fits)
{catalogue}

## Rules
- You have at most {max_steps} tool calls. Write aggregate queries (GROUP BY, week ranges) rather than reading raw
  rows. Only SELECT is allowed.
- Finish by calling submit_diagnosis exactly once. List causes most likely first (at most 3) with honest confidence.
  For evidence, give queries that reproduce your key findings, each with a one-line finding. The narrative is
  required: 3-6 sentences a planner can read out in the S&OP meeting.
"""

SCHEMA_TEXT = """products(product, family, unit_price, line, plant)
customers(customer, region, segment)
suppliers(supplier); components(component, supplier); bom(product, component, qty_per_unit)
lines(line, plant, capacity_units_per_week, nominal_hours_per_week); lanes(plant, region, standard_transit_weeks)
promotions(start_week, end_week, region, family, expected_uplift_pct)   -- planned promotions, already in the forecast
master_data_history(valid_from_week, entity_type, entity_id, attribute, value, changed_by)
sales_orders(week, customer, region, product, ordered_qty, shipped_qty, posted_week)
forecast(cycle_week, week, region, product, forecast_qty)
production_plan(cycle_week, week, line, product, planned_qty)
production_actual(week, line, product, planned_qty, produced_qty, good_qty)
line_status(week, line, hours_available, hours_nominal)
inventory(week, region, product, on_hand_qty)            -- DC stock, end of week
component_inventory(week, component, on_hand_qty, on_hold_qty)
purchase_orders(po_id, order_week, supplier, component, qty, promised_week)
supplier_deliveries(po_id, received_week, qty_received, qc_status, released_week)
transfers(ship_week, from_plant, to_region, product, qty, arrival_week)   -- arrival_week NULL = still in transit
sop_alerts(cycle_week, first_week, last_week, region, family, metric, plan_units, shipped_units, gap_pct, revenue_gap)
documents(doc_id, week, doc_type, author, subject, body)"""


def system_prompt(max_steps: int) -> str:
    return SYSTEM.format(schema=SCHEMA_TEXT, catalogue=catalogue_text(phase4=False), max_steps=max_steps)


# -- phase 4 (ADR-031): one prompt for both question kinds in case set v2 ------------------------------

SYSTEM_V2 = """You are an analyst for the Sales and Operations Planning (S&OP) team of a consumer-goods company. You get
an investigation request of one of two kinds, and answer it from the company's data.

- incident: one region and product family deviated from the sales plan in the latest 4-week cycle: shipments fell
  short of plan, or customer orders ran above it (lost sales, expediting). Find the root cause.
- chronic: the forecast has been off by some percent on average over the last year. Find what drives the error and
  how many points of it each driver accounts for.

## The company
- Products belong to 4 families (Beverages, Snacks, HomeCare, PersonalCare). Each product is made on one line.
- Customers (key accounts, regional chains, distributors) sit in 3 regions (NORTH, SOUTH, WEST); each region has a
  distribution centre (DC) that ships customer orders from its stock.
- 2 plants (PLT-A with lines A1-A3, PLT-B with lines B1-B2) make products from components (bill of materials) and
  ship them to the regional DCs by transfer; each plant-region lane has a standard transit time.
- Components come from suppliers (one supplier per component). Purchasing orders components using the lead times in
  master data; quality control can put incoming lots on hold.
- Data is weekly, weeks 0-103. Every 4 weeks (an S&OP cycle) a 12-week forecast is published (cycle_week is the
  publication week). forecast_statistical is the statistical forecast; forecast is the final consensus forecast,
  after sales and marketing overrides. The sales plan for a week is the final forecast published at the start of its
  cycle.
- Forecast error is measured at region x family x week: for week w, take the final forecast published at the latest
  cycle on or before week w-1 (cycle_week = ((w - 1) / 4) * 4 in SQLite integer arithmetic), and compare it with
  ordered_qty. WMAPE = SUM(ABS(forecast - orders)) / SUM(orders); bias = SUM(forecast - orders) / SUM(orders).
- The forecast is never perfect: weekly demand is noisy, and overrides add some noise. Some error is irreducible.

## Tables (SQLite; read-only)
{schema}

Notes: sales_orders.shipped_qty is what was shipped against the order (NULL if not yet posted); posted_week can lag.
supplier_deliveries.qc_status is accepted, hold or released_after_hold. inventory has occasional missing rows and
count noise. promotions lists planned promotions (already in both forecasts) with the uplift planning assumed.
Documents are emails, news, IT tickets, maintenance logs and S&OP minutes; most are routine.

## Method for an incident
1. Size the gap: orders versus plan (demand) and shipments versus orders (supply).
2. Establish what is normal for this cell: its usual gap and spread over earlier cycles (weeks 52-95). The company
   carries structural forecast error (biased overrides, promotions, local deals) that is there every cycle. A cause
   you name must be new: a break from the cell's own history, timed to the alert weeks.
3. Follow the chain from the symptom upstream. Demand: forecast revisions and overrides, customer order patterns,
   promotions. Supply: DC inventory, transfers and transit times, production, line hours, components, suppliers,
   quality holds, master data.
4. Compare against other regions, families, customers, lines or suppliers to separate a real cause from noise.
5. If the gap is within the cell's normal range, say no_cause_found. If two causes fit the data equally and nothing
   tells them apart, name the one you think likelier first and the other second, and say so.

## Method for a chronic question
1. Measure total WMAPE and bias, and split them by family, by region, and statistical versus final forecast.
2. Look for drivers that recur: overrides that move the final forecast away from the statistical one in a region or
   family; planned promotions whose real uplift differs from the planned one; spikes and dips at a few customers
   outside planned promotions; errors that swing with the time of year; anything else the data shows.
3. Size each driver: how many points of total WMAPE would go if it were fixed (for example, recompute WMAPE with the
   statistical forecast in place of the final one for that region or family).
4. Report each real driver as a cause with contribution_pct_points, most important first (at most 3), and set
   noise_floor_pct to the error that would remain with all of them fixed. Leave out drivers worth under 1 point.

## Cause catalogue (use these template names and entity formats; 'other' if none fits)
{catalogue}

## Rules
- You have at most {max_steps} tool calls. Write aggregate queries (GROUP BY, week ranges, CTEs) rather than reading
  raw rows; results show at most 60 rows. Only SELECT is allowed.
- Finish by calling submit_diagnosis exactly once, with honest confidences. For evidence, give queries that
  reproduce your key findings, each with a one-line finding. The narrative is required: 3-6 sentences a planner can
  read out in the S&OP meeting.
"""

SCHEMA_TEXT_V2 = SCHEMA_TEXT + """
forecast_statistical(cycle_week, week, region, product, forecast_qty)   -- before overrides
investigation_request(kind, question, first_week, last_week, scope, metric, value)"""


def system_prompt_v2(max_steps: int) -> str:
    return SYSTEM_V2.format(schema=SCHEMA_TEXT_V2, catalogue=catalogue_text(), max_steps=max_steps)


def investigate_agent(case_dir, client: ChatClient, *, run_id: str | None = None, budget: Budget | None = None,
                      thinking: bool = True, max_tokens: int = 8000) -> Investigation:
    budget = budget or Budget()
    inv = Investigation(variant="A", model=client.provider.model)
    t0 = time.perf_counter()
    db = AuditedDB(case_dir, inv)
    extra = {}
    if client.provider.name == "local" and not thinking:
        extra = {"extra_body": {"chat_template_kwargs": {"enable_thinking": False}}}
    try:
        tables = {r[0] for r in db._db.query("SELECT name FROM sqlite_master WHERE type='table'")["rows"]}
        if "investigation_request" in tables:
            rq = db._db.query("SELECT * FROM investigation_request")
            rq_text = "\n".join(f"{c}: {v}" for c, v in zip(rq["columns"], rq["rows"][0], strict=True))
            alert = db._db.query("SELECT * FROM sop_alerts")
            if alert["rows"]:
                rq_text += "\n\nS&OP alert:\n" + "\n".join(
                    f"{c}: {v}" for c, v in zip(alert["columns"], alert["rows"][0], strict=True))
            messages = [{"role": "system", "content": system_prompt_v2(budget.max_steps)},
                        {"role": "user", "content": f"Investigation request:\n{rq_text}"}]
        else:
            alert = db._db.query("SELECT * FROM sop_alerts")
            alert_text = "\n".join(f"{c}: {v}" for c, v in zip(alert["columns"], alert["rows"][0], strict=True))
            messages = [{"role": "system", "content": system_prompt(budget.max_steps)},
                        {"role": "user", "content": f"S&OP alert to investigate:\n{alert_text}"}]
        nudges = 0
        final_call = False
        budget_reason = None
        while inv.diagnosis is None:
            reason = budget.check(inv)
            if reason and final_call:
                inv.stop_reason = f"budget:{reason}"
                break
            if reason:
                final_call, budget_reason = True, reason
                messages.append({"role": "user", "content": f"Budget reached ({reason}). Call submit_diagnosis now "
                                                            f"with your best diagnosis; no more queries."})
            tools = tool_specs(["submit_diagnosis"] if final_call else AGENT_TOOLS)
            with tracer().start_as_current_span("agent.step") as span:
                set_attrs(span, **{"agent.step": inv.usage.llm_calls, "agent.final_call": final_call})
                r = llm(client, inv, messages, purpose="agent_step", run_id=run_id, tools=tools,
                        max_tokens=max_tokens, **extra)
                messages.append(r.message)
                for tc in r.tool_calls:  # tool calls run inside the step's span, so the trace nests them
                    name, args = tc["function"]["name"], tc["function"].get("arguments") or "{}"
                    if name == "submit_diagnosis":
                        try:
                            inv.diagnosis = Diagnosis.model_validate(json.loads(args))
                            # a forced submit is labelled, so runs that ran out of budget can be found and re-run
                            inv.stop_reason = f"submitted_at_budget:{budget_reason}" if final_call else "submitted"
                            out = "Diagnosis received."
                        except (ValidationError, json.JSONDecodeError) as e:
                            out = f"ERROR: the diagnosis does not match the schema: {str(e)[:600]}. Fix it and resubmit."
                    else:
                        inv.steps += 1
                        out = run_tool(db, name, args)
                    messages.append({"role": "tool", "tool_call_id": tc["id"], "content": out})
            if not r.tool_calls:
                data = parse_json(r.content)
                if data and "no_cause_found" in data:
                    try:
                        inv.diagnosis = Diagnosis.model_validate(data)
                        inv.stop_reason = "answered_in_text"
                        break
                    except ValidationError:
                        pass
                nudges += 1
                if nudges > 2 or final_call:
                    inv.stop_reason = "no_tool_call"
                    break
                messages.append({"role": "user", "content": "Continue the investigation with the tools, or call "
                                                            "submit_diagnosis if you are done."})
                continue
            if inv.diagnosis is None and inv.usage.llm_calls > budget.max_steps * 2 + 5:
                inv.stop_reason = "loop_guard"
                break
    except Exception as e:
        inv.error = f"{type(e).__name__}: {str(e)[:500]}"
        inv.stop_reason = "error"
    finally:
        db.close()
        inv.latency_s = time.perf_counter() - t0
        inv.trace_id = current_trace_id()
    return inv

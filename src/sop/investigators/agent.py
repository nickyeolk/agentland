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
PROMPT_VERSION = "agent-v2"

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
    return SYSTEM.format(schema=SCHEMA_TEXT, catalogue=catalogue_text(), max_steps=max_steps)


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
        alert = db._db.query("SELECT * FROM sop_alerts")
        alert_text = "\n".join(f"{c}: {v}" for c, v in zip(alert["columns"], alert["rows"][0], strict=True))
        messages = [{"role": "system", "content": system_prompt(budget.max_steps)},
                    {"role": "user", "content": f"S&OP alert to investigate:\n{alert_text}"}]
        nudges = 0
        final_call = False
        while inv.diagnosis is None:
            reason = budget.check(inv)
            if reason and final_call:
                inv.stop_reason = f"budget:{reason}"
                break
            if reason:
                final_call = True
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
                            inv.stop_reason = "submitted"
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

"""Generated documents: emails, meeting notes, logs and news, served through RAG and replayed search.

Documents come from deterministic templates (ADR-007). An optional LLM pass can rewrite them for
realism; rewrites are cached and must pass the same leakage scan.

Hint documents point toward a root cause without stating it. The leakage scan enforces that.
"""

from __future__ import annotations

import re

import numpy as np

from sim.company import FAMILIES, PLANTS, REGIONS, SUPPLIERS, Company

# Phrases that would hand the investigator the conclusion. Checked on every document.
FORBIDDEN_PHRASES = [
    "root cause",
    "caused the",
    "is the reason",
    "explains the gap",
    "forecast bias",
    "biased forecast",
    "pull-forward",
    "pulled forward",
    "pull forward",
    "master data error",
    "wrong lead time",
    "lead time was wrong",
    "incorrect lead time",
    "lost the account",
    "stopped ordering",
    "safety stock was removed",
    "red herring",
    "sandbag",
    "took share",
    "taking share",
    "uplift was lower",
    "uplift fell short",
    "seasonality is missing",
]


def leak_findings(doc: dict, answer_terms: list[str] | None = None) -> list[str]:
    """Return the reasons a document leaks the answer (empty list if clean)."""
    text = f"{doc['subject']} {doc['body']}".lower()
    found = [p for p in FORBIDDEN_PHRASES if p in text]
    # a document may name the entity, or describe a symptom, but not name the entity together with the
    # quantified effect (for example "SUP-B" and "3 weeks late" in the same document)
    if answer_terms:
        terms = [t.lower() for t in answer_terms]
        if all(t in text for t in terms):
            found.append("names entity together with magnitude: " + ", ".join(answer_terms))
    return found


def _doc(i: int, week: int, doc_type: str, author: str, subject: str, body: str) -> dict:
    return {"doc_id": f"DOC-{i:04d}", "week": week, "doc_type": doc_type, "author": author, "subject": subject,
            "body": re.sub(r"\s+", " ", body).strip()}


def hint_documents(template: str, p: dict, co: Company) -> list[tuple[int, str, str, str, str]]:
    """(week, type, author, subject, body) for documents that hint at the cause."""
    fam = FAMILIES[p["family"]] if "family" in p else None
    reg = REGIONS[p["region"]] if "region" in p else None
    if template == "forecast_bias":
        return [(p["start_week"] - 1, "email", "Sales Director " + reg,
                 f"{fam} outlook for {reg}",
                 f"Following this month's key-account reviews we are taking a more ambitious view of {fam} in "
                 f"{reg}. Please reflect the updated outlook in the consensus numbers for the coming cycles.")]
    if template == "promo_pull_forward":
        acct = next(c for k, c in enumerate(co.customers)
                    if co.customer_region[k] == p["region"] and co.customer_segment[k] == "key_account")
        return [(p["start_week"] + 1, "news", "Retail Weekly",
                 f"{acct} launches multi-buy deals",
                 f"Shoppers in the {reg.title()} region have been stocking up after {acct} ran short-notice "
                 f"multi-buy offers on {fam.lower()} products. The retailer said the offer was a one-off.")]
    if template == "lost_customer":
        cust = co.customers[p["customer"]]
        return [(p["start_week"] - 2, "email", "Key Account Manager",
                 f"{cust} supplier review",
                 f"Heads-up: {cust}'s procurement team told us they are reviewing their supplier panel this "
                 f"quarter. No decision communicated yet; I'll keep pushing for a meeting.")]
    if template == "supplier_delay":
        s = SUPPLIERS[p["supplier"]]
        return [(p["start_week"], "email", f"{s} Customer Service",
                 "Shipment schedule update",
                 "Dear customer, due to congestion at our outbound hub some shipments may be rescheduled over "
                 "the coming weeks. We apologise for any inconvenience and will confirm dates as soon as possible.")]
    if template == "quality_hold":
        c = co.components[p["component"]]
        return [(p["start_week"], "qa_note", "Quality Assurance",
                 f"Incoming inspection: {c}",
                 f"Recent incoming lots of {c} did not pass the viscosity check and have been placed on hold "
                 f"pending further tests. Lots will be released once results are in.")]
    if template == "line_downtime":
        ln = co.lines[p["line"]]
        return [(p["start_week"], "maintenance_log", "Maintenance",
                 f"Line {ln} unplanned stop",
                 f"Line {ln}: unplanned stop after a gearbox failure. Replacement part ordered; the line is "
                 f"running at reduced speed until the repair is complete.")]
    if template == "labour_shortage":
        pl = PLANTS[p["plant"]]
        return [(p["start_week"], "email", f"{pl} Plant Manager",
                 "Staffing this month",
                 f"We are seeing higher than usual absence across shifts at {pl}, and agency cover is limited. "
                 f"Overtime is capped by policy, so expect some impact on output.")]
    if template == "lane_disruption":
        return [(p["start_week"], "news", "Freight News",
                 f"Congestion on freight routes into the {reg.title()} region",
                 f"Carriers report heavy congestion and road works on the main freight routes into the "
                 f"{reg.title()} region, with some loads taking much longer than usual.")]
    if template == "master_data_lead_time":
        return [(p["start_week"], "it_ticket", "IT Service Desk",
                 "CHG-2291 completed: material master import",
                 "Change CHG-2291 is complete: bulk update of material master records from the supplier "
                 "catalogue import. Please raise a ticket if you notice anything unexpected.")]
    if template == "competitor_entry":
        return [(p["start_week"] - 1, "news", "Retail Weekly",
                 f"New value brand arrives in {reg.title()} {fam.lower()} aisles",
                 f"A national discounter's own-label {fam.lower()} range went on shelf across the "
                 f"{reg.title()} region this week, priced well below the leading brands.")]
    if template == "promo_uplift_miss":
        return [(p["start_week"] + 1, "email", "Trade Marketing",
                 f"{fam} promotion in {reg}: first readout",
                 f"Store checks for the {fam} promotion in {reg} found the display material missing in many "
                 f"outlets and the feature ad ran late. Full sell-out data next week.")]
    if template == "sales_sandbagging":
        return [(p["start_week"] - 1, "email", f"Sales Manager {reg}",
                 f"{fam} consensus input for {reg}",
                 f"For {fam} in {reg} we are submitting a cautious view for the next cycles. Targets for the "
                 f"half are set from this cycle's consensus, so I'd rather we commit to numbers we can beat.")]
    if template == "safety_stock_cut":
        return [(p["start_week"], "email", "Supply Planning",
                 "Working capital initiative",
                 f"As part of the working capital initiative we are reviewing inventory parameters for "
                 f"{FAMILIES[p['family']]}. Changes will go live in the planning system this week.")]
    return []


ROUTINE = [
    ("email", "{s} Customer Service", "Price list update", "Please find our updated price list attached, valid "
     "from next quarter. Prices for most components are unchanged."),
    ("email", "{s} Customer Service", "Holiday schedule", "Our offices will be closed for the public holiday. "
     "Deliveries scheduled for that day will move to the following working day."),
    ("news", "Business Daily", "Consumer confidence steady", "Consumer confidence was broadly unchanged this "
     "month, with retailers reporting stable footfall across most regions."),
    ("news", "Freight News", "Port strike abroad nears resolution", "Unions and port operators in a "
     "neighbouring country are close to an agreement, ending weeks of disruption at overseas terminals."),
    ("email", "Finance", "Month-end close reminder", "Reminder: month-end close submissions are due by the "
     "third working day. Please post all shipments and receipts before then."),
    ("maintenance_log", "Maintenance", "Planned maintenance completed", "Planned preventive maintenance on line "
     "{l} completed on schedule. No issues found."),
]


def herring_documents(h: dict) -> list[tuple[int, str, str, str, str]]:
    if h["kind"] == "minor_downtime":
        return [(h["week"], "maintenance_log", "Maintenance", f"Line {h['line']} changeover overran",
                 f"Line {h['line']}: a planned changeover overran by several hours this week. Back to normal "
                 f"running.")]
    if h["kind"] == "late_delivery":
        return [(h["week"], "email", f"{h['supplier']} Customer Service", "Delivery delay",
                 "One of this week's trucks was held up and will arrive a few days late. All other deliveries are on "
                 "schedule.")]
    return []


def build_documents(co: Company, rng: np.random.Generator, causes: list[dict], herrings: list[dict],
                    cycle_summaries: list[dict], include_hints: bool) -> list[dict]:
    items: list[tuple[int, str, str, str, str]] = []
    for s in cycle_summaries:
        items.append((s["cycle_week"], "sop_minutes", "S&OP Coordinator", f"S&OP review, cycle starting week "
                      f"{s['cycle_week']}", s["text"]))
    for idx in rng.choice(len(ROUTINE), size=4, replace=False):
        doc_type, author, subject, body = ROUTINE[int(idx)]
        s = SUPPLIERS[int(rng.integers(len(SUPPLIERS)))]
        line = co.lines[int(rng.integers(co.L))]
        items.append((int(rng.integers(84, 104)), doc_type, author.format(s=s), subject, body.format(l=line)))
    if include_hints:
        for c in causes:
            items.extend(hint_documents(c["template"], c["params"], co))
    for h in herrings:
        items.extend(herring_documents(h))
    items.sort(key=lambda x: (x[0], x[3]))
    return [_doc(i + 1, *it) for i, it in enumerate(items)]


def cycle_summary_text(cycle_week: int, kpis: dict) -> dict:
    """Minutes for an S&OP cycle, written from the observed KPIs of the previous cycle."""
    i = kpis["cycles"].index(cycle_week) - 1
    plan = kpis["plan"][i].sum()
    shipped = kpis["shipped"][i].sum()
    fill = shipped / max(kpis["orders"][i].sum(), 1)
    gap = (shipped - plan) / max(plan, 1) * 100
    text = (f"Previous cycle: shipments {shipped:,.0f} units against a plan of {plan:,.0f} ({gap:+.1f}%). "
            f"Fill rate {fill * 100:.1f}%. Consensus forecast for the coming cycle approved. "
            f"Actions: continue monitoring regional service levels.")
    return {"cycle_week": cycle_week, "text": text}


def driver_documents(name: str, p: dict, co: Company) -> list[tuple[int, str, str, str, str]]:
    """Hint documents for structural drivers (phase 4). Suggestive, never quantified."""
    if name == "optimistic_override":
        fam = FAMILIES[p["family"]]
        return [(10, "email", "Sales Director", f"{fam} growth ambition",
                 f"The board expects {fam} to be our growth engine this year. I want the consensus to reflect our "
                 f"ambition, not just last quarter's run rate."),
                (62, "sop_minutes", "S&OP Coordinator", f"{fam} consensus discussion",
                 f"Sales again asked to keep the {fam} numbers above the statistical proposal. Agreed for this cycle.")]
    if name == "sales_sandbagging":
        reg = REGIONS[p["region"]]
        return [(6, "email", f"Sales Manager {reg}", "Consensus input",
                 f"Reminder to the {reg} team: quarterly targets are set from the consensus forecast. Keep the input "
                 f"realistic and achievable.")]
    if name == "unplanned_local_promos":
        reg = REGIONS[p["region"]]
        return [(40, "news", "Retail Weekly", f"Regional chains in the {reg.title()} region step up in-store deals",
                 f"Mid-sized grocery chains in the {reg.title()} region are running more short-notice multi-buy "
                 f"offers to compete with discounters, often arranged directly with store managers.")]
    if name == "promo_uplift_miss":
        fam = FAMILIES[p["family"]]
        return [(30, "email", "Trade Marketing", f"{fam} promotion programme",
                 f"The {fam} promotion programme continues every six weeks in all regions. Post-event reviews are "
                 f"still outstanding for most events; planning keeps the standard uplift assumption.")]
    return []

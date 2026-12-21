"""The output contract every investigator variant must return (ADR-014).

One schema for the pipeline, the pipeline with critic and the agent, so they are scored the same way.
The cause vocabulary is the company's catalogue of known failure modes; investigators may also
answer `other` when the evidence fits none of them.
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, Field

CATEGORIES = ("demand", "source", "make", "deliver", "data", "policy")

# template -> (category, how to write the entity)
CAUSE_TYPES: dict[str, tuple[str, str, str]] = {
    "forecast_bias": ("demand", "<Family>/<REGION>, e.g. Snacks/NORTH",
                      "The published forecast for one family in one region was set well above real demand."),
    "promo_pull_forward": ("demand", "<Family>/<REGION>",
                           "A customer promotion planning didn't know about pulled demand forward, then it dipped."),
    "lost_customer": ("demand", "customer id, e.g. N-C01",
                      "A large customer stopped, or nearly stopped, ordering."),
    "supplier_delay": ("source", "supplier id, e.g. SUP-B",
                       "A supplier delivered late for several weeks, starving production of components."),
    "quality_hold": ("source", "component id, e.g. C04",
                     "Incoming lots of one component were quarantined by quality control."),
    "line_downtime": ("make", "line id, e.g. A2",
                      "An unplanned breakdown cut one production line's available hours for a few weeks."),
    "labour_shortage": ("make", "plant id, e.g. PLT-B",
                        "Staff shortages cut available hours on every line of one plant."),
    "lane_disruption": ("deliver", "<PLANT>-><REGION>, e.g. PLT-A->WEST",
                        "Transfers from one plant to one region took weeks longer than the standard transit time."),
    "master_data_lead_time": ("data", "component id",
                              "A master-data edit set a component's lead time below reality, so it was ordered late."),
    "safety_stock_cut": ("policy", "<Family>",
                         "A planner removed safety stock for one product family."),
    "other": ("", "whatever identifies it best", "Evidence of a real cause that fits none of the above."),
}

TemplateName = Literal[
    "forecast_bias", "promo_pull_forward", "lost_customer", "supplier_delay", "quality_hold", "line_downtime",
    "labour_shortage", "lane_disruption", "master_data_lead_time", "safety_stock_cut", "other",
]


class Cause(BaseModel):
    category: Literal["demand", "source", "make", "deliver", "data", "policy"]
    template: TemplateName
    entity: str = Field(description="The identifier the cause is about, written as the catalogue says")
    start_week: int | None = Field(None, description="Week the cause started, if it can be told")
    confidence: float = Field(ge=0, le=1)
    explanation: str = ""


class Evidence(BaseModel):
    sql: str = Field("", description="A read-only query against the observed tables that shows the finding")
    finding: str


class Diagnosis(BaseModel):
    no_cause_found: bool = Field(description="True if the gap is ordinary noise with no specific root cause")
    causes: list[Cause] = Field(default_factory=list, description="Most likely first; at most 3")
    evidence: list[Evidence] = Field(default_factory=list)
    narrative: str = Field(min_length=40, description="Required: 3-6 sentences for the S&OP meeting saying what "
                                                      "happened, the evidence, and how sure you are")


def inline_schema(model: type[BaseModel]) -> dict:
    """JSON schema with $refs resolved and titles dropped, for tool and response_format parameters."""
    schema = model.model_json_schema()
    defs = schema.pop("$defs", {})

    def walk(node):
        if isinstance(node, dict):
            if "$ref" in node:
                return walk(defs[node["$ref"].split("/")[-1]])
            return {k: walk(v) for k, v in node.items() if k != "title"}
        if isinstance(node, list):
            return [walk(x) for x in node]
        return node

    return walk(schema)


def catalogue_text() -> str:
    lines = []
    for name, (cat, entity, desc) in CAUSE_TYPES.items():
        lines.append(f"- {name} ({cat or 'any category'}): {desc} Entity: {entity}.")
    return "\n".join(lines)


# -- entity normalisation ------------------------------------------------------------------------

_TOKEN = re.compile(r"[A-Za-z]+-[A-Za-z0-9]+|[A-Z]\d{1,2}\b|[A-Za-z]+")
FAMILY_NAMES = {"beverages": "Beverages", "snacks": "Snacks", "homecare": "HomeCare", "personalcare": "PersonalCare"}
REGION_NAMES = {"north": "NORTH", "south": "SOUTH", "west": "WEST"}


def entity_tokens(text: str | None) -> set[str]:
    """Identifier tokens in an entity string, normalised: SUP-D, C04, A2, PLT-A, N-C01, Snacks, NORTH."""
    if not text:
        return set()
    t = text.replace("→", "->").replace(" to ", "->")
    t = re.sub(r"(?i)home\s*care", "HomeCare", t)
    t = re.sub(r"(?i)personal\s*care", "PersonalCare", t)
    out = set()
    for tok in _TOKEN.findall(t):
        low = tok.lower()
        if low in FAMILY_NAMES:
            out.add(FAMILY_NAMES[low])
        elif low in REGION_NAMES:
            out.add(REGION_NAMES[low])
        elif re.fullmatch(r"(?i)(sup|plt)-[a-z]", tok) or re.fullmatch(r"(?i)[nsw]-c\d{2}", tok):
            out.add(tok.upper())
        elif re.fullmatch(r"(?i)c\d{1,2}", tok):
            out.add(f"C{int(tok[1:]):02d}")
        elif re.fullmatch(r"(?i)[ab]\d", tok):
            out.add(tok.upper())
        elif re.fullmatch(r"(?i)p\d{2}", tok):
            out.add(tok.upper())
    return out


def entity_matches(predicted: str | None, key: str) -> bool:
    k = entity_tokens(key)
    return bool(k) and k <= entity_tokens(predicted)

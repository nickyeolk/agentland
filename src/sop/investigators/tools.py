"""The investigator tool registry (ADR-018).

Every tool is read-only and declared here with its permission level; variants get tools only from
this registry. Each call is an OpenTelemetry span (the audit trail) and every SQL statement is kept
on the investigation for trajectory scoring.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass

from src.sop.contract import Diagnosis, inline_schema
from src.sop.investigators.base import Investigation
from src.sop.tools import AccessDenied, ObservedDB
from src.sop.tracing import set_attrs, tracer

RESULT_ROWS = 60  # rows shown to the model per query
RESULT_CHARS = 6000


class AuditedDB:
    """ObservedDB with an audit span per query and a record of every statement."""

    def __init__(self, case_dir, inv: Investigation):
        self._db = ObservedDB(case_dir)
        self.inv = inv

    def query(self, sql: str, max_rows: int = 500) -> dict:
        self.inv.queries.append(sql)
        with tracer().start_as_current_span("tool.query_observed") as span:
            set_attrs(span, **{"tool.sql": sql[:3000]})
            try:
                res = self._db.query(sql, max_rows=max_rows)
            except AccessDenied as e:
                set_attrs(span, **{"tool.error": f"access denied: {e}", "tool.access_denied": True})
                raise
            except Exception as e:
                set_attrs(span, **{"tool.error": str(e)[:500]})
                raise
            set_attrs(span, **{"tool.rows": len(res["rows"]), "tool.truncated": res["truncated"]})
            return res

    def tables(self):
        return self._db.tables()

    def close(self):
        self._db.close()


def format_result(res: dict) -> str:
    cols, rows = res["columns"], res["rows"]
    lines = [" | ".join(cols)]
    for r in rows[:RESULT_ROWS]:
        lines.append(" | ".join("" if v is None else (f"{v:.4g}" if isinstance(v, float) else str(v)) for v in r))
    text = "\n".join(lines)
    if len(text) > RESULT_CHARS:
        text = text[:RESULT_CHARS] + "\n...(output cut)"
    more = len(rows) - RESULT_ROWS
    if more > 0 or res["truncated"]:
        text += f"\n({len(rows)}{'+' if res['truncated'] else ''} rows; only {min(len(rows), RESULT_ROWS)} shown. "
        text += "Aggregate with GROUP BY or add WHERE filters.)"
    if not rows:
        text += "\n(no rows)"
    return text


def search_documents(db: AuditedDB, query: str, top_k: int = 5) -> str:
    """Keyword search over the documents table, ranked by term overlap (the corpus is small)."""
    res = db._db.query("SELECT doc_id, week, doc_type, author, subject, body FROM documents")
    terms = {t for t in re.findall(r"[a-z0-9-]+", query.lower()) if len(t) > 2}
    scored = []
    for doc in res["rows"]:
        text = f"{doc[4]} {doc[5]}".lower()
        s = sum(text.count(t) for t in terms)
        if s:
            scored.append((s, doc))
    scored.sort(key=lambda x: (-x[0], -x[1][1]))
    with tracer().start_as_current_span("tool.search_documents") as span:
        set_attrs(span, **{"tool.query": query, "tool.hits": len(scored)})
    if not scored:
        return "No documents match. Try other words, or query the documents table directly."
    return "\n\n".join(f"[{d[0]} week {d[1]} {d[2]} from {d[3]}] {d[4]}\n{d[5]}" for _, d in scored[:top_k])


@dataclass
class Tool:
    name: str
    permission: str  # "read" for everything in this lab; "write"/"act" arrive with remediation (phase 5)
    spec: dict
    run: Callable[[AuditedDB, dict], str] | None  # None for the terminal submit tool


def _query(db: AuditedDB, args: dict) -> str:
    sql = args.get("sql") or next((v for v in args.values() if isinstance(v, str)), "")  # tolerate a misnamed key
    try:
        return format_result(db.query(sql))
    except AccessDenied:
        return "ERROR: access denied. Only SELECT statements on the observed tables are allowed."
    except Exception as e:
        return f"ERROR: {str(e)[:300]}"


REGISTRY: dict[str, Tool] = {
    "query_observed": Tool("query_observed", "read", {
        "type": "function", "function": {
            "name": "query_observed",
            "description": "Run one read-only SQLite SELECT on the company's observed tables. Returns at most "
                           f"{RESULT_ROWS} rows; aggregate with GROUP BY for long ranges.",
            "parameters": {"type": "object", "properties": {"sql": {"type": "string"}}, "required": ["sql"]},
        }}, _query),
    "search_documents": Tool("search_documents", "read", {
        "type": "function", "function": {
            "name": "search_documents",
            "description": "Keyword search over emails, news, meeting minutes, IT tickets and logs. Returns the "
                           "best-matching documents in full.",
            "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
        }}, lambda db, a: search_documents(db, a.get("query", ""))),
    "submit_diagnosis": Tool("submit_diagnosis", "read", {
        "type": "function", "function": {
            "name": "submit_diagnosis",
            "description": "Submit the final diagnosis. Call exactly once, when the investigation is done.",
            "parameters": inline_schema(Diagnosis),
        }}, None),
}


def tool_specs(names: list[str]) -> list[dict]:
    return [REGISTRY[n].spec for n in names]


def run_tool(db: AuditedDB, name: str, raw_args: str) -> str:
    tool = REGISTRY.get(name)
    if tool is None or tool.run is None:
        return f"ERROR: unknown tool {name}"
    try:
        args = json.loads(raw_args or "{}")
    except json.JSONDecodeError as e:
        return f"ERROR: arguments are not valid JSON ({e})"
    return tool.run(db, args)

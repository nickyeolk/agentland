"""End-to-end tracing with OpenTelemetry, exported to the lab registry (ADR-016).

Investigators create spans with the standard OpenTelemetry API: one root span per investigation,
children for each LLM call, tool call and pipeline step. A small exporter writes finished spans to the
`spans` table of `lab.sqlite`, so the lab web app can show traces next to the answer key.

Because the instrumentation is plain OpenTelemetry, pointing it at Langfuse or MLflow later is a
change of exporter (both accept OTLP), not a change to the investigators.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Sequence
from pathlib import Path

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor, SpanExporter, SpanExportResult

from sim import SIM_VERSION
from src.sop import LAB_DB

SPANS_SCHEMA = """
CREATE TABLE IF NOT EXISTS spans (trace_id TEXT, span_id TEXT PRIMARY KEY, parent_id TEXT, name TEXT, kind TEXT,
    start_ns INTEGER, end_ns INTEGER, duration_ms REAL, status TEXT, attributes TEXT);
CREATE INDEX IF NOT EXISTS ix_spans_trace ON spans (trace_id);
"""


class SQLiteSpanExporter(SpanExporter):
    def __init__(self, path: Path = LAB_DB):
        self.path = path
        self._lock = threading.Lock()
        path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(path) as con:
            con.executescript(SPANS_SCHEMA)

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        rows = []
        for s in spans:
            ctx = s.get_span_context()
            rows.append((
                f"{ctx.trace_id:032x}", f"{ctx.span_id:016x}", f"{s.parent.span_id:016x}" if s.parent else None,
                s.name, s.kind.name, s.start_time, s.end_time, (s.end_time - s.start_time) / 1e6,
                s.status.status_code.name, json.dumps(dict(s.attributes or {}), default=str),
            ))
        with self._lock, sqlite3.connect(self.path, timeout=30) as con:
            con.executemany("INSERT OR REPLACE INTO spans VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
        return SpanExportResult.SUCCESS

    def shutdown(self) -> None:
        pass


_provider: TracerProvider | None = None


def tracer(path: Path = LAB_DB) -> trace.Tracer:
    global _provider
    if _provider is None:
        _provider = TracerProvider(resource=Resource.create({"service.name": "sop-investigator",
                                                             "sim.version": SIM_VERSION}))
        _provider.add_span_processor(SimpleSpanProcessor(SQLiteSpanExporter(path)))
    return _provider.get_tracer("sop")


def current_trace_id() -> str | None:
    ctx = trace.get_current_span().get_span_context()
    return f"{ctx.trace_id:032x}" if ctx.is_valid else None


def set_attrs(span, **attrs) -> None:
    for k, v in attrs.items():
        if v is None:
            continue
        span.set_attribute(k, v if isinstance(v, (str, int, float, bool)) else json.dumps(v, default=str)[:4000])

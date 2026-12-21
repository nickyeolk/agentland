"""The lab registry: every run, built case, validation check and LLM call, in one SQLite file.

This is the phase-1 stand-in for a trace store (ADR-009): small, local and queryable from the lab
web app. Later phases move traces to MLflow or Langfuse; this registry keeps the lab-level records.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from sim import SIM_VERSION
from src.sop import LAB_DB, REPO_ROOT

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (run_id TEXT PRIMARY KEY, kind TEXT, started_at TEXT, finished_at TEXT,
    sim_version TEXT, git_commit TEXT, params TEXT, status TEXT, summary TEXT);
CREATE TABLE IF NOT EXISTS cases (case_id TEXT PRIMARY KEY, run_id TEXT, tier TEXT, split TEXT, templates TEXT,
    material INTEGER, explained_share REAL, alert TEXT, fingerprint TEXT, documents INTEGER,
    documents_rewritten INTEGER, leaks TEXT, seconds REAL, built_at TEXT);
CREATE TABLE IF NOT EXISTS checks (run_id TEXT, name TEXT, status TEXT, summary TEXT, detail TEXT, at TEXT);
CREATE TABLE IF NOT EXISTS llm_calls (call_id TEXT PRIMARY KEY, run_id TEXT, at TEXT, provider TEXT, model TEXT,
    purpose TEXT, latency_s REAL, prompt_tokens INTEGER, completion_tokens INTEGER, reasoning_tokens INTEGER,
    cost_usd REAL, ok INTEGER, error TEXT, request_preview TEXT, response_preview TEXT);
CREATE TABLE IF NOT EXISTS results (run_id TEXT, case_id TEXT, rep INTEGER, variant TEXT, model TEXT, split TEXT,
    tier TEXT, category TEXT, template TEXT, trace_id TEXT, correct INTEGER, partial REAL, score TEXT, diagnosis TEXT,
    steps INTEGER, llm_calls INTEGER, prompt_tokens INTEGER, completion_tokens INTEGER, reasoning_tokens INTEGER,
    cost_usd REAL, latency_s REAL, stop_reason TEXT, error TEXT, judge TEXT, at TEXT,
    PRIMARY KEY (run_id, case_id, rep));
CREATE TABLE IF NOT EXISTS spans (trace_id TEXT, span_id TEXT PRIMARY KEY, parent_id TEXT, name TEXT, kind TEXT,
    start_ns INTEGER, end_ns INTEGER, duration_ms REAL, status TEXT, attributes TEXT);
CREATE INDEX IF NOT EXISTS ix_spans_trace ON spans (trace_id);
CREATE INDEX IF NOT EXISTS ix_results_case ON results (case_id);
"""


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def git_commit() -> str | None:
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=REPO_ROOT, capture_output=True, text=True,
                             timeout=5)
        dirty = subprocess.run(["git", "status", "--porcelain"], cwd=REPO_ROOT, capture_output=True, text=True,
                               timeout=5).stdout.strip()
        return out.stdout.strip() + ("+dirty" if dirty else "") if out.returncode == 0 else None
    except Exception:
        return None


class Registry:
    def __init__(self, path: Path = LAB_DB):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        with self._con() as con:
            con.executescript(SCHEMA)

    @contextmanager
    def _con(self):
        con = sqlite3.connect(self.path, timeout=30)
        con.row_factory = sqlite3.Row
        try:
            yield con
            con.commit()
        finally:
            con.close()

    # -- runs -----------------------------------------------------------------------------------
    def start_run(self, kind: str, params: dict | None = None) -> str:
        run_id = f"{kind}-{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:4]}"
        with self._con() as con:
            con.execute("INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?)",
                        (run_id, kind, now(), None, SIM_VERSION, git_commit(), json.dumps(params or {}), "running",
                         None))
        return run_id

    def finish_run(self, run_id: str, status: str, summary: dict | None = None) -> None:
        with self._con() as con:
            con.execute("UPDATE runs SET finished_at=?, status=?, summary=? WHERE run_id=?",
                        (now(), status, json.dumps(summary or {}), run_id))

    # -- cases ----------------------------------------------------------------------------------
    def record_case(self, run_id: str, s: dict) -> None:
        with self._con() as con:
            con.execute(
                "INSERT OR REPLACE INTO cases VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (s["case_id"], run_id, s["tier"], s["split"], json.dumps(s["templates"]),
                 None if s["material"] is None else int(s["material"]), s["explained_share"], json.dumps(s["alert"]),
                 s["fingerprint"], s["documents"], int(s["documents_rewritten"]), json.dumps(s["leaks"]),
                 s["seconds"], now()),
            )

    # -- checks ---------------------------------------------------------------------------------
    def record_check(self, run_id: str, name: str, status: str, summary: str, detail: dict | list) -> None:
        with self._con() as con:
            con.execute("INSERT INTO checks VALUES (?,?,?,?,?,?)",
                        (run_id, name, status, summary, json.dumps(detail, default=str), now()))

    # -- llm calls ------------------------------------------------------------------------------
    def record_llm_call(self, rec: dict) -> None:
        with self._con() as con:
            con.execute(
                "INSERT INTO llm_calls VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (uuid.uuid4().hex, rec.get("run_id"), now(), rec["provider"], rec["model"], rec["purpose"],
                 rec["latency_s"], rec.get("prompt_tokens"), rec.get("completion_tokens"),
                 rec.get("reasoning_tokens"), rec.get("cost_usd"), int(rec["ok"]), rec.get("error"),
                 rec.get("request_preview"), rec.get("response_preview")),
            )

    # -- evaluation results ----------------------------------------------------------------------
    def record_result(self, row: dict) -> None:
        cols = ("run_id", "case_id", "rep", "variant", "model", "split", "tier", "category", "template", "trace_id",
                "correct", "partial", "score", "diagnosis", "steps", "llm_calls", "prompt_tokens",
                "completion_tokens", "reasoning_tokens", "cost_usd", "latency_s", "stop_reason", "error", "judge")
        vals = [row.get(c) for c in cols]
        vals = [json.dumps(v, default=str) if isinstance(v, (dict, list)) else v for v in vals]
        with self._con() as con:
            con.execute(f"INSERT OR REPLACE INTO results ({','.join(cols)}, at) VALUES ({','.join('?' * len(cols))},?)",
                        (*vals, now()))

    # -- queries for the web app ----------------------------------------------------------------
    def query(self, sql: str, args: tuple = ()) -> list[dict]:
        with self._con() as con:
            return [dict(r) for r in con.execute(sql, args)]

"""Fast tests for the S&OP simulator, case builder, access boundary and LLM provider config.

They build a handful of cases in a temp directory and never call an LLM.
"""

import sqlite3

import numpy as np
import pytest

from sim.cases import Manifest, build_case, is_material, run_twins
from sim.company import build_company
from sim.documents import leak_findings
from sim.engine import Noise, Scenario, simulate
from src.llm.openai_compat import load_providers
from src.sop.tools import AccessDenied, ObservedDB

FORECAST_BIAS = Manifest(
    case_id="t-forecast-bias", seed=11, tier="T1", split="dev",
    interventions=[{"template": "forecast_bias",
                    "params": {"family": 1, "region": 0, "start_week": 96, "bias": 0.4}}],
)
DOWNTIME = Manifest(
    case_id="t-downtime", seed=12, tier="T3", split="dev", red_herrings=["minor_downtime", "late_delivery"],
    interventions=[{"template": "line_downtime",
                    "params": {"line": 1, "start_week": 99, "duration_weeks": 3, "availability": 0.3}}],
)
NO_CAUSE = Manifest(case_id="t-no-cause", seed=13, tier="T0", split="dev", red_herrings=["late_delivery"])


def test_company_is_deterministic():
    a, b = build_company(), build_company()
    assert np.array_equal(a.base_demand, b.base_demand)
    assert np.array_equal(a.bom, b.bom)


def test_simulation_is_deterministic_and_non_negative():
    co = build_company()
    r1 = simulate(co, Noise.draw(5, co), Scenario.neutral(co))
    r2 = simulate(co, Noise.draw(5, co), Scenario.neutral(co))
    assert np.array_equal(r1["shipped"], r2["shipped"])
    assert r1["dc_inv"].min() >= 0 and r1["comp_inv"].min() >= 0
    fill = r1["shipped"][52:].sum() / r1["orders"][52:].sum()
    assert 0.95 <= fill <= 0.999


def test_no_cause_twins_are_identical():
    tw = run_twins(NO_CAUSE)
    for k in ("orders", "shipped", "dc_inv", "comp_inv", "produced"):
        assert np.array_equal(tw["factual"][k], tw["counterfactual"][k])


@pytest.mark.parametrize("m", [FORECAST_BIAS, DOWNTIME])
def test_causes_are_material(m):
    tw = run_twins(m)
    assert is_material(tw), (tw["alert_gap"], tw["explained_share"])


def test_build_is_reproducible_and_answer_key_is_separate(tmp_path):
    a = build_case(DOWNTIME, tmp_path / "a")
    b = build_case(DOWNTIME, tmp_path / "b")
    assert a["fingerprint"] == b["fingerprint"]
    assert not a["leaks"]
    obs = sqlite3.connect(tmp_path / "a" / DOWNTIME.case_id / "observed.sqlite")
    tables = {r[0] for r in obs.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    obs.close()
    assert "answer_key" not in tables and "sales_orders" in tables
    internal = sqlite3.connect(tmp_path / "a" / DOWNTIME.case_id / "internal.sqlite")
    assert internal.execute("SELECT COUNT(*) FROM answer_key").fetchone()[0] == 1
    internal.close()


def test_observed_tool_blocks_escape(tmp_path):
    build_case(NO_CAUSE, tmp_path)
    db = ObservedDB(tmp_path / NO_CAUSE.case_id)
    assert db.query("SELECT COUNT(*) FROM sales_orders")["rows"][0][0] > 0
    internal = (tmp_path / NO_CAUSE.case_id / "internal.sqlite").as_posix()
    for sql in (f"ATTACH DATABASE '{internal}' AS i", "DELETE FROM documents", "PRAGMA database_list"):
        with pytest.raises(AccessDenied):
            db.query(sql)
    with pytest.raises(sqlite3.OperationalError):
        db.query("SELECT * FROM answer_key")
    db.close()


def test_leak_scan_flags_conclusions():
    doc = {"subject": "Update", "body": "The root cause of the gap is a wrong lead time for C07."}
    assert leak_findings(doc)
    assert not leak_findings({"subject": "Update", "body": "Some shipments may be rescheduled."})


def test_providers_load_from_env_file(tmp_path, monkeypatch):
    for k in ("CF_ACCESS_CLIENT_ID", "CF_ACCESS_CLIENT_SECRET", "CF-Access-Client-Id", "CF-Access-Client-Secret",
              "OPENROUTER_KEY", "OPENROUTER_API_KEY", "OPENROUTER_MODEL", "LLM_LOCAL_BASE_URL", "LLM_LOCAL_MODEL"):
        monkeypatch.delenv(k, raising=False)
    env = tmp_path / ".env"
    env.write_text("CF-Access-Client-Id=abc\nCF-Access-Client-Secret=def\nOPENROUTER_KEY=sk-or-test\n")
    p = load_providers(env)
    assert p["local"].headers == {"CF-Access-Client-Id": "abc", "CF-Access-Client-Secret": "def"}
    assert p["local"].model == "qwen-local"
    assert p["openrouter"].api_key == "sk-or-test"
    assert p["openrouter"].extra_body["provider"]["data_collection"] == "deny"


def test_rewrite_review_rejects_added_or_dropped_identifiers():
    from src.sop.docs_llm import DocumentRewriter

    doc = {"subject": "Holiday schedule", "author": "SUP-E Customer Service",
           "body": "Our offices will be closed. Deliveries for line B2 move to the next working day."}
    assert DocumentRewriter.review(doc, "We're closed for the holiday; deliveries for line B2 move to the next day.") == []
    assert DocumentRewriter.review(doc, "Closed for the holiday. Deliveries move. SUP-D Customer Service")
    assert DocumentRewriter.review(doc, "Closed for the holiday; deliveries for line B2 move. The root cause is X.")

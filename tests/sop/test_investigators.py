"""Phase 2-3 tests: output contract, scoring, pipeline, agent loop, tool registry, tracing and the gate.

They build a few cases in a temp directory and replace the LLM with a scripted fake, so they need no
network and no model.
"""

import json
import sqlite3
from pathlib import Path

import pytest

from sim.cases import Manifest, build_case
from src.llm.openai_compat import ChatResult, ProviderConfig
from src.sop import tracing
from src.sop.contract import Cause, Diagnosis, entity_matches, entity_tokens, inline_schema
from src.sop.evaluate import gate_compare
from src.sop.investigators import pipeline
from src.sop.investigators.agent import investigate_agent
from src.sop.investigators.base import Budget
from src.sop.investigators.pipeline import investigate_pipeline
from src.sop.investigators.tools import REGISTRY
from src.sop.scoring import aggregate, consistency, score

MANIFESTS = Path(__file__).resolve().parents[2] / "cases" / "sop"
CASE_IDS = {"t-fb": "sop-forecast-bias-001", "t-sup": "sop-supplier-delay-013", "t-nc": "sop-no-cause-037"}


@pytest.fixture(scope="module")
def cases(tmp_path_factory):
    root = tmp_path_factory.mktemp("cases")
    for short, cid in CASE_IDS.items():
        m = Manifest.load(MANIFESTS / f"{cid}.json")
        m.case_id = short
        build_case(m, root)
    return root


@pytest.fixture(autouse=True)
def private_trace_store(tmp_path, monkeypatch):
    """Send spans to a temp store, not the lab registry."""
    monkeypatch.setattr(tracing, "_provider", None)
    tracing.tracer(tmp_path / "spans.sqlite")
    yield tmp_path / "spans.sqlite"
    monkeypatch.setattr(tracing, "_provider", None)


def answer_key(case_dir):
    con = sqlite3.connect(case_dir / "internal.sqlite")
    return json.loads(con.execute("SELECT json FROM answer_key").fetchone()[0])


# -- contract and scoring -------------------------------------------------------------------------


def test_entity_normalisation():
    assert entity_tokens("PLT-A -> West") == {"PLT-A", "WEST"}
    assert entity_tokens("supplier sup-d (components C4 and C10)") == {"SUP-D", "C04", "C10"}
    assert entity_matches("Snacks in the NORTH region", "Snacks/NORTH")
    assert entity_matches("line A2", "A2")
    assert not entity_matches("SUP-B", "SUP-D")
    assert not entity_matches("Snacks/SOUTH", "Snacks/NORTH")
    assert entity_matches("Personal Care/WEST", "PersonalCare/WEST")


def test_inline_schema_has_no_refs():
    assert "$ref" not in json.dumps(inline_schema(Diagnosis))


NARR = "A narrative long enough for the S&OP meeting, with evidence."


def _diag(template, entity, start=96, conf=0.8, category="demand"):
    return Diagnosis(no_cause_found=False, narrative=NARR, causes=[Cause(category=category, template=template, entity=entity,
                                                         start_week=start, confidence=conf)])


def test_score_cause_and_no_cause_cases():
    key = {"no_cause": False, "red_herrings": [], "causes": [
        {"template": "forecast_bias", "category": "demand", "entity": "Snacks/NORTH", "start_week": 96,
         "evidence_tables": ["forecast", "sales_orders"]}]}
    right = score(_diag("forecast_bias", "Snacks/NORTH"), key, queries=["SELECT * FROM forecast"])
    assert right["correct"] and right["partial"] == 1.0 and right["evidence_table_coverage"] == 0.5
    wrong_entity = score(_diag("forecast_bias", "Snacks/WEST"), key)
    assert not wrong_entity["correct"] and wrong_entity["partial"] == pytest.approx(0.7)
    assert score(Diagnosis(no_cause_found=True, narrative=NARR), key)["missed"]
    assert not score(None, key)["correct"]

    nc = {"no_cause": True, "causes": [], "red_herrings": [{"kind": "minor_downtime", "line": "A1", "week": 101}]}
    assert score(Diagnosis(no_cause_found=True, narrative=NARR), nc)["correct"]
    fa = score(_diag("line_downtime", "A1", category="make"), nc, queries=["SELECT * FROM line_status WHERE line='A1'"])
    assert fa["false_alarm"] and fa["herring_queries"] == 1
    # a low-confidence mention is not a claim
    assert score(_diag("line_downtime", "A1", conf=0.1, category="make"), nc)["correct"]


def test_aggregate_and_consistency():
    rows = [{"case_id": f"c{i % 3}", "tier": "T1", "split": "dev", "category": "demand", "cost_usd": 0.01,
             "latency_s": 2, "steps": 3, "score": {"correct": i % 2 == 0, "partial": 0.5, "in_top3": True,
                                                   "false_alarm": None, "missed": False, "valid_output": True}}
            for i in range(6)]
    a = aggregate(rows)
    assert a["overall"]["n"] == 6 and a["overall"]["accuracy"] == 0.5
    assert a["by_split"]["dev"]["n"] == 6
    c = consistency(rows)
    assert c["k"] == 2 and c["pass_hat_k"] <= c["pass_at_k"]


# -- pipeline -----------------------------------------------------------------------------------


@pytest.mark.parametrize("case_id", ["t-fb", "t-sup", "t-nc"])
def test_pipeline_finds_the_cause_without_an_llm(cases, case_id):
    inv = investigate_pipeline(cases / case_id, None)
    assert inv.error is None, inv.error
    assert score(inv.diagnosis, answer_key(cases / case_id))["correct"], inv.diagnosis
    assert inv.queries and inv.steps >= 2


def test_gate_catches_a_deliberately_broken_pipeline(cases, monkeypatch):
    """E2: break the supply rules, and the gate must flag the supplier case as a regression."""
    baseline = {c: score(investigate_pipeline(cases / c, None).diagnosis, answer_key(cases / c))["correct"]
                for c in ("t-fb", "t-sup", "t-nc")}
    monkeypatch.setattr(pipeline, "_supply_rules", lambda ctx, r: [])
    broken = {c: score(investigate_pipeline(cases / c, None).diagnosis, answer_key(cases / c))["correct"]
              for c in ("t-fb", "t-sup", "t-nc")}
    assert gate_compare(baseline, broken)["regressed"] == ["t-sup"]
    assert gate_compare(baseline, baseline)["regressed"] == []


# -- agent with a scripted model ----------------------------------------------------------------


class FakeClient:
    """Replays a script of assistant turns; each is (content, [(tool_name, args_dict), ...])."""

    def __init__(self, script):
        self.provider = ProviderConfig(name="fake", base_url="", model="fake-model", api_key="")
        self.script = list(script)
        self.seen = []

    def chat(self, messages, *, purpose, run_id=None, **kw):
        self.seen.append((messages, kw))
        content, calls = self.script.pop(0) if self.script else ("", [])
        tcs = [{"id": f"call{i}", "type": "function", "function": {"name": n, "arguments": json.dumps(a)}}
               for i, (n, a) in enumerate(calls)]
        message = {"role": "assistant", "content": content, **({"tool_calls": tcs} if tcs else {})}
        return ChatResult(content=content, tool_calls=tcs, model="fake-model", latency_s=0.01, prompt_tokens=100,
                          completion_tokens=10, reasoning_tokens=0, cost_usd=0.001, finish_reason="tool_calls",
                          message=message)


GOOD = {"no_cause_found": False, "narrative": "The Snacks forecast for NORTH was raised 40% from week 96.", "evidence": [
    {"sql": "SELECT cycle_week, SUM(forecast_qty) FROM forecast GROUP BY cycle_week", "finding": "forecast up"}],
        "causes": [{"category": "demand", "template": "forecast_bias", "entity": "Snacks/NORTH", "start_week": 96,
                    "confidence": 0.8}]}


def test_agent_loop_runs_tools_retries_bad_submission_and_scores(cases, private_trace_store):
    client = FakeClient([
        ("", [("query_observed", {"sql": "SELECT * FROM sop_alerts"}),
              ("query_observed", {"sql": "ATTACH DATABASE 'x' AS y"})]),
        ("", [("submit_diagnosis", {"no_cause_found": False, "causes": [{"template": "nonsense"}]})]),
        ("", [("submit_diagnosis", GOOD)]),
    ])
    with tracing.tracer().start_as_current_span("investigate"):
        inv = investigate_agent(cases / "t-fb", client, budget=Budget(max_steps=10))
    assert inv.stop_reason == "submitted" and inv.steps == 2 and inv.usage.llm_calls == 3
    tool_msgs = [m for m in client.seen[-1][0] if m["role"] == "tool"]
    assert "access denied" in tool_msgs[1]["content"]
    assert "does not match the schema" in tool_msgs[2]["content"]
    assert score(inv.diagnosis, answer_key(cases / "t-fb"), cases / "t-fb")["evidence_valid"] == 1.0
    con = sqlite3.connect(private_trace_store)
    names = [r[0] for r in con.execute("SELECT name FROM spans WHERE trace_id=?", (inv.trace_id,))]
    assert names.count("tool.query_observed") == 2 and names.count("llm.agent_step") == 3


def test_agent_budget_forces_a_final_submission(cases):
    script = [("", [("query_observed", {"sql": "SELECT COUNT(*) FROM forecast"})])] * 3 + [("", [("submit_diagnosis", GOOD)])]
    client = FakeClient(script)
    inv = investigate_agent(cases / "t-fb", client, budget=Budget(max_steps=3))
    assert inv.steps == 3 and inv.diagnosis is not None
    assert inv.stop_reason == "submitted_at_budget:max_steps"
    final_tools = client.seen[-1][1]["tools"]
    assert [t["function"]["name"] for t in final_tools] == ["submit_diagnosis"]


def test_tool_registry_is_read_only():
    assert {t.permission for t in REGISTRY.values()} == {"read"}


def test_a_crashed_investigation_scores_as_wrong_and_aggregates():
    nc = {"no_cause": True, "causes": [], "red_herrings": []}
    cause = {"no_cause": False, "red_herrings": [], "causes": [
        {"template": "line_downtime", "category": "make", "entity": "A2", "start_week": 99,
         "evidence_tables": ["production_actual"]}]}
    s_nc, s_c = score(None, nc, queries=[]), score(None, cause, queries=[])
    assert not s_nc["correct"] and s_nc["false_alarm"] is False and s_c["missed"] is True
    rows = [{"case_id": "a", "tier": "T0", "split": "dev", "category": "none", "score": s_nc},
            {"case_id": "b", "tier": "T1", "split": "dev", "category": "make", "score": s_c}]
    o = aggregate(rows)["overall"]
    assert o["accuracy"] == 0 and o["errors"] == 2 and o["false_alarm_rate"] == 0


def test_critic_retries_an_empty_request_then_runs_the_named_analysis(cases):
    revised = {**GOOD, "causes": [{"category": "source", "template": "supplier_delay", "entity": "SUP-A",
                                   "start_week": 97, "confidence": 0.8}]}
    client = FakeClient([
        (json.dumps({"verdict": "request", "requests": [], "reason": "need more", "diagnosis": GOOD}), []),
        (json.dumps({"verdict": "request", "requests": ["transfers_transit"], "reason": "transit",
                     "diagnosis": GOOD}), []),
        (json.dumps({"verdict": "revise", "requests": [], "reason": "supplier", "diagnosis": revised}), []),
    ])
    inv = investigate_pipeline(cases / "t-sup", client, critic=True)
    assert inv.error is None and inv.usage.llm_calls == 3
    assert any("FROM transfers" in q for q in inv.queries)
    assert inv.diagnosis.causes[0].template == "supplier_delay"
    assert any("named none" in m["content"] for m in client.seen[-1][0] if m["role"] == "user")


def test_critic_revision_with_no_causes_is_retried_then_dropped(cases):
    broken = {**GOOD, "causes": []}
    client = FakeClient([
        (json.dumps({"verdict": "revise", "requests": [], "reason": "placeholder", "diagnosis": broken}), []),
        (json.dumps({"verdict": "revise", "requests": [], "reason": "placeholder", "diagnosis": broken}), []),
    ])
    draft = investigate_pipeline(cases / "t-sup", None).diagnosis
    inv = investigate_pipeline(cases / "t-sup", client, critic=True)
    assert inv.usage.llm_calls == 2
    assert inv.diagnosis.causes and inv.diagnosis.causes == draft.causes

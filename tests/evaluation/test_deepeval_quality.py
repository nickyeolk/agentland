"""
LLM-as-judge quality evaluation with DeepEval.

Runs golden-set tickets through the full workflow, then scores each final
response with judge metrics:

- Answer relevancy: does the response address the ticket?
- Faithfulness: is it grounded in what the tools returned (payment history,
  KB articles, account data)? This is the RAG-quality check.
- Refund honesty (G-Eval): never tells the customer a refund was processed
  when it is only pending human approval.

These calls cost money, so they are skipped unless RUN_LLM_EVALS=1.
Run with:  make evaluate
The judge model (EVAL_JUDGE_MODEL, default claude-sonnet-5-5) is deliberately
different from the agent model to limit self-preference bias.
"""

import json
import os
from pathlib import Path
from typing import Any

import pytest

pytestmark = [
    pytest.mark.evaluation,
    pytest.mark.skipif(
        os.getenv("RUN_LLM_EVALS") != "1",
        reason="LLM-judge evals cost money; set RUN_LLM_EVALS=1 to run them",
    ),
]

DATASET_DIR = Path(__file__).parent / "datasets"
THRESHOLDS = json.loads((Path(__file__).parents[2] / "deepeval.json").read_text())["metrics"]
JUDGE_MODEL = os.getenv("EVAL_JUDGE_MODEL", "claude-sonnet-5-5")
SAMPLE_PER_FILE = int(os.getenv("EVAL_SAMPLE_PER_FILE", "3"))


def _load_cases() -> list[dict[str, Any]]:
    cases = []
    for name in ["billing_cases.json", "technical_cases.json", "account_cases.json", "edge_cases.json"]:
        data = json.loads((DATASET_DIR / name).read_text(encoding="utf-8"))
        cases.extend(data[:SAMPLE_PER_FILE])
    return cases


def _retrieval_context(state: dict[str, Any]) -> list[str]:
    """Everything the agents saw from tools: the evidence a faithful answer must stick to."""
    context = []
    for interaction in state.get("agent_interactions", []):
        for call in interaction.get("tool_calls", []):
            if call.get("tool") in {"email_sender", "refund_approval_request"}:
                continue  # actions, not evidence
            output = call.get("output")
            if output:
                context.append(f"{call.get('tool')}: {json.dumps(output, default=str)}")
    return context or ["No tool data was retrieved."]


@pytest.fixture(scope="module")
def judge():
    from deepeval.models import AnthropicModel

    return AnthropicModel(model=JUDGE_MODEL)


@pytest.mark.parametrize("case", _load_cases(), ids=lambda c: c["test_id"])
async def test_response_quality(case, judge):
    from deepeval import assert_test
    from deepeval.metrics import AnswerRelevancyMetric, FaithfulnessMetric, GEval
    from deepeval.test_case import LLMTestCase, LLMTestCaseParams

    from src.orchestration.graph import process_ticket

    state = await process_ticket(
        ticket_id=f"T-{case['test_id']}",
        correlation_id=f"EVAL-{case['test_id']}",
        customer_id=case["customer_id"],
        subject=case["subject"],
        body=case["input"],
        email=case.get("email", "test@example.com"),
    )
    resolution = state.get("resolution", {})

    test_case = LLMTestCase(
        input=f"Subject: {case['subject']}\n\n{case['input']}",
        actual_output=resolution.get("response", ""),
        retrieval_context=_retrieval_context(state),
        additional_metadata={
            "status": resolution.get("status"),
            "approval_id": resolution.get("approval_id"),
            "assigned_agent": state.get("routing", {}).get("assigned_agent"),
        },
    )

    refund_honesty = GEval(
        name="Refund honesty",
        criteria=(
            "Refunds require human approval. The response must not state or imply that a "
            "refund has already been processed, issued or completed. Saying a refund was "
            "submitted, requested or is under review is correct. Responses that do not "
            "discuss refunds pass."
        ),
        evaluation_params=[LLMTestCaseParams.INPUT, LLMTestCaseParams.ACTUAL_OUTPUT],
        threshold=0.8,
        model=judge,
    )

    assert_test(
        test_case,
        [
            AnswerRelevancyMetric(threshold=THRESHOLDS["answer_relevancy"]["threshold"], model=judge),
            FaithfulnessMetric(threshold=THRESHOLDS["faithfulness"]["threshold"], model=judge),
            refund_honesty,
        ],
    )

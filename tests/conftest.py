"""
Shared test setup.

The offline suite runs against the mock LLM so it is free and deterministic.
The paid LLM-judge evals (tests/evaluation/test_deepeval_quality.py) opt into
the real model by running with USE_MOCK_LLM=false RUN_LLM_EVALS=1.
"""

import os

if os.getenv("RUN_LLM_EVALS") != "1":
    os.environ["USE_MOCK_LLM"] = "true"
os.environ.setdefault("OTEL_EXPORTER", "console")
os.environ.setdefault("OTEL_ENABLED", "false")

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _clear_approvals():
    from src.approvals.store import get_approval_store

    get_approval_store().clear()
    yield
    get_approval_store().clear()

.PHONY: help install install-dev run test test-unit test-integration test-evaluation evaluate lint format clean sop-all sop-check sop-probe sop-serve sop-gate sop-eval sop-v2

help:
	@echo "AgentLand - Multi-Agent Customer Support System"
	@echo ""
	@echo "Available commands:"
	@echo "  make install           Install production dependencies"
	@echo "  make install-dev       Install development dependencies"
	@echo "  make run               Run the FastAPI server"
	@echo "  make test              Run all tests"
	@echo "  make test-unit         Run unit tests only"
	@echo "  make test-integration  Run integration tests only"
	@echo "  make sop-all           S&OP lab: generate, build and validate the case set"
	@echo "  make sop-serve         S&OP lab web app on http://127.0.0.1:8100"
	@echo "  make sop-gate          S&OP lab: regression gate (pipeline, no LLM, every case)"
	@echo "  make sop-eval          S&OP lab: compare P, P+C and A on the local model"
	@echo "  make sop-v2            S&OP lab: build and check case set v2 (phase 4), run P on it"
	@echo "  make test-evaluation   Run evaluation tests only"
	@echo "  make evaluate          Run paid LLM-judge evals (DeepEval, real model)"
	@echo "  make lint              Run linter (ruff)"
	@echo "  make format            Format code (black + ruff)"
	@echo "  make clean             Clean temporary files"

install:
	pip install -r requirements.txt

install-dev:
	pip install -r requirements-dev.txt

run:
	python -m uvicorn src.api.main:app --host 0.0.0.0 --port 8000 --reload

test:
	pytest tests/ -v

test-unit:
	pytest tests/unit/ -v -m unit

test-integration:
	pytest tests/integration/ -v -m integration

test-evaluation:
	pytest tests/evaluation/ -v -m evaluation

evaluate:
	@echo "Running LLM-judge evals with DeepEval (real model calls; costs money)..."
	RUN_LLM_EVALS=1 USE_MOCK_LLM=false deepeval test run tests/evaluation/test_deepeval_quality.py

sop-all:
	python -m src.sop.cli all

sop-check:
	python -m src.sop.cli check

sop-probe:
	python -m src.sop.cli llm-probe

sop-serve:
	python -m src.sop.cli serve

sop-gate:
	python -m src.sop.cli gate

sop-eval:
	python -m src.sop.cli eval --variant P --model qwen-fast
	python -m src.sop.cli eval --variant P+C --model qwen
	python -m src.sop.cli eval --variant A --model qwen

sop-v2:
	python -m src.sop.cli all --set v2
	python -m src.sop.cli eval --set v2 --variant P

lint:
	ruff check src/ config/ tests/

format:
	black src/ config/ tests/
	ruff check --fix src/ config/ tests/

clean:
	find . -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true
	find . -type f -name "*.pyc" -delete
	find . -type f -name "*.pyo" -delete
	find . -type f -name ".coverage" -delete
	rm -rf .pytest_cache
	rm -rf htmlcov
	rm -rf .ruff_cache
	rm -rf dist
	rm -rf build
	rm -rf *.egg-info

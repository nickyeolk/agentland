"""S&OP investigator lab: case building, validation checks, LLM access, tools and the lab web app."""

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = REPO_ROOT / "data" / "sop"
CASES_DATA_DIR = DATA_DIR / "cases"
MANIFEST_DIR = REPO_ROOT / "cases" / "sop"
LAB_DB = DATA_DIR / "lab.sqlite"
REPORTS_DIR = DATA_DIR / "reports"

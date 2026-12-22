"""S&OP investigator lab: case building, validation checks, LLM access, tools and the lab web app."""

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = REPO_ROOT / "data" / "sop"
CASES_DATA_DIR = DATA_DIR / "cases"
MANIFEST_DIR = REPO_ROOT / "cases" / "sop"
LAB_DB = DATA_DIR / "lab.sqlite"
REPORTS_DIR = DATA_DIR / "reports"

# phase 4: case set v2 (ADR-026); golden set v1 above stays frozen for the regression gate
MANIFEST_DIR_V2 = REPO_ROOT / "cases" / "sop_v2"
CASES_V2_DATA_DIR = DATA_DIR / "cases_v2"
CASE_SETS = {"v1": (MANIFEST_DIR, CASES_DATA_DIR), "v2": (MANIFEST_DIR_V2, CASES_V2_DATA_DIR)}

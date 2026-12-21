"""Investigator tools over a case's observation layer.

The access boundary is enforced here, in code, not in any prompt (ADR-006):
- the connection opens `observed.sqlite` read-only (`mode=ro`);
- an SQLite authorizer refuses ATTACH, writes, schema changes and PRAGMAs, so the tool cannot
  reach `internal.sqlite` even with a crafted query;
- results are capped in rows and time.
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

MAX_ROWS = 500
MAX_SECONDS = 5.0

_ALLOWED = {
    sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_READ,
    sqlite3.SQLITE_FUNCTION,
    getattr(sqlite3, "SQLITE_RECURSIVE", 33),
}


def _authorizer(action, arg1, arg2, dbname, source):
    if action in _ALLOWED:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


class AccessDenied(Exception):
    pass


class ObservedDB:
    """Read-only SQL over one case's observed tables."""

    def __init__(self, case_dir: Path):
        path = Path(case_dir) / "observed.sqlite"
        if not path.exists():
            raise FileNotFoundError(path)
        self._con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, check_same_thread=False)
        self._con.set_authorizer(_authorizer)
        self._deadline = 0.0
        self._con.set_progress_handler(self._check_time, 10_000)

    def _check_time(self):
        return 1 if time.monotonic() > self._deadline else 0

    def tables(self) -> dict[str, list[str]]:
        self._con.set_authorizer(None)  # reading the catalogue needs PRAGMA; done here, never from user SQL
        try:
            names = [r[0] for r in self._con.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
            return {n: [c[1] for c in self._con.execute(f"PRAGMA table_info({n})")] for n in names}
        finally:
            self._con.set_authorizer(_authorizer)

    def query(self, sql: str, max_rows: int = MAX_ROWS) -> dict:
        self._deadline = time.monotonic() + MAX_SECONDS
        try:
            cur = self._con.execute(sql)
        except sqlite3.DatabaseError as e:
            msg = str(e)
            if "not authorized" in msg or "prohibited" in msg:
                raise AccessDenied(msg) from None
            raise
        cols = [d[0] for d in cur.description or []]
        rows = cur.fetchmany(max_rows + 1)
        return {"columns": cols, "rows": [list(r) for r in rows[:max_rows]], "truncated": len(rows) > max_rows}

    def close(self):
        self._con.close()

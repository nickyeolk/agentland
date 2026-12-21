"""Optional LLM rewrite of generated documents, for realism (ADR-007).

Rewrites are cached by content hash, so rebuilding a case reuses them and stays deterministic. A
rewrite that fails the leakage scan, or changes a protected token (ids, numbers), is rejected and
the template text is kept.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from sim.documents import leak_findings
from src.llm.openai_compat import ChatClient

REWRITE_TYPES = {"email", "news", "qa_note", "maintenance_log"}
SYSTEM = (
    "You rewrite short internal business documents so they read naturally, as a real colleague, supplier or "
    "journalist would write them. Keep every fact, name, identifier and number exactly as given. Do not add "
    "new facts, do not speculate about causes or consequences, and do not draw conclusions. Keep it under 120 "
    "words. Return only the rewritten body text."
)
_TOKEN = re.compile(r"\b(?:[A-Z]{1,4}-[A-Z0-9]{1,6}|[A-Z]\d{1,3}|\d+(?:\.\d+)?)\b")


def _clean(body: str) -> str:
    """Drop header lines the model sometimes echoes into the body (Subject:, From:, Author:)."""
    lines = [ln for ln in body.strip().splitlines() if not re.match(r"^\s*(subject|from|author|to)\s*:", ln, re.I)]
    return re.sub(r"\s+", " ", " ".join(lines)).strip()


def _protected(text: str) -> set[str]:
    return set(_TOKEN.findall(text))


class DocumentRewriter:
    def __init__(self, client: ChatClient | None, cache_dir: Path, run_id: str | None = None,
                 limit: int | None = None, model: str | None = None):
        """With `client=None` the rewriter is cache-only: it replays earlier rewrites and makes no calls."""
        self.client = client
        self.model = model or (client.provider.model if client else None)
        if client is None:
            limit = 0
        self.cache_dir = cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.run_id = run_id
        self.limit = limit  # max new LLM calls for this rewriter (cache hits are free)
        self.calls = 0
        self.stats = {"rewritten": 0, "cached": 0, "rejected": 0, "skipped": 0, "errors": 0}

    def _key(self, doc: dict) -> Path:
        h = hashlib.sha256(json.dumps([self.model, SYSTEM, doc["subject"], doc["body"]]).encode())
        return self.cache_dir / f"{h.hexdigest()[:24]}.json"

    @staticmethod
    def review(original: dict, body: str) -> list[str]:
        """Reasons to reject a rewrite: empty, leaks the answer, drops an identifier or number, or adds one.

        Adding is as bad as dropping: a rewrite that signs a SUP-E email as SUP-D plants false evidence.
        """
        if not body:
            return ["empty rewrite"]
        reasons = leak_findings({**original, "body": body})
        source = _protected(" ".join([original["body"], original["subject"], original["author"]]))
        new = _protected(body)
        reasons += [f"dropped protected token {t}" for t in sorted(_protected(original["body"]) - new)]
        reasons += [f"added token not in the original {t}" for t in sorted(new - source)]
        return reasons

    def __call__(self, docs: list[dict]) -> list[dict]:
        out = []
        for d in docs:
            if d["doc_type"] not in REWRITE_TYPES:
                out.append(d)
                continue
            path = self._key(d)
            if path.exists():
                cached = json.loads(path.read_text(encoding="utf-8"))
                body = _clean(cached["body"])
                # re-review cached rewrites so a stricter review applies to earlier output too
                if cached["accepted"] and not self.review(d, body):
                    self.stats["cached"] += 1
                    out.append({**d, "body": body})
                else:
                    self.stats["rejected"] += 1
                    out.append(d)
                continue
            if self.limit is not None and self.calls >= self.limit:
                self.stats["skipped"] += 1
                out.append(d)
                continue
            self.calls += 1
            try:
                r = self.client.chat(
                    [{"role": "system", "content": SYSTEM},
                     {"role": "user", "content": f"Subject: {d['subject']}\nAuthor: {d['author']}\n\n{d['body']}"}],
                    purpose="document_rewrite", run_id=self.run_id, max_tokens=1500,
                )
                body = _clean(r.content or "")
            except Exception:
                self.stats["errors"] += 1
                out.append(d)
                continue
            reasons = self.review(d, body)
            path.write_text(json.dumps({"accepted": not reasons, "body": body, "reasons": reasons}), encoding="utf-8")
            if reasons:
                self.stats["rejected"] += 1
                out.append(d)
            else:
                self.stats["rewritten"] += 1
                out.append({**d, "body": body})
        return out

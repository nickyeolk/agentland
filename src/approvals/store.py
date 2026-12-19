"""
Human-in-the-loop approval store for high-stakes agent actions.

Agents never execute a refund themselves. They file a refund request here,
and a human approves or rejects it through the /approvals API. Only an
approval executes the payment tool.

In-memory for now; swap for a Postgres table (or a LangGraph checkpointer
interrupt) when the service needs to survive restarts.
"""

import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from enum import Enum
from threading import Lock
from typing import Any


class ApprovalStatus(str, Enum):
    PENDING = "pending"
    REJECTED = "rejected"
    EXECUTED = "executed"
    FAILED = "failed"


@dataclass
class RefundApproval:
    """A refund the agent proposed, awaiting a human decision."""

    ticket_id: str
    correlation_id: str
    customer_id: str
    payment_id: str
    amount: float
    reason: str
    proposed_by: str
    approval_id: str = field(default_factory=lambda: f"APR-{uuid.uuid4().hex[:8]}")
    status: ApprovalStatus = ApprovalStatus.PENDING
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    decided_by: str | None = None
    decided_at: datetime | None = None
    decision_note: str | None = None
    refund_result: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["status"] = self.status.value
        return data


class ApprovalStore:
    """Thread-safe in-memory store of approval requests."""

    def __init__(self) -> None:
        self._items: dict[str, RefundApproval] = {}
        self._lock = Lock()

    def add(self, approval: RefundApproval) -> RefundApproval:
        with self._lock:
            self._items[approval.approval_id] = approval
        return approval

    def get(self, approval_id: str) -> RefundApproval | None:
        return self._items.get(approval_id)

    def list(self, status: ApprovalStatus | None = None) -> list[RefundApproval]:
        items = sorted(self._items.values(), key=lambda a: a.created_at)
        if status is None:
            return items
        return [a for a in items if a.status == status]

    def claim_pending(self, approval_id: str) -> RefundApproval | None:
        """
        Atomically check an approval is still pending, so two reviewers
        cannot both execute the same refund. Returns None if not pending.
        """
        with self._lock:
            approval = self._items.get(approval_id)
            if approval is None or approval.status != ApprovalStatus.PENDING:
                return None
            approval.status = ApprovalStatus.EXECUTED  # provisional; corrected on failure
            return approval

    def clear(self) -> None:
        with self._lock:
            self._items.clear()


_store: ApprovalStore | None = None


def get_approval_store() -> ApprovalStore:
    global _store
    if _store is None:
        _store = ApprovalStore()
    return _store

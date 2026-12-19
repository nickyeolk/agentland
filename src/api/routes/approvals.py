"""
Human-in-the-loop approval endpoints.

Refunds proposed by agents wait here until a person approves or rejects them.
No authentication yet: put this behind your identity provider before exposing it.
"""

from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from src.approvals.service import ApprovalNotPendingError, approve_refund, reject_refund
from src.approvals.store import ApprovalStatus, get_approval_store

router = APIRouter(prefix="/approvals", tags=["approvals"])


class ApprovalDecision(BaseModel):
    approver: str = Field(..., min_length=1, description="Who made the decision")
    note: str | None = Field(default=None, description="Optional reason or comment")


@router.get("")
async def list_approvals(
    status: ApprovalStatus | None = Query(default=ApprovalStatus.PENDING),
) -> list[dict[str, Any]]:
    """List approval requests (pending by default)."""
    return [a.to_dict() for a in get_approval_store().list(status)]


@router.get("/{approval_id}")
async def get_approval(approval_id: str) -> dict[str, Any]:
    approval = get_approval_store().get(approval_id)
    if approval is None:
        raise HTTPException(status_code=404, detail="Approval not found")
    return approval.to_dict()


@router.post("/{approval_id}/approve")
async def approve(approval_id: str, decision: ApprovalDecision) -> dict[str, Any]:
    """Approve a pending refund; this executes it."""
    try:
        approval = await approve_refund(approval_id, decision.approver, decision.note)
    except ApprovalNotPendingError:
        raise HTTPException(status_code=409, detail="Approval not found or already decided") from None
    return approval.to_dict()


@router.post("/{approval_id}/reject")
async def reject(approval_id: str, decision: ApprovalDecision) -> dict[str, Any]:
    """Reject a pending refund; nothing is executed."""
    try:
        approval = reject_refund(approval_id, decision.approver, decision.note)
    except ApprovalNotPendingError:
        raise HTTPException(status_code=409, detail="Approval not found or already decided") from None
    return approval.to_dict()

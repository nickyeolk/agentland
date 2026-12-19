"""
Decisions on pending approvals. The only code path that executes a refund.
"""

from datetime import UTC, datetime

from src.approvals.store import ApprovalStatus, RefundApproval, get_approval_store
from src.observability.logger import get_logger
from src.observability.metrics import record_approval_decision
from src.observability.tracer import add_span_attributes, trace_span
from src.tools.payment import RefundInput
from src.tools.registry import get_tool_registry

logger = get_logger(__name__)


class ApprovalNotPendingError(Exception):
    """The approval does not exist or has already been decided."""


async def approve_refund(approval_id: str, approver: str, note: str | None = None) -> RefundApproval:
    """Approve a pending refund and execute it through the payment tool."""
    store = get_approval_store()
    approval = store.claim_pending(approval_id)
    if approval is None:
        raise ApprovalNotPendingError(approval_id)

    with trace_span(
        "approval.execute_refund",
        {
            "approval_id": approval.approval_id,
            "ticket_id": approval.ticket_id,
            "correlation_id": approval.correlation_id,
            "approver": approver,
        },
    ):
        approval.decided_by = approver
        approval.decided_at = datetime.now(UTC)
        approval.decision_note = note

        payment_tool = get_tool_registry().get("payment_gateway")
        result = None
        if payment_tool is not None:
            result = await payment_tool.execute(
                RefundInput(
                    payment_id=approval.payment_id,
                    customer_id=approval.customer_id,
                    amount=approval.amount,
                    reason=approval.reason[:200],
                )
            )

        ok = bool(result and result.success and result.result and result.result.get("success"))
        approval.status = ApprovalStatus.EXECUTED if ok else ApprovalStatus.FAILED
        approval.refund_result = result.result if result else {"error": "payment_gateway unavailable"}
        add_span_attributes(approval_status=approval.status.value)

    record_approval_decision(action="refund", decision="approved", outcome=approval.status.value)
    logger.info(
        "refund_approval_decided",
        approval_id=approval.approval_id,
        ticket_id=approval.ticket_id,
        correlation_id=approval.correlation_id,
        decision="approved",
        approver=approver,
        status=approval.status.value,
        amount=approval.amount,
    )
    return approval


def reject_refund(approval_id: str, approver: str, note: str | None = None) -> RefundApproval:
    """Reject a pending refund. Nothing is executed."""
    store = get_approval_store()
    approval = store.get(approval_id)
    if approval is None or approval.status != ApprovalStatus.PENDING:
        raise ApprovalNotPendingError(approval_id)

    approval.status = ApprovalStatus.REJECTED
    approval.decided_by = approver
    approval.decided_at = datetime.now(UTC)
    approval.decision_note = note

    record_approval_decision(action="refund", decision="rejected", outcome="rejected")
    logger.info(
        "refund_approval_decided",
        approval_id=approval.approval_id,
        ticket_id=approval.ticket_id,
        correlation_id=approval.correlation_id,
        decision="rejected",
        approver=approver,
        amount=approval.amount,
    )
    return approval

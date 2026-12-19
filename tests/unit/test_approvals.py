"""
Refunds must never execute without a human approval.
"""

from unittest.mock import AsyncMock, patch

import pytest

from src.agents.billing_agent import BillingAgent
from src.approvals.service import ApprovalNotPendingError, approve_refund, reject_refund
from src.approvals.store import ApprovalStatus, get_approval_store

pytestmark = pytest.mark.unit

HISTORY = {
    "payments": [
        {"payment_id": "PAY-002", "amount": 49.99, "date": "2024-12-01", "status": "completed", "description": "Pro"},
        {"payment_id": "PAY-001", "amount": 49.99, "date": "2024-12-01", "status": "completed", "description": "Pro"},
    ]
}


class TestParseRefundRequest:
    def test_valid_request(self):
        text = "Sorry!\nACTION: REQUEST_REFUND | PAYMENT_ID: PAY-002 | AMOUNT: 49.99 | REASON: duplicate"
        req = BillingAgent._parse_refund_request(text, HISTORY)
        assert req == {"payment_id": "PAY-002", "amount": 49.99, "reason": "duplicate"}

    def test_unknown_payment_id_is_rejected(self):
        text = "ACTION: REQUEST_REFUND | PAYMENT_ID: PAY-999 | AMOUNT: 10 | REASON: x"
        assert BillingAgent._parse_refund_request(text, HISTORY) is None

    def test_amount_capped_at_original_payment(self):
        text = "ACTION: REQUEST_REFUND | PAYMENT_ID: PAY-002 | AMOUNT: 5000 | REASON: x"
        assert BillingAgent._parse_refund_request(text, HISTORY)["amount"] == 49.99

    def test_no_action_line(self):
        assert BillingAgent._parse_refund_request("All charges look normal.", HISTORY) is None


class TestBillingAgentDoesNotRefund:
    async def test_refund_is_filed_not_executed(self):
        agent = BillingAgent()
        llm_reply = AsyncMock()
        llm_reply.return_value.content = (
            "I've submitted a refund for review.\n"
            "ACTION: REQUEST_REFUND | PAYMENT_ID: PAY-002 | AMOUNT: 49.99 | REASON: duplicate"
        )
        llm_reply.return_value.prompt_tokens = 10
        llm_reply.return_value.completion_tokens = 10

        payment_tool = agent.tool_registry.get("payment_gateway")
        with patch.object(agent.llm_client, "generate", llm_reply), patch.object(
            payment_tool, "execute", AsyncMock()
        ) as payment_execute:
            db_tool = agent.tool_registry.get("database_query")
            db_result = AsyncMock()
            db_result.return_value.success = True
            db_result.return_value.result = HISTORY
            with patch.object(db_tool, "execute", db_result):
                state = await agent.execute({
                    "ticket_id": "T-1",
                    "correlation_id": "CID-1",
                    "ticket_content": {"subject": "Charged twice", "body": "Please refund"},
                    "customer_context": {"customer_id": "C1", "email": "a@example.com"},
                })

        payment_execute.assert_not_called()
        assert state["resolution"]["status"] == "pending_approval"
        assert state["resolution"]["requires_human"] is True
        assert "ACTION:" not in state["resolution"]["response"]
        pending = get_approval_store().list(ApprovalStatus.PENDING)
        assert len(pending) == 1 and pending[0].payment_id == "PAY-002"


class TestApprovalDecisions:
    def _file(self):
        from src.approvals.store import RefundApproval

        return get_approval_store().add(RefundApproval(
            ticket_id="T-1", correlation_id="CID-1", customer_id="C1",
            payment_id="PAY-002", amount=49.99, reason="duplicate", proposed_by="billing_agent",
        ))

    async def test_approve_executes_refund_once(self):
        approval = self._file()
        with patch("random.random", return_value=0.99):  # mock gateway succeeds
            decided = await approve_refund(approval.approval_id, approver="alice")
        assert decided.status == ApprovalStatus.EXECUTED
        assert decided.decided_by == "alice"
        with pytest.raises(ApprovalNotPendingError):
            await approve_refund(approval.approval_id, approver="bob")

    async def test_failed_gateway_marks_failed(self):
        approval = self._file()
        with patch("random.random", return_value=0.0):  # mock gateway fails
            decided = await approve_refund(approval.approval_id, approver="alice")
        assert decided.status == ApprovalStatus.FAILED

    def test_reject_executes_nothing(self):
        approval = self._file()
        decided = reject_refund(approval.approval_id, approver="alice", note="not a duplicate")
        assert decided.status == ApprovalStatus.REJECTED
        with pytest.raises(ApprovalNotPendingError):
            reject_refund(approval.approval_id, approver="alice")

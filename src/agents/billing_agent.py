"""
Billing Agent - Handles billing issues, refunds, and payment problems.
"""

import re
from typing import Dict, Any, Optional

from src.agents.base import BaseAgent
from src.approvals.store import RefundApproval, get_approval_store
from src.observability.metrics import record_approval_request
from src.agents.prompts.billing import BILLING_AGENT_PROMPT
from src.llm.client import get_llm_client
from src.observability.decorators import trace_agent
from src.tools.registry import get_tool_registry
from src.tools.database import DatabaseQueryInput
from src.tools.email import EmailInput


REFUND_ACTION_PATTERN = re.compile(
    r"^.*ACTION:\s*REQUEST_REFUND"
    r"(?:\s*\|\s*PAYMENT_ID:\s*(?P<payment_id>[^|\n]+))?"
    r"(?:\s*\|\s*AMOUNT:\s*\$?(?P<amount>[0-9]+(?:\.[0-9]+)?))?"
    r"(?:\s*\|\s*REASON:\s*(?P<reason>[^\n]*))?.*$",
    re.MULTILINE,
)


class BillingAgent(BaseAgent):
    """
    Billing agent that handles payment and refund issues.
    """

    def __init__(self):
        super().__init__(name="billing")
        self.llm_client = get_llm_client()
        self.tool_registry = get_tool_registry()

    @trace_agent("billing")
    async def execute(self, state: Dict[str, Any]) -> Dict[str, Any]:
        """
        Handle billing issue.

        Args:
            state: Current agent state

        Returns:
            Updated state with resolution
        """
        # Extract information
        ticket_content = state.get("ticket_content", {})
        subject = ticket_content.get("subject", "")
        body = ticket_content.get("body", "")
        customer_context = state.get("customer_context", {})
        customer_id = customer_context.get("customer_id", "")

        # Get payment history
        tool_calls = []
        payment_history = None

        db_tool = self.tool_registry.get("database_query")
        if db_tool and customer_id:
            result = await db_tool.execute(
                DatabaseQueryInput(
                    query_type="payment_history",
                    customer_id=customer_id,
                    limit=5,
                )
            )
            if result.success:
                payment_history = result.result
                tool_calls.append({
                    "tool": "database_query",
                    "input": {"query_type": "payment_history", "customer_id": customer_id},
                    "output": payment_history,
                })

        # Build context for LLM
        context = f"""Ticket: {subject}
Description: {body}

Customer ID: {customer_id}
Tier: {customer_context.get('tier', 'unknown')}

Payment History (last 5):
{self._format_payment_history(payment_history) if payment_history else 'Not available'}

Analyze this billing issue and provide a solution."""

        # Get LLM response
        response = await self.llm_client.generate(
            system=BILLING_AGENT_PROMPT,
            user_message=context,
            agent_name="billing",
        )

        resolution_text = response.content

        # The agent may only *propose* a refund. Code validates the proposal
        # against this customer's own payment history (never trusting IDs or
        # amounts from the model alone), then files it for human approval.
        refund_request = self._parse_refund_request(resolution_text, payment_history)
        approval: Optional[RefundApproval] = None
        if refund_request:
            approval = get_approval_store().add(
                RefundApproval(
                    ticket_id=state.get("ticket_id", ""),
                    correlation_id=state.get("correlation_id", ""),
                    customer_id=customer_id,
                    payment_id=refund_request["payment_id"],
                    amount=refund_request["amount"],
                    reason=refund_request["reason"] or f"Issue: {subject[:100]}",
                    proposed_by="billing_agent",
                )
            )
            record_approval_request(action="refund", agent="billing")
            tool_calls.append({
                "tool": "refund_approval_request",
                "input": refund_request,
                "output": {"approval_id": approval.approval_id, "status": approval.status.value},
                "success": True,
            })
            self.log_decision(
                decision="Refund proposed for human approval",
                approval_id=approval.approval_id,
                payment_id=refund_request["payment_id"],
                amount=refund_request["amount"],
            )

        # Customer-facing text: drop the machine-readable action line
        resolution_text = REFUND_ACTION_PATTERN.sub("", resolution_text).strip()
        if approval:
            resolution_text += (
                f"\n\nYour refund request of ${approval.amount:.2f} has been submitted for review "
                f"(reference {approval.approval_id}). We'll email you once it's approved."
            )

        # Send confirmation email
        email_tool = self.tool_registry.get("email_sender")
        if email_tool:
            customer_email = customer_context.get("email", "customer@example.com")
            email_result = await email_tool.execute(
                EmailInput(
                    to=customer_email,
                    subject=f"Re: {subject}",
                    body=resolution_text[:500],  # Truncate for email
                )
            )

            if email_result.success:
                tool_calls.append({
                    "tool": "email_sender",
                    "input": {"to": customer_email, "subject": f"Re: {subject}"},
                    "output": email_result.result,
                })

        # Log decision
        self.log_decision(
            decision="Billing issue resolved",
            reasoning="Investigated payment history and provided solution",
        )

        # Update state
        state["resolution"] = {
            "status": "pending_approval" if approval else "resolved",
            "response": resolution_text,
            "requires_human": approval is not None,
        }
        if approval:
            state["resolution"]["approval_id"] = approval.approval_id

        if "agent_interactions" not in state:
            state["agent_interactions"] = []

        state["agent_interactions"].append({
            "agent_name": "billing_agent",
            "timestamp": state.get("timestamp"),
            "action": "resolve",
            "reasoning": "Investigated payment history"
            + ("; refund proposed for human approval" if approval else ""),
            "tool_calls": tool_calls,
            "result": "Refund pending approval" if approval else "Issue resolved",
        })

        # Update metadata
        if "metadata" not in state:
            state["metadata"] = {}
        if "token_usage" not in state["metadata"]:
            state["metadata"]["token_usage"] = {}

        state["metadata"]["token_usage"]["billing"] = {
            "prompt": response.prompt_tokens,
            "completion": response.completion_tokens,
        }

        return state

    @staticmethod
    def _parse_refund_request(
        text: str, payment_history: Optional[Dict[str, Any]]
    ) -> Optional[Dict[str, Any]]:
        """
        Parse and validate an ACTION: REQUEST_REFUND line.

        Returns None unless the payment ID belongs to this customer's history.
        The amount is capped at the original payment amount.
        """
        match = REFUND_ACTION_PATTERN.search(text)
        if not match or not payment_history or not payment_history.get("payments"):
            return None

        payments = {p["payment_id"]: p for p in payment_history["payments"]}
        payment_id = (match.group("payment_id") or "").strip()
        if payment_id not in payments:
            return None
        payment = payments[payment_id]

        try:
            amount = float(match.group("amount")) if match.group("amount") else payment["amount"]
        except ValueError:
            return None
        amount = round(min(max(amount, 0.0), float(payment["amount"])), 2)
        if amount <= 0:
            return None

        return {
            "payment_id": payment_id,
            "amount": amount,
            "reason": (match.group("reason") or "").strip()[:200],
        }

    def _format_payment_history(self, payment_history: Dict[str, Any]) -> str:
        """Format payment history for LLM context."""
        if not payment_history or not payment_history.get("payments"):
            return "No payment history found"

        lines = []
        for payment in payment_history["payments"]:
            lines.append(
                f"- {payment['date']}: ${payment['amount']:.2f} ({payment['status']}) - {payment['description']} [payment_id: {payment['payment_id']}]"
            )
        return "\n".join(lines)

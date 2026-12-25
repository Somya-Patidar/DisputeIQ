"""Customer-scoped dispute evidence for a selected payment."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field
from sqlalchemy import Connection, and_, select

from app.banking.evidence import PaymentUnavailable
from app.db.models import Card, Customer, Dispute, Transaction
from app.investigations.contracts import Instant, InvestigationContext, Money


class DisputeEvidence(BaseModel, extra="forbid", frozen=True):
    dispute_id: UUID
    transaction_id: UUID
    dispute_reference: str
    category: Literal["DUPLICATE", "FAILED_PAYMENT", "MISSING_REFUND"]
    disputed_amount: Money = Field(gt=0)
    status: Literal[
        "OPEN", "UNDER_REVIEW", "AWAITING_INFORMATION", "RESOLVED", "REJECTED", "CLOSED",
    ] | None
    opened_at: Instant
    due_at: Instant | None
    closed_at: Instant | None


def get_existing_disputes(
    db: Connection, context: InvestigationContext, transaction_id: UUID,
) -> tuple[DisputeEvidence, ...]:
    """Return snapshot evidence without inferring earlier dispute transitions."""
    if not isinstance(transaction_id, UUID):
        raise ValueError("Expected a transaction UUID")
    cutoff = context.effective_at
    # Keep the payment row even when every dispute opens after the cutoff.
    query = (
        select(*(getattr(Dispute, name) for name in DisputeEvidence.model_fields))
        .select_from(Transaction)
        .join(Card, Transaction.card_id == Card.card_id)
        .join(Customer, Card.customer_id == Customer.customer_id)
        .outerjoin(Dispute, and_(
            Dispute.transaction_id == Transaction.transaction_id, Dispute.opened_at <= cutoff,
        ))
        .where(
            Customer.customer_id == context.customer_id,
            Transaction.transaction_id == transaction_id,
            Transaction.initiated_at <= cutoff,
        )
        .order_by(Dispute.opened_at, Dispute.dispute_id)
    )
    rows = db.execute(query).mappings().all()
    if not rows:
        raise PaymentUnavailable("Payment unavailable")

    disputes = []
    for row in rows:
        if row["dispute_id"] is None:
            continue
        values = dict(row)
        # A scheduled due date can be known before closure.
        if values["closed_at"] is not None and values["closed_at"] > cutoff:
            values["closed_at"] = values["status"] = None
        elif values["closed_at"] is None and values["status"] in ("RESOLVED", "REJECTED", "CLOSED"):
            values["status"] = None
        disputes.append(DisputeEvidence.model_validate(values))
    return tuple(disputes)

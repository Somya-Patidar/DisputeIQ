"""Read only the customer's visible refunds and their own ledger credits."""

from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import Connection, and_, or_, select

from app.banking.evidence import Posting, mask_refund
from app.banking.search import MAX_CANDIDATES
from app.db.models import Card, Customer, LedgerEntry, Refund, Transaction
from app.investigations.contracts import Instant, InvestigationContext, Money


class RefundCandidate(BaseModel, frozen=True, extra="forbid"):
    refund_id: UUID
    transaction_id: UUID | None
    amount: Money
    status: str | None
    observed_at: Instant
    initiated_at: Instant | None
    issuer_received_at: Instant | None
    failed_at: Instant | None


class RefundTrace(BaseModel, frozen=True, extra="forbid"):
    exact: bool
    candidates: tuple[RefundCandidate, ...]
    credits: tuple[Posting, ...]
    has_more: bool

    @property
    def unallocated_credits(self) -> int:
        unlinked = {r.refund_id for r in self.candidates if r.transaction_id is None}
        return sum(e.refund_id in unlinked for e in self.credits)

    @property
    def linked(self) -> UUID | None:
        if self.exact and not self.has_more and len(self.candidates) == 1:
            return self.candidates[0].transaction_id
        return None


def trace_refund_reference(
    db: Connection, context: InvestigationContext, reference: str, promised: Decimal | None = None,
) -> RefundTrace:
    if not reference.strip() or len(reference) > 100:
        raise ValueError("Invalid refund reference")
    cutoff = context.effective_at
    scope = (
        select(*(getattr(Refund, field) for field in RefundCandidate.model_fields))
        .select_from(Refund).join(Card, Refund.card_id == Card.card_id)
        .join(Customer, Customer.customer_id == Card.customer_id)
        .outerjoin(Transaction, and_(Transaction.card_id == Refund.card_id,
                                    Transaction.transaction_id == Refund.transaction_id))
        .where(Customer.customer_id == context.customer_id, Customer.created_at <= cutoff,
               Card.issued_at <= cutoff, Refund.observed_at <= cutoff,
               or_(Refund.initiated_at.is_(None), Refund.initiated_at <= cutoff),
               or_(Refund.transaction_id.is_(None), Transaction.initiated_at <= cutoff))
        .order_by(Refund.observed_at.desc(), Refund.refund_id).limit(MAX_CANDIDATES + 1)
    )
    rows = db.execute(scope.where(Refund.refund_reference == reference)).mappings().all()
    exact = bool(rows)
    if not rows and promised is not None:
        # Potential unallocated movements only. Never infer allocation from value.
        rows = db.execute(scope.where(Refund.transaction_id.is_(None), Refund.amount == promised)).mappings().all()
    visible = [dict(row) for row in rows[:MAX_CANDIDATES]]
    credits = ()
    if visible:
        query = select(LedgerEntry.__table__).where(
            LedgerEntry.refund_id.in_([r["refund_id"] for r in visible]),
            LedgerEntry.posted_at <= cutoff, LedgerEntry.direction == "CREDIT",
        ).order_by(LedgerEntry.posted_at, LedgerEntry.entry_id)
        credits = tuple(Posting.model_validate(r) for r in db.execute(query).mappings())
    posted = {e.refund_id for e in credits}
    for row in visible:
        mask_refund(row, cutoff, posted)
    return RefundTrace(exact=exact, candidates=tuple(RefundCandidate.model_validate(r) for r in visible),
                       credits=credits, has_more=len(rows) > MAX_CANDIDATES)

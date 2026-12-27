"""Read-only payment attempt discovery within a trusted customer scope."""

from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, Field, model_validator
from sqlalchemy import Connection, select

from app.db.models import Card, Customer, Merchant, Transaction
from app.investigations.contracts import Instant, InvestigationContext, Money

MAX_CANDIDATES = 10


class TransactionSearch(BaseModel, extra="forbid", frozen=True):
    merchant_name: str | None = Field(default=None, pattern=r"\S", max_length=150)
    amount: Money | None = Field(default=None, gt=0)
    merchant_order_reference: str | None = Field(default=None, pattern=r"\S", max_length=100)
    start_at: Instant | None = None
    end_at: Instant | None = None

    @model_validator(mode="after")
    def check_clues(self) -> Self:
        if not self.model_dump(exclude_none=True):
            raise ValueError("At least one search clue is required")
        if self.start_at is not None and self.end_at is not None and self.start_at > self.end_at:
            raise ValueError("Search start must not follow end")
        return self


class TransactionCandidate(BaseModel, extra="forbid", frozen=True):
    transaction_id: UUID
    merchant_name: str
    amount: Money
    currency: Literal["INR"]
    initiated_at: Instant
    merchant_order_reference: str | None


class TransactionSearchResult(BaseModel, extra="forbid", frozen=True):
    candidates: tuple[TransactionCandidate, ...] = Field(max_length=MAX_CANDIDATES)
    has_more: bool


def search_transactions(
    db: Connection, context: InvestigationContext, clues: TransactionSearch,
) -> TransactionSearchResult:
    """Return the newest matching attempts, including both time boundaries."""
    query = (
        select(
            Transaction.transaction_id, Merchant.merchant_name, Transaction.amount,
            Transaction.currency, Transaction.initiated_at, Transaction.merchant_order_reference,
        )
        .select_from(Transaction)
        .join(Card, Transaction.card_id == Card.card_id)
        .join(Customer, Card.customer_id == Customer.customer_id)
        .join(Merchant, Transaction.merchant_id == Merchant.merchant_id)
        .where(
            Customer.customer_id == context.customer_id,
            Transaction.initiated_at <= context.effective_at,
        )
    )
    if clues.merchant_name is not None:
        query = query.where(Merchant.merchant_name.icontains(clues.merchant_name, autoescape=True))
    if clues.amount is not None:
        query = query.where(Transaction.amount == clues.amount)
    if clues.merchant_order_reference is not None:
        query = query.where(Transaction.merchant_order_reference == clues.merchant_order_reference)
    if clues.start_at is not None:
        query = query.where(Transaction.initiated_at >= clues.start_at)
    if clues.end_at is not None:
        query = query.where(Transaction.initiated_at <= clues.end_at)

    query = query.order_by(Transaction.initiated_at.desc(), Transaction.transaction_id.asc())
    rows = db.execute(query.limit(MAX_CANDIDATES + 1)).mappings().all()
    return TransactionSearchResult(
        candidates=tuple(TransactionCandidate.model_validate(row) for row in rows[:MAX_CANDIDATES]),
        has_more=len(rows) > MAX_CANDIDATES,
    )

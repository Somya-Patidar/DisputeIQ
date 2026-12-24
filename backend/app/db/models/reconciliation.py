from datetime import datetime
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import (
    CHAR,
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class Reversal(Base):
    __tablename__ = "reversals"
    __table_args__ = (
        UniqueConstraint("transaction_id", "reversal_id"),
        ForeignKeyConstraint(
            ["transaction_id", "authorization_id"],
            ["authorizations.transaction_id", "authorizations.authorization_id"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["transaction_id", "clearing_id"],
            ["clearing_records.transaction_id", "clearing_records.clearing_id"],
            ondelete="RESTRICT",
        ),
        CheckConstraint("num_nonnulls(authorization_id, clearing_id) = 1", name="target"),
        CheckConstraint("amount > 0 AND amount < 1000000000000", name="amount"),
        CheckConstraint("status IN ('PENDING', 'COMPLETED', 'FAILED')", name="status"),
        CheckConstraint("completed_at >= initiated_at", name="completion_time"),
        CheckConstraint("failed_at >= initiated_at", name="failure_time"),
    )

    reversal_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4, nullable=False)
    transaction_id: Mapped[UUID] = mapped_column(
        ForeignKey("transactions.transaction_id", ondelete="RESTRICT"), nullable=False
    )
    authorization_id: Mapped[UUID | None] = mapped_column(nullable=True)
    clearing_id: Mapped[UUID | None] = mapped_column(nullable=True)
    amount: Mapped[Decimal] = mapped_column(nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    reason_code: Mapped[str | None] = mapped_column(String(50), nullable=True)
    initiated_at: Mapped[datetime] = mapped_column(nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(nullable=True)
    failed_at: Mapped[datetime | None] = mapped_column(nullable=True)


class Refund(Base):
    __tablename__ = "refunds"
    __table_args__ = (
        ForeignKeyConstraint(
            ["card_id", "transaction_id"],
            ["transactions.card_id", "transactions.transaction_id"],
            ondelete="RESTRICT",
        ),
        CheckConstraint("amount > 0 AND amount < 1000000000000", name="amount"),
        CheckConstraint("currency = 'INR'", name="currency"),
        CheckConstraint(
            "status IN ('INITIATED', 'PROCESSING', 'ISSUER_RECEIVED', 'POSTED', 'FAILED')",
            name="status",
        ),
        CheckConstraint("issuer_received_at >= initiated_at", name="receipt_time"),
        CheckConstraint(
            "failed_at >= COALESCE(issuer_received_at, initiated_at)", name="failure_time"
        ),
        Index(None, "transaction_id"),
        Index(None, "card_id", "refund_reference"),
    )

    refund_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4, nullable=False)
    card_id: Mapped[UUID] = mapped_column(
        ForeignKey("cards.card_id", ondelete="RESTRICT"), nullable=False
    )
    transaction_id: Mapped[UUID | None] = mapped_column(nullable=True)
    refund_reference: Mapped[str | None] = mapped_column(String(100), nullable=True)
    amount: Mapped[Decimal] = mapped_column(nullable=False)
    currency: Mapped[str] = mapped_column(CHAR(3), nullable=False)
    status: Mapped[str] = mapped_column(String(30), nullable=False)
    observed_at: Mapped[datetime] = mapped_column(nullable=False)
    initiated_at: Mapped[datetime | None] = mapped_column(nullable=True)
    issuer_received_at: Mapped[datetime | None] = mapped_column(nullable=True)
    failed_at: Mapped[datetime | None] = mapped_column(nullable=True)
    failure_reason: Mapped[str | None] = mapped_column(String(150), nullable=True)


class LedgerEntry(Base):
    __tablename__ = "ledger_entries"
    __table_args__ = (
        ForeignKeyConstraint(
            ["transaction_id", "clearing_id"],
            ["clearing_records.transaction_id", "clearing_records.clearing_id"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["transaction_id", "reversal_id"],
            ["reversals.transaction_id", "reversals.reversal_id"],
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "num_nonnulls(clearing_id, reversal_id, refund_id) = 1", name="source"
        ),
        CheckConstraint(
            "(clearing_id IS NOT NULL AND transaction_id IS NOT NULL AND direction = 'DEBIT')"
            " OR (reversal_id IS NOT NULL AND transaction_id IS NOT NULL AND direction = 'CREDIT')"
            " OR (refund_id IS NOT NULL AND transaction_id IS NULL AND direction = 'CREDIT')",
            name="source_direction",
        ),
        CheckConstraint("amount > 0 AND amount < 1000000000000", name="amount"),
        Index(None, "transaction_id"),
        Index(None, "refund_id"),
    )

    entry_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4, nullable=False)
    transaction_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("transactions.transaction_id", ondelete="RESTRICT"), nullable=True
    )
    clearing_id: Mapped[UUID | None] = mapped_column(nullable=True)
    reversal_id: Mapped[UUID | None] = mapped_column(nullable=True)
    refund_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("refunds.refund_id", ondelete="RESTRICT"), nullable=True
    )
    direction: Mapped[str] = mapped_column(String(10), nullable=False)
    amount: Mapped[Decimal] = mapped_column(nullable=False)
    posted_at: Mapped[datetime] = mapped_column(nullable=False)

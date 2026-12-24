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


class Transaction(Base):
    __tablename__ = "transactions"
    __table_args__ = (
        UniqueConstraint("card_id", "transaction_id"),
        CheckConstraint("amount > 0 AND amount < 1000000000000", name="amount"),
        CheckConstraint("currency = 'INR'", name="currency"),
        CheckConstraint("channel IN ('POS', 'ECOMMERCE')", name="channel"),
        CheckConstraint(
            "processing_status IN ('INITIATED', 'APPROVED', 'DECLINED', 'FAILED', 'UNKNOWN')",
            name="processing_status",
        ),
        Index(None, "card_id", "initiated_at"),
    )

    transaction_id: Mapped[UUID] = mapped_column(
        primary_key=True, default=uuid4, nullable=False
    )
    card_id: Mapped[UUID] = mapped_column(
        ForeignKey("cards.card_id", ondelete="RESTRICT"), nullable=False
    )
    merchant_id: Mapped[UUID] = mapped_column(
        ForeignKey("merchants.merchant_id", ondelete="RESTRICT"), nullable=False
    )
    merchant_order_reference: Mapped[str | None] = mapped_column(String(100), nullable=True)
    amount: Mapped[Decimal] = mapped_column(nullable=False)
    currency: Mapped[str] = mapped_column(CHAR(3), nullable=False)
    channel: Mapped[str] = mapped_column(String(20), nullable=False)
    processing_status: Mapped[str] = mapped_column(String(30), nullable=False)
    response_code: Mapped[str | None] = mapped_column(String(20), nullable=True)
    initiated_at: Mapped[datetime] = mapped_column(nullable=False)


class Authorization(Base):
    __tablename__ = "authorizations"
    __table_args__ = (
        UniqueConstraint("transaction_id", "authorization_id"),
        CheckConstraint("amount > 0 AND amount < 1000000000000", name="amount"),
        CheckConstraint(
            "status IN ('PENDING', 'APPROVED', 'DECLINED', 'PARTIALLY_CAPTURED', "
            "'CAPTURED', 'RELEASED', 'EXPIRED')",
            name="status",
        ),
        CheckConstraint("authorized_at >= requested_at", name="approval_time"),
        CheckConstraint(
            "expires_at >= COALESCE(authorized_at, requested_at)", name="expiry_time"
        ),
        CheckConstraint(
            "released_at >= COALESCE(authorized_at, requested_at)", name="release_time"
        ),
    )

    authorization_id: Mapped[UUID] = mapped_column(
        primary_key=True, default=uuid4, nullable=False
    )
    transaction_id: Mapped[UUID] = mapped_column(
        ForeignKey("transactions.transaction_id", ondelete="RESTRICT"), nullable=False
    )
    authorization_code: Mapped[str | None] = mapped_column(String(30), nullable=True)
    amount: Mapped[Decimal] = mapped_column(nullable=False)
    status: Mapped[str] = mapped_column(String(30), nullable=False)
    authorized_at: Mapped[datetime | None] = mapped_column(nullable=True)
    requested_at: Mapped[datetime] = mapped_column(nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(nullable=True)
    released_at: Mapped[datetime | None] = mapped_column(nullable=True)


class ClearingRecord(Base):
    __tablename__ = "clearing_records"
    __table_args__ = (
        UniqueConstraint("transaction_id", "clearing_id"),
        ForeignKeyConstraint(
            ["transaction_id", "authorization_id"],
            ["authorizations.transaction_id", "authorizations.authorization_id"],
            ondelete="RESTRICT",
        ),
        CheckConstraint("amount > 0 AND amount < 1000000000000", name="amount"),
        CheckConstraint("status IN ('RECEIVED', 'ACCEPTED', 'REJECTED')", name="status"),
        CheckConstraint("processed_at >= received_at", name="processing_time"),
    )

    clearing_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4, nullable=False)
    transaction_id: Mapped[UUID] = mapped_column(
        ForeignKey("transactions.transaction_id", ondelete="RESTRICT"), nullable=False
    )
    authorization_id: Mapped[UUID | None] = mapped_column(nullable=True)
    network_reference: Mapped[str | None] = mapped_column(String(100), nullable=True)
    amount: Mapped[Decimal] = mapped_column(nullable=False)
    status: Mapped[str] = mapped_column(String(30), nullable=False)
    received_at: Mapped[datetime] = mapped_column(nullable=False)
    processed_at: Mapped[datetime | None] = mapped_column(nullable=True)

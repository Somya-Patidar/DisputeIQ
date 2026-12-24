from datetime import datetime
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, ForeignKey, Index, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class Dispute(Base):
    __tablename__ = "disputes"
    __table_args__ = (
        UniqueConstraint("dispute_reference"),
        CheckConstraint("btrim(dispute_reference) <> ''", name="reference"),
        CheckConstraint(
            "category IN ('DUPLICATE', 'FAILED_PAYMENT', 'MISSING_REFUND')", name="category"
        ),
        CheckConstraint(
            "disputed_amount > 0 AND disputed_amount < 1000000000000", name="disputed_amount"
        ),
        CheckConstraint(
            "status IN ('OPEN', 'UNDER_REVIEW', 'AWAITING_INFORMATION', "
            "'RESOLVED', 'REJECTED', 'CLOSED')",
            name="status",
        ),
        CheckConstraint("due_at >= opened_at", name="due_time"),
        CheckConstraint("closed_at >= opened_at", name="close_time"),
        Index(None, "transaction_id"),
    )

    dispute_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4, nullable=False)
    transaction_id: Mapped[UUID] = mapped_column(
        ForeignKey("transactions.transaction_id", ondelete="RESTRICT"), nullable=False
    )
    dispute_reference: Mapped[str] = mapped_column(String(50), nullable=False)
    category: Mapped[str] = mapped_column(String(30), nullable=False)
    disputed_amount: Mapped[Decimal] = mapped_column(nullable=False)
    status: Mapped[str] = mapped_column(String(30), nullable=False)
    opened_at: Mapped[datetime] = mapped_column(nullable=False)
    due_at: Mapped[datetime | None] = mapped_column(nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(nullable=True)

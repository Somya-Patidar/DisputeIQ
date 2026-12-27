from datetime import datetime
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, FetchedValue, ForeignKey, Numeric, String, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class Investigation(Base):
    __tablename__ = "investigations"
    __table_args__ = (
        CheckConstraint("jsonb_typeof(complaint) = 'object'", name="complaint_object"),
        CheckConstraint("jsonb_typeof(outcome) = 'object'", name="outcome_object"),
        CheckConstraint("completed_at >= created_at", name="completion_time"),
        CheckConstraint(
            "net_deduction > '-Infinity' AND net_deduction < 'Infinity' "
            "AND scale(net_deduction) <= 2", name="net_deduction",
        ),
        CheckConstraint(
            "outstanding_excess >= 0 AND outstanding_excess < 'Infinity' "
            "AND scale(outstanding_excess) <= 2", name="outstanding_excess",
        ),
        CheckConstraint(
            "(execution_status = 'running' AND completed_at IS NULL AND outcome IS NULL "
            "AND net_deduction IS NULL AND outstanding_excess IS NULL AND failure_code IS NULL) OR "
            "(execution_status = 'completed' AND completed_at IS NOT NULL AND outcome IS NOT NULL "
            "AND failure_code IS NULL) OR "
            "(execution_status = 'failed' AND completed_at IS NOT NULL AND outcome IS NULL "
            "AND net_deduction IS NULL AND outstanding_excess IS NULL "
            "AND failure_code IS NOT NULL AND failure_code ~ '[^[:space:]]')",
            name="lifecycle",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    customer_id: Mapped[UUID] = mapped_column(
        ForeignKey("customers.customer_id", ondelete="RESTRICT"), nullable=False
    )
    employee_id: Mapped[UUID] = mapped_column(nullable=False)
    effective_at: Mapped[datetime] = mapped_column(nullable=False)
    created_at: Mapped[datetime] = mapped_column(server_default=text("clock_timestamp()"))
    # Fetch implicit SQL NULLs instead of writing restricted columns on ORM insert.
    completed_at: Mapped[datetime | None] = mapped_column(server_default=FetchedValue())
    execution_status: Mapped[str] = mapped_column(String, server_default="running")
    complaint: Mapped[dict[str, object]] = mapped_column(JSONB(none_as_null=True))
    net_deduction: Mapped[Decimal | None] = mapped_column(
        Numeric(asdecimal=True), server_default=FetchedValue()
    )
    outstanding_excess: Mapped[Decimal | None] = mapped_column(
        Numeric(asdecimal=True), server_default=FetchedValue()
    )
    outcome: Mapped[dict[str, object] | None] = mapped_column(
        JSONB(none_as_null=True), server_default=FetchedValue()
    )
    failure_code: Mapped[str | None] = mapped_column(String, server_default=FetchedValue())

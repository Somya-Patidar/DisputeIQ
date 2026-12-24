from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import CHAR, CheckConstraint, ForeignKey, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class Customer(Base):
    __tablename__ = "customers"

    customer_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4, nullable=False)
    full_name: Mapped[str] = mapped_column(String(150), nullable=False)
    created_at: Mapped[datetime] = mapped_column(nullable=False)


class Card(Base):
    __tablename__ = "cards"
    __table_args__ = (
        CheckConstraint("last_four ~ '^[0-9]{4}$'", name="last_four"),
        CheckConstraint("network = 'VISA'", name="network"),
        CheckConstraint("card_type = 'DEBIT'", name="card_type"),
        CheckConstraint("status IN ('ACTIVE', 'BLOCKED', 'EXPIRED')", name="status"),
        Index(None, "customer_id"),
    )

    card_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4, nullable=False)
    customer_id: Mapped[UUID] = mapped_column(
        ForeignKey("customers.customer_id", ondelete="RESTRICT"), nullable=False
    )
    last_four: Mapped[str] = mapped_column(CHAR(4), nullable=False)
    network: Mapped[str] = mapped_column(String(20), nullable=False)
    card_type: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    issued_at: Mapped[datetime] = mapped_column(nullable=False)


class Merchant(Base):
    __tablename__ = "merchants"
    __table_args__ = (CheckConstraint("country_code = 'IN'", name="country_code"),)

    merchant_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4, nullable=False)
    merchant_name: Mapped[str] = mapped_column(String(150), nullable=False)
    merchant_category_code: Mapped[str | None] = mapped_column(CHAR(4), nullable=True)
    country_code: Mapped[str] = mapped_column(CHAR(2), nullable=False)

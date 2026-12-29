"""Operational records outside the frozen banking dataset."""

from datetime import datetime
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, ForeignKey, ForeignKeyConstraint, Index, Numeric, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class ActionProposal(Base):
    """One bounded operation with exactly two debit identities on one or two attempts."""

    __tablename__ = "action_proposals"
    __table_args__ = (
        UniqueConstraint("investigation_id", "version"),
        UniqueConstraint("investigation_id", "evidence_digest"),
        UniqueConstraint("id", "employee_id"),
        Index("ix_action_proposals_current", "investigation_id", unique=True,
              postgresql_where=text("status <> 'invalidated'")),
        CheckConstraint("version > 0", name="version"),
        CheckConstraint("kind = 'register_duplicate' AND currency = 'INR'", name="operation"),
        CheckConstraint("amount > 0 AND amount < 1000000000000 AND scale(amount) <= 2", name="amount"),
        CheckConstraint("debit_a < debit_b", name="canonical_debits"),
        CheckConstraint("related_transaction_id IS NULL OR transaction_id < related_transaction_id",
                        name="canonical_attempts"),
        CheckConstraint("evidence_digest ~ '^[0-9a-f]{64}$'", name="digest"),
        CheckConstraint("jsonb_typeof(policy_refs) = 'array' AND jsonb_array_length(policy_refs) > 0",
                        name="policy"),
        CheckConstraint("status IN ('pending','approved','rejected','executed','invalidated','failed')",
                        name="status"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    investigation_id: Mapped[UUID] = mapped_column(ForeignKey("investigations.id"))
    customer_id: Mapped[UUID] = mapped_column(ForeignKey("customers.customer_id"))
    employee_id: Mapped[UUID]
    version: Mapped[int]
    kind: Mapped[str]
    amount: Mapped[Decimal] = mapped_column(Numeric(asdecimal=True))
    currency: Mapped[str]
    transaction_id: Mapped[UUID] = mapped_column(ForeignKey("transactions.transaction_id"))
    related_transaction_id: Mapped[UUID | None] = mapped_column(ForeignKey("transactions.transaction_id"))
    debit_a: Mapped[UUID] = mapped_column(ForeignKey("ledger_entries.entry_id"))
    debit_b: Mapped[UUID] = mapped_column(ForeignKey("ledger_entries.entry_id"))
    evidence_digest: Mapped[str]
    policy_refs: Mapped[list[dict[str, str]]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(server_default=text("clock_timestamp()"))
    status: Mapped[str] = mapped_column(server_default=text("'pending'"))


class ActionDecision(Base):
    __tablename__ = "action_decisions"
    __table_args__ = (
        ForeignKeyConstraint(["action_id", "employee_id"], ["action_proposals.id", "action_proposals.employee_id"]),
        UniqueConstraint("action_id", "decision"),
        CheckConstraint("decision IN ('approved','rejected')", name="decision"),
    )

    action_id: Mapped[UUID] = mapped_column(primary_key=True)
    employee_id: Mapped[UUID]
    decision: Mapped[str]
    decided_at: Mapped[datetime] = mapped_column(server_default=text("clock_timestamp()"))


class DisputeRegistration(Base):
    """The registration itself is the execution receipt."""

    __tablename__ = "dispute_registrations"
    __table_args__ = (
        ForeignKeyConstraint(["action_id", "decision"], ["action_decisions.action_id", "action_decisions.decision"]),
        CheckConstraint("decision = 'approved'", name="approved"),
    )

    action_id: Mapped[UUID] = mapped_column(primary_key=True)
    decision: Mapped[str] = mapped_column(server_default=text("'approved'"))
    reference: Mapped[UUID] = mapped_column(unique=True, default=uuid4)
    registered_at: Mapped[datetime] = mapped_column(server_default=text("clock_timestamp()"))


class RegisteredPayment(Base):
    """Database-populated duplicate-dispute claims. One claim per payment attempt."""

    __tablename__ = "registered_payments"
    transaction_id: Mapped[UUID] = mapped_column(ForeignKey("transactions.transaction_id"), primary_key=True)
    action_id: Mapped[UUID] = mapped_column(ForeignKey("dispute_registrations.action_id"), index=True)


class ActionAuditEvent(Base):
    __tablename__ = "action_audit_events"
    __table_args__ = (
        ForeignKeyConstraint(["action_id", "employee_id"], ["action_proposals.id", "action_proposals.employee_id"]),
        Index(None, "action_id", "created_at"),
        CheckConstraint("event IN ('recovered','proposed','approved','rejected','executed','invalidated','failed')",
                        name="event"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    action_id: Mapped[UUID]
    employee_id: Mapped[UUID]
    event: Mapped[str] = mapped_column(server_default=text("'proposed'"))
    created_at: Mapped[datetime] = mapped_column(server_default=text("clock_timestamp()"))

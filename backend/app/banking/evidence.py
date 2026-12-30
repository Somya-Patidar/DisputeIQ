"""Customer-scoped payment evidence. A null status means its timing is unverified."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import ColumnElement, Connection, select, tuple_
from sqlalchemy.orm import InstrumentedAttribute

from app.banking.search import TransactionCandidate
from app.db.base import Base
from app.db.models import (
    Authorization, Card, ClearingRecord, Customer, LedgerEntry, Merchant,
    Refund, Reversal, Transaction,
)
from app.investigations.contracts import Instant, InvestigationContext, Money


class PaymentTransaction(TransactionCandidate):
    merchant_id: UUID
    channel: Literal["POS", "ECOMMERCE"]
    processing_status: str | None


class AuthorizationEvidence(BaseModel, extra="forbid", frozen=True):
    authorization_id: UUID
    transaction_id: UUID
    amount: Money
    status: str | None
    requested_at: Instant
    authorized_at: Instant | None
    expires_at: Instant | None
    released_at: Instant | None


class ClearingEvidence(BaseModel, extra="forbid", frozen=True):
    clearing_id: UUID
    transaction_id: UUID
    authorization_id: UUID | None
    network_reference: str | None
    amount: Money
    status: str | None
    received_at: Instant
    processed_at: Instant | None


class ReversalEvidence(BaseModel, extra="forbid", frozen=True):
    reversal_id: UUID
    transaction_id: UUID
    authorization_id: UUID | None
    clearing_id: UUID | None
    amount: Money
    status: str | None
    initiated_at: Instant
    completed_at: Instant | None
    failed_at: Instant | None


class RefundEvidence(BaseModel, extra="forbid", frozen=True):
    refund_id: UUID
    transaction_id: UUID
    refund_reference: str | None
    amount: Money
    currency: Literal["INR"]
    status: str | None
    observed_at: Instant
    initiated_at: Instant | None
    issuer_received_at: Instant | None
    failed_at: Instant | None


class Posting(BaseModel, extra="forbid", frozen=True):
    entry_id: UUID
    transaction_id: UUID | None
    clearing_id: UUID | None
    reversal_id: UUID | None
    refund_id: UUID | None
    direction: Literal["DEBIT", "CREDIT"]
    amount: Money
    posted_at: Instant


class PaymentEvidence(BaseModel, extra="forbid", frozen=True):
    transaction: PaymentTransaction
    authorizations: tuple[AuthorizationEvidence, ...]
    clearings: tuple[ClearingEvidence, ...]
    reversals: tuple[ReversalEvidence, ...]
    refunds: tuple[RefundEvidence, ...]
    ledger_entries: tuple[Posting, ...]


class PaymentUnavailable(Exception):
    """The payment is outside the visible scope or does not exist."""


def get_payment_evidence(
    db: Connection, context: InvestigationContext, transaction_id: UUID,
) -> PaymentEvidence:
    """Recheck scope on every read. Never infer an earlier lifecycle status."""
    if not isinstance(transaction_id, UUID):
        raise ValueError("Expected a transaction UUID")
    cutoff = context.effective_at
    scope = (
        select(Transaction.transaction_id)
        .join(Card, Transaction.card_id == Card.card_id)
        .join(Customer, Card.customer_id == Customer.customer_id)
        .where(Customer.customer_id == context.customer_id,
               Transaction.transaction_id == transaction_id, Transaction.initiated_at <= cutoff)
    )
    payment = db.execute(
        scope.join(Merchant, Transaction.merchant_id == Merchant.merchant_id).add_columns(
            Merchant.merchant_id, Merchant.merchant_name, Transaction.merchant_order_reference,
            Transaction.amount, Transaction.currency, Transaction.channel,
            Transaction.initiated_at, Transaction.processing_status,
        )
    ).mappings().one_or_none()
    if payment is None:
        raise PaymentUnavailable("Payment unavailable")

    def events(
        model: type[Base], contract: type[BaseModel], time: InstrumentedAttribute[datetime],
        key: InstrumentedAttribute[UUID], *filters: ColumnElement[bool],
    ) -> list[dict]:
        # The output contract is the column allowlist for each event table.
        columns = [getattr(model, name) for name in contract.model_fields]
        query = select(*columns).where(*filters, time <= cutoff).order_by(time, key)
        return [dict(row) for row in db.execute(query).mappings()]

    # A visible partial capture alone cannot date a final capture status.
    later_capture = select(ClearingRecord.clearing_id).where(
        ClearingRecord.transaction_id == Authorization.transaction_id,
        ClearingRecord.authorization_id == Authorization.authorization_id,
        ClearingRecord.status == "ACCEPTED",
        ClearingRecord.processed_at.is_(None) | (ClearingRecord.processed_at > cutoff),
    ).exists()
    auth_query = select(
        *(getattr(Authorization, name) for name in AuthorizationEvidence.model_fields),
        later_capture.label("later_capture"),
    ).where(
        Authorization.transaction_id.in_(scope), Authorization.requested_at <= cutoff,
    ).order_by(Authorization.requested_at, Authorization.authorization_id)
    auths = [dict(row) for row in db.execute(auth_query).mappings()]
    clearings = events(ClearingRecord, ClearingEvidence, ClearingRecord.received_at,
                       ClearingRecord.clearing_id, ClearingRecord.transaction_id.in_(scope))
    reversals = events(Reversal, ReversalEvidence, Reversal.initiated_at,
                       Reversal.reversal_id, Reversal.transaction_id.in_(scope))
    linked = (
        tuple_(Refund.transaction_id, Refund.card_id).in_(scope.add_columns(Transaction.card_id)),
        Refund.initiated_at.is_(None) | (Refund.initiated_at <= cutoff),
    )
    refunds = events(Refund, RefundEvidence, Refund.observed_at, Refund.refund_id, *linked)
    # Refund postings have NULL transaction_id. Follow only visible, linked refunds.
    refund_ids = select(Refund.refund_id).where(*linked, Refund.observed_at <= cutoff)
    postings = events(LedgerEntry, Posting, LedgerEntry.posted_at, LedgerEntry.entry_id,
                      LedgerEntry.transaction_id.in_(scope) | LedgerEntry.refund_id.in_(refund_ids))

    return _snapshot(cutoff, dict(payment), auths, clearings, reversals, refunds, postings)


def _snapshot(
    cutoff: datetime, transaction: dict, auths: list[dict], clearings: list[dict],
    reversals: list[dict], refunds: list[dict], postings: list[dict],
) -> PaymentEvidence:
    """Redact undated or later outcomes on the local projection, keeping scheduled expiry."""
    def mask_later(row: dict, *fields: str) -> None:
        for field in fields:
            if row[field] is not None and row[field] > cutoff:
                row[field] = row["status"] = None

    captured = set()
    for row in clearings:
        mask_later(row, "processed_at")
        if row["processed_at"] is None and row["status"] != "RECEIVED":
            row["status"] = None
        if row["status"] == "ACCEPTED":
            captured.add(row["authorization_id"])
    for row in auths:
        mask_later(row, "authorized_at", "released_at")
        status = row["status"]
        capture_unverified = row.pop("later_capture") or row["authorization_id"] not in captured
        if (status in ("CAPTURED", "PARTIALLY_CAPTURED") and capture_unverified
                or status == "DECLINED"
                or status == "RELEASED" and row["released_at"] is None
                or status == "EXPIRED" and (not row["expires_at"] or row["expires_at"] > cutoff)
                or status == "APPROVED" and row["authorized_at"] is None):
            row["status"] = None
    for row in reversals:
        mask_later(row, "completed_at", "failed_at")
        if (row["status"] == "COMPLETED" and not row["completed_at"]
                or row["status"] == "FAILED" and not row["failed_at"]):
            row["status"] = None
    posted = {e["refund_id"] for e in postings}
    for row in refunds:
        mask_refund(row, cutoff, posted)

    # There is no response timestamp for a decline or failure on the payment attempt.
    if transaction["processing_status"] in ("DECLINED", "FAILED") or (
        transaction["processing_status"] == "APPROVED" and not any(a["authorized_at"] for a in auths)
    ):
        transaction["processing_status"] = None
    return PaymentEvidence.model_validate(dict(
        transaction=transaction, authorizations=auths, clearings=clearings,
        reversals=reversals, refunds=refunds, ledger_entries=postings,
    ))


def mask_refund(row: dict, cutoff: datetime, posted: set[UUID | None]) -> None:
    """Use identical historical visibility for both purchase and reference reads."""
    for field in ("issuer_received_at", "failed_at"):
        if row[field] is not None and row[field] > cutoff:
            row[field] = row["status"] = None
    if (row["status"] == "POSTED" and row["refund_id"] not in posted
            or row["status"] == "FAILED" and not row["failed_at"]
            or row["status"] == "ISSUER_RECEIVED" and not row["issuer_received_at"]):
        row["status"] = None

"""Reconcile one receipt and one scoped payment at the approved snapshot."""

from collections.abc import Callable
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, Field

from app.banking.evidence import (
    ClearingEvidence, PaymentEvidence, Posting, RefundEvidence,
    ReversalEvidence,
)
from app.banking.search import TransactionCandidate
from app.investigations.contracts import AggregateMoney, Money, Receipt

ZERO = Decimal("0.00")
NonnegativeTotal = Annotated[AggregateMoney, Field(ge=0)]


class ReconciliationResult(BaseModel, extra="forbid", frozen=True):
    determination: Literal["determined", "indeterminate"]
    transaction_id: UUID
    receipt_reference: str | None
    purchase_obligation: Money | None
    gross_posted_debits: NonnegativeTotal
    posted_reversal_credits: NonnegativeTotal
    posted_refund_credits: NonnegativeTotal
    net_deduction: AggregateMoney | None
    outstanding_excess: NonnegativeTotal | None
    entry_ids: tuple[UUID, ...]
    authorization_ids: tuple[UUID, ...]
    clearing_ids: tuple[UUID, ...]
    reversal_ids: tuple[UUID, ...]
    refund_ids: tuple[UUID, ...]
    reasons: tuple[str, ...]


def _unique[T](rows: tuple[T, ...], key: Callable[[T], UUID]) -> dict[UUID, T]:
    index: dict[UUID, T] = {}
    for row in rows:
        if index.setdefault(key(row), row) != row:
            raise ValueError("Conflicting evidence for the same identity")
    return index


def matches_receipt(tx: TransactionCandidate, receipt: Receipt) -> bool:
    return (
        receipt.merchant_name == tx.merchant_name
        and receipt.order_reference == tx.merchant_order_reference
        and receipt.currency == tx.currency
        and receipt.amount == tx.amount
        and receipt.issued_at >= tx.initiated_at
    )


def _check_debits(
    payment: PaymentEvidence, clearings: dict[UUID, ClearingEvidence],
    debits: dict[UUID, list[Posting]], issues: set[str],
) -> None:
    tx = payment.transaction
    auths = _unique(payment.authorizations, lambda a: a.authorization_id)
    if (tx.processing_status != "APPROVED" or len(auths) != 1 or len(clearings) not in (1, 2)
            or debits.keys() != clearings.keys()):
        issues.add("unsupported_payment")
    for key, clearing in clearings.items():
        auth = auths.get(clearing.authorization_id) if clearing.authorization_id else None
        if (auth is None or auth.transaction_id != tx.transaction_id or auth.amount != tx.amount
                or auth.status != "CAPTURED" or auth.authorized_at is None
                or not tx.initiated_at <= auth.requested_at <= auth.authorized_at <= clearing.received_at):
            issues.add("unverified_authorization")
        entries = debits.get(key, [])
        if (clearing.transaction_id != tx.transaction_id or clearing.status != "ACCEPTED"
                or clearing.amount != tx.amount or clearing.processed_at is None
                or clearing.processed_at < clearing.received_at or len(entries) != 1
                or entries[0].amount != clearing.amount or entries[0].posted_at < clearing.processed_at):
            issues.add("unverified_clearing")


def _check_reversals(
    reversals: dict[UUID, ReversalEvidence], debits: dict[UUID, list[Posting]],
    credits: dict[UUID, list[Posting]], issues: set[str],
) -> None:
    by_clearing: dict[UUID, Decimal] = {}
    for key, reversal in reversals.items():
        original = debits.get(reversal.clearing_id, []) if reversal.clearing_id else []
        if (not original or reversal.authorization_id is not None
                or any(e.posted_at > reversal.initiated_at for e in original)):
            issues.add("unverified_reversal_target")
        entries = credits.get(key, [])
        posted = sum((e.amount for e in entries), ZERO)
        if reversal.clearing_id is not None and original and entries:
            target = reversal.clearing_id
            by_clearing[target] = by_clearing.get(target, ZERO) + posted
        if not entries:
            issues.add("reversal_without_credit")
        elif (reversal.status != "COMPLETED" or reversal.failed_at is not None
              or reversal.completed_at is None or reversal.completed_at < reversal.initiated_at
              or any(e.posted_at < reversal.completed_at for e in entries)
              or posted != reversal.amount):
            issues.add("reversal_conflict")

    for target, posted in by_clearing.items():
        original_total = sum((e.amount for e in debits[target]), ZERO)
        if posted > original_total:
            issues.add("clearing_over_credit")


def _attributable(
    entry: Posting, transaction_id: UUID, clearings: dict[UUID, ClearingEvidence],
    reversals: dict[UUID, ReversalEvidence], refunds: dict[UUID, RefundEvidence],
) -> bool:
    """Validate source and direction independently of processing status."""
    sources = (entry.clearing_id, entry.reversal_id, entry.refund_id)
    if entry.amount <= ZERO or sum(source is not None for source in sources) != 1:
        return False
    if entry.refund_id is not None:
        refund = refunds.get(entry.refund_id)
        return (entry.direction == "CREDIT" and entry.transaction_id is None
                and refund is not None and refund.transaction_id == transaction_id)
    if entry.transaction_id != transaction_id:
        return False
    if entry.clearing_id is not None:
        # A direct debit remains observable even when its clearing needs review.
        return entry.direction == "DEBIT"
    reversal = reversals.get(entry.reversal_id) if entry.reversal_id else None
    if (entry.direction != "CREDIT" or reversal is None or reversal.transaction_id != transaction_id
            or reversal.authorization_id is not None or reversal.clearing_id is None):
        return False
    target = clearings.get(reversal.clearing_id)
    return target is not None and target.transaction_id == transaction_id


def reconcile_payment(payment: PaymentEvidence, receipt: Receipt | None) -> ReconciliationResult:
    """Totals include only attributable postings. Determination concerns financial evidence only."""
    tx = payment.transaction
    issues: set[str] = set()
    if receipt is None or not matches_receipt(tx, receipt):
        issues.add("missing_receipt" if receipt is None else "receipt_mismatch")
        receipt = None

    clearings = _unique(payment.clearings, lambda c: c.clearing_id)
    reversals = _unique(payment.reversals, lambda r: r.reversal_id)
    refunds = _unique(payment.refunds, lambda r: r.refund_id)
    entries = _unique(payment.ledger_entries, lambda e: e.entry_id)
    if refunds:
        issues.add("refund_review")
    if any(r.transaction_id != tx.transaction_id for r in reversals.values()):
        issues.add("unverified_reversal_target")

    debits: dict[UUID, list[Posting]] = {}
    credits: dict[UUID, list[Posting]] = {}
    counted: list[UUID] = []
    gross = restored = refunded = ZERO
    for entry in entries.values():
        if entry.transaction_id is not None and entry.transaction_id != tx.transaction_id:
            issues.add("foreign_posting")
            continue
        if not _attributable(entry, tx.transaction_id, clearings, reversals, refunds):
            issues.add("ambiguous_posting")
            continue
        if entry.clearing_id is not None:
            debits.setdefault(entry.clearing_id, []).append(entry)
            gross += entry.amount
        elif entry.reversal_id is not None:
            credits.setdefault(entry.reversal_id, []).append(entry)
            restored += entry.amount
        else:
            refunded += entry.amount
        counted.append(entry.entry_id)

    _check_debits(payment, clearings, debits, issues)
    _check_reversals(reversals, debits, credits, issues)
    obligation = receipt.amount if receipt else None
    net = None if "ambiguous_posting" in issues else gross - restored - refunded
    excess = None
    if net is not None and obligation is not None:
        excess = max(ZERO, net - obligation)
    if net is not None and net < (obligation or ZERO) and (restored or refunded):
        issues.add("over_credit")

    if issues:
        reasons = tuple(sorted(issues))
    elif len(debits) == 1:
        reasons = ("single_debit",)
    elif not restored:
        reasons = ("duplicate_debit",)
    elif excess:
        reasons = ("partial_reversal",)
    else:
        reasons = ("duplicate_reversed",)

    return ReconciliationResult(
        determination="indeterminate" if issues else "determined", reasons=reasons,
        transaction_id=tx.transaction_id, receipt_reference=receipt.order_reference if receipt else None,
        purchase_obligation=obligation, gross_posted_debits=gross,
        posted_reversal_credits=restored, posted_refund_credits=refunded,
        net_deduction=net, outstanding_excess=excess, entry_ids=tuple(sorted(counted)),
        authorization_ids=tuple(sorted({a.authorization_id for a in payment.authorizations})),
        clearing_ids=tuple(sorted(clearings)), reversal_ids=tuple(sorted(reversals)),
        refund_ids=tuple(sorted(refunds)),
    )

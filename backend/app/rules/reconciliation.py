"""Reconcile scoped postings, payment corrections and authorization holds."""

from collections.abc import Callable
from datetime import datetime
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
                or clearing.processed_at < clearing.received_at
                or len(entries) not in ((1, 2) if len(clearings) == 1 else (1,))
                or any(e.amount != clearing.amount or e.posted_at < clearing.processed_at
                       for e in entries)):
            issues.add("unverified_clearing")


def _check_reversals(
    reversals: dict[UUID, ReversalEvidence], debits: dict[UUID, list[Posting]],
    credits: dict[UUID, list[Posting]], issues: set[str],
) -> None:
    by_clearing: dict[UUID, Decimal] = {}
    latest = max((e.posted_at for rows in debits.values() for e in rows), default=None)
    for key, reversal in reversals.items():
        original = debits.get(reversal.clearing_id, []) if reversal.clearing_id else []
        if (not original or reversal.authorization_id is not None
                or any(e.posted_at > reversal.initiated_at for e in original)):
            issues.add("unverified_reversal_target")
        entries = credits.get(key, [])
        if entries and latest is not None and reversal.initiated_at < latest:
            issues.add("reversal_before_debit")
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


def _check_refunds(
    payment: PaymentEvidence, refunds: dict[UUID, RefundEvidence],
    entries: dict[UUID, Posting], issues: set[str],
) -> None:
    debits = [entry for entry in entries.values() if entry.direction == "DEBIT"]
    for key, refund in refunds.items():
        postings = [e for e in entries.values() if e.refund_id == key]
        if (refund.transaction_id != payment.transaction.transaction_id
                or refund.status != "POSTED" or refund.failed_at is not None
                or refund.initiated_at is None or refund.issuer_received_at is None
                or not payment.transaction.initiated_at <= refund.initiated_at <= refund.issuer_received_at
                or any(e.posted_at < refund.issuer_received_at for e in postings)
                or any(e.posted_at > refund.initiated_at for e in debits)
                or not postings or sum((e.amount for e in postings), ZERO) != refund.amount):
            issues.add("refund_review")
            if not postings and refund.status in ("INITIATED", "PROCESSING", "ISSUER_RECEIVED", "FAILED"):
                issues.add("refund_failed" if refund.status == "FAILED" else "refund_pending")


def duplicate_reason(restored: Decimal, refunded: Decimal, excess: Decimal) -> str:
    if restored and refunded:
        return "partial_combined_correction" if excess else "duplicate_corrected"
    if refunded:
        return "partial_refund" if excess else "duplicate_refunded"
    if restored:
        return "partial_reversal" if excess else "duplicate_reversed"
    return "duplicate_debit"


def _check_snapshot(payment: PaymentEvidence, cutoff: datetime) -> None:
    """All observed events must be visible. Scheduled expiries can be in the future."""
    times: list[datetime | None] = [payment.transaction.initiated_at]
    for auth in payment.authorizations:
        times.extend((auth.requested_at, auth.authorized_at, auth.released_at))
    for clearing in payment.clearings:
        times.extend((clearing.received_at, clearing.processed_at))
    for reversal in payment.reversals:
        times.extend((reversal.initiated_at, reversal.completed_at, reversal.failed_at))
    for refund in payment.refunds:
        times.extend((refund.observed_at, refund.initiated_at, refund.issuer_received_at, refund.failed_at))
    times.extend(entry.posted_at for entry in payment.ledger_entries)
    if any(t is not None and t > cutoff for t in times):
        raise ValueError("Evidence outside the investigation snapshot")


def reconcile_payment(payment: PaymentEvidence, receipt: Receipt | None, *,
                      cutoff: datetime | None = None) -> ReconciliationResult:
    if cutoff is not None:
        _check_snapshot(payment, cutoff)
    return _reconcile(payment, receipt, paired=False)


def _reconcile(payment: PaymentEvidence, receipt: Receipt | None, *, paired: bool) -> ReconciliationResult:
    """Totals include only attributable postings. Determination concerns financial evidence only."""
    tx = payment.transaction
    issues: set[str] = set()
    if not paired and (receipt is None or not matches_receipt(tx, receipt)):
        issues.add("missing_receipt" if receipt is None else "receipt_mismatch")
        receipt = None

    clearings = _unique(payment.clearings, lambda c: c.clearing_id)
    reversals = _unique(payment.reversals, lambda r: r.reversal_id)
    refunds = _unique(payment.refunds, lambda r: r.refund_id)
    entries = _unique(payment.ledger_entries, lambda e: e.entry_id)
    _check_refunds(payment, refunds, entries, issues)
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
    debit_count = sum(map(len, debits.values()))
    if refunds and not paired and (debit_count != 2 or issues or obligation is None
                                   or net is None or net < obligation):
        issues.add("refund_review")
    if not paired and net is not None and net < (obligation or ZERO) and (restored or refunded):
        issues.add("over_credit")

    if issues:
        reasons = tuple(sorted(issues))
    elif debit_count == 1:
        reasons = ("single_debit",)
    else:
        reasons = (duplicate_reason(restored, refunded, excess or ZERO),)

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


def outstanding_hold(payment: PaymentEvidence, cutoff: datetime, *, allow_unknown_response: bool = False) -> Decimal | None:
    """A scheduled expiry alone cannot establish release. Captures never post twice here."""
    tx = payment.transaction
    auths = _unique(payment.authorizations, lambda a: a.authorization_id)
    clearings = _unique(payment.clearings, lambda c: c.clearing_id)
    reversals = _unique(payment.reversals, lambda r: r.reversal_id)
    if (not auths or (tx.processing_status != "APPROVED" and not (allow_unknown_response and tx.processing_status == "UNKNOWN"))
            or any(c.authorization_id not in auths or c.transaction_id != tx.transaction_id
                   or c.status not in ("ACCEPTED", "REJECTED", "RECEIVED") for c in clearings.values())
            or any(r.authorization_id is not None and r.authorization_id not in auths
                   for r in reversals.values())):
        return None
    total = ZERO
    for key, auth in auths.items():
        if (auth.transaction_id != tx.transaction_id or auth.authorized_at is None or auth.amount <= ZERO
                or auth.expires_at is not None and auth.expires_at < auth.authorized_at
                or not tx.initiated_at <= auth.requested_at <= auth.authorized_at <= cutoff
                or auth.status not in ("APPROVED", "PARTIALLY_CAPTURED", "CAPTURED", "RELEASED", "EXPIRED")):
            return None
        captures = [c for c in clearings.values() if c.authorization_id == key and c.status == "ACCEPTED"]
        if any(c.amount <= ZERO or c.processed_at is None
               or not auth.authorized_at <= c.received_at <= c.processed_at <= cutoff
               for c in captures):
            return None
        captured = sum((c.amount for c in captures), ZERO)
        releases = [r for r in reversals.values() if r.authorization_id == key]
        if any(r.amount <= ZERO or r.clearing_id is not None or r.transaction_id != tx.transaction_id
               or r.status != "COMPLETED" or r.failed_at or not r.completed_at
               or not auth.authorized_at <= r.initiated_at <= r.completed_at <= cutoff
               or any(e.reversal_id == r.reversal_id for e in payment.ledger_entries)
               for r in releases):
            return None
        remaining = auth.amount - captured - sum((r.amount for r in releases), ZERO)
        if (remaining < ZERO or auth.status == "CAPTURED" and captured != auth.amount
                or auth.status == "PARTIALLY_CAPTURED" and not ZERO < captured < auth.amount
                or auth.status == "APPROVED" and captured):
            return None
        closed = auth.released_at
        if auth.status == "EXPIRED":
            if not auth.expires_at or auth.expires_at > cutoff:
                return None
            closed = min(closed, auth.expires_at) if closed else auth.expires_at
        if closed:
            if (not auth.authorized_at <= closed <= cutoff
                    or any(c.processed_at > closed for c in captures)
                    or any(r.completed_at > closed for r in releases)):
                return None
            continue
        if auth.status == "RELEASED" and remaining:
            return None
        if remaining and auth.expires_at and auth.expires_at <= cutoff:
            return None
        total += remaining
    return total


class PairedResult(ReconciliationResult):
    distinct_debit_count: int
    related_transaction_id: UUID
    second_receipt_reference: str | None
    purchase_obligation: NonnegativeTotal
    outstanding_hold: NonnegativeTotal | None


def reconcile_pair(
    payments: tuple[PaymentEvidence, PaymentEvidence], receipts: tuple[Receipt, ...], cutoff: datetime,
) -> PairedResult:
    """Compare two receipt-scoped attempts. Only one order may share a receipt."""
    first, second = (p.transaction for p in payments)
    separate = len(receipts) == 2
    if (len(receipts) not in (1, 2) or first.transaction_id == second.transaction_id
            or first.merchant_id != second.merchant_id or first.merchant_name != second.merchant_name
            or first.amount != second.amount or first.currency != second.currency
            or not matches_receipt(first, receipts[0])
            or any(r.issued_at > cutoff for r in receipts)
            or separate != (first.merchant_order_reference != second.merchant_order_reference)
            or separate and not matches_receipt(second, receipts[1])):
        raise ValueError("Unverified purchase association")
    # Even an excluded row must not shadow a counted entry in citation lookup.
    first_entries = {entry.entry_id for entry in payments[0].ledger_entries}
    if any(entry.entry_id in first_entries for entry in payments[1].ledger_entries):
        raise ValueError("Overlapping ledger evidence")

    issues: set[str] = set()
    gross = restored = refunded = ZERO
    hold: Decimal | None = ZERO
    posted_attempts = 0
    distinct_debits = 0
    ids: dict[str, set[UUID]] = {key: set() for key in (
        "entry_ids", "authorization_ids", "clearing_ids", "reversal_ids", "refund_ids",
    )}
    for payment in payments:
        _check_snapshot(payment, cutoff)
        result = _reconcile(payment, None, paired=True)
        distinct_debits += len({e.entry_id for e in payment.ledger_entries
                                if e.entry_id in result.entry_ids and e.direction == "DEBIT"})
        for field, seen in ids.items():
            values = getattr(result, field)
            if seen.intersection(values):
                raise ValueError("Overlapping payment evidence")
            seen.update(values)
        residual = outstanding_hold(payment, cutoff)
        if residual is None or hold is None:
            hold = None
            issues.add("unverified_hold")
        else:
            hold += residual
        if not payment.clearings and not payment.ledger_entries and not payment.refunds:
            if (len(payment.authorizations) != 1 or payment.authorizations[0].amount != first.amount
                    or any(r.authorization_id is None for r in payment.reversals)):
                hold = None
                issues.add("unverified_hold")
            continue
        if result.determination == "indeterminate":
            issues.update(result.reasons)
        if result.gross_posted_debits != first.amount:
            issues.add("unsupported_payment")
        else:
            posted_attempts += 1
        gross += result.gross_posted_debits
        restored += result.posted_reversal_credits
        refunded += result.posted_refund_credits

    obligation = sum((r.amount for r in receipts), ZERO)
    net = None if "ambiguous_posting" in issues else gross - restored - refunded
    excess = None if net is None else max(ZERO, net - obligation)
    if posted_attempts < len(receipts) or ((posted_attempts == 1 or separate) and (restored or refunded)):
        issues.add("unsupported_payment")
    if refunded or restored:
        latest_debit = max((e.posted_at for p in payments for e in p.ledger_entries
                            if e.direction == "DEBIT"), default=cutoff)
        if any(r.clearing_id is not None and r.initiated_at < latest_debit
               for p in payments for r in p.reversals):
            issues.add("reversal_before_debit")
        if any(r.initiated_at is None or r.initiated_at < latest_debit
               for p in payments for r in p.refunds):
            issues.add("refund_review")
    if net is not None and net < obligation and (restored or refunded):
        issues.add("over_credit")
    if issues:
        reasons = tuple(sorted(issues))
    elif separate:
        reasons = ("independent_purchases",)
    elif posted_attempts == 1:
        reasons = ("posted_and_held" if hold else "single_debit",)
    else:
        reasons = (duplicate_reason(restored, refunded, excess or ZERO),)
    return PairedResult(
        distinct_debit_count=distinct_debits,
        transaction_id=first.transaction_id, related_transaction_id=second.transaction_id,
        receipt_reference=receipts[0].order_reference,
        second_receipt_reference=receipts[1].order_reference if separate else None,
        determination="indeterminate" if issues else "determined", reasons=reasons,
        purchase_obligation=obligation, gross_posted_debits=gross,
        posted_reversal_credits=restored, posted_refund_credits=refunded, net_deduction=net,
        outstanding_excess=excess, outstanding_hold=hold, **{k: tuple(sorted(v)) for k, v in ids.items()},
    )

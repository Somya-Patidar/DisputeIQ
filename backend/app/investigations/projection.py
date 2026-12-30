"""Employee-facing fields from validated saved inputs and citation sources only."""

import re
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, field_serializer

from app.agent.finalization import Fact, Reference
from app.agent.graph import EvidenceProvenance, InvestigationOutcome
from app.banking.evidence import Posting
from app.investigations.contracts import Complaint, Instant, Money
from app.investigations.persistence import resolve_citation


# Consume dates and decimal amounts separately so adjacent digits cannot form a card number.
_DISPLAY_NUMBER = re.compile(
    r"\b[A-Za-z]+-\d{12}\b(?![ .-]\d)|(?<!\w)(?:\d{4}-\d{2}-\d{2}|\d{1,12}\.\d{1,2}|"
    r"(?P<card>\d(?:[\s.-]*\d){11,18}))(?!\w)"
)
_CREDENTIAL = re.compile(
    r"(?i)\b(?:"
    r"(?:password|passcode|api[_ -]?key|token)\b(?=[\s:=])\s*(?:(?:is|was)\b\s*)?[:=]?\s*(?:bearer\s+)?\S+"
    r"|bearer\s+\S+"
    r"|(?:cvv2?|cvc2?|pin|otp|one[- ]time password)\b"
    r"(?:\s*(?:(?:is|was)\b\s*[:=]?|[:=])\s*|\s+(?=\d))"
    r"(?:\d(?:[ \t-]*\d){2,7}\b|\S+))"
)


def _display(text: str) -> str:
    text = _DISPLAY_NUMBER.sub(lambda m: "[redacted]" if m["card"] else m[0], text)
    return _CREDENTIAL.sub("[redacted]", text)


class SubmittedReceipt(BaseModel, frozen=True):
    merchant_name: str
    order_reference: str
    issued_at: Instant
    amount: Money
    currency: Literal["INR"]

    @field_serializer("amount")
    def plain_amount(self, value: Money) -> str:
        return format(value, "f")


class ComplaintContext(BaseModel, frozen=True):
    customer_id: UUID
    complaint_text: str
    payment_recognition: Literal["recognized", "unrecognized", "unsure"] | None
    receipts: tuple[SubmittedReceipt, ...]

    @classmethod
    def submitted(cls, customer_id: UUID, complaint: Complaint) -> "ComplaintContext":
        return cls(
            customer_id=customer_id, complaint_text=_display(complaint.text),
            payment_recognition=complaint.payment_recognition,
            receipts=tuple(SubmittedReceipt(
                merchant_name=_display(r.merchant_name), order_reference=_display(r.order_reference),
                issued_at=r.issued_at, amount=r.amount, currency=r.currency,
            ) for r in complaint.receipts),
        )


class BankingEvent(BaseModel, frozen=True):
    kind: Literal["debit", "reversal", "refund", "authorization", "release"]
    amount: Money
    occurred_at: Instant
    status: str | None
    merchant_name: str | None
    order_reference: str | None


def _posted(entry: Posting, merchant: str | None, order: str | None) -> BankingEvent:
    return BankingEvent(
        kind="debit" if entry.clearing_id else "reversal" if entry.reversal_id else "refund",
        amount=entry.amount, occurred_at=entry.posted_at, status="POSTED",
        merchant_name=merchant, order_reference=order,
    )


def _events(out: InvestigationOutcome, fact: Fact) -> tuple[BankingEvent, ...]:
    provenance = out.provenance
    if provenance is None or fact.kind not in ("debits", "reversal", "refund", "balance", "hold"):
        return ()
    sources = resolve_citation(out, fact.ref)
    ids = set(sources.posting_ids)
    if isinstance(provenance, EvidenceProvenance):
        # Single-payment snapshots retain postings but no banking merchant or order metadata.
        return tuple(_posted(e, None, None) for e in provenance.postings if e.entry_id in ids)

    events: list[BankingEvent] = []
    for payment in provenance.payments:
        tx = payment.transaction
        merchant = _display(tx.merchant_name)
        order = _display(tx.merchant_order_reference) if tx.merchant_order_reference else None
        events.extend(_posted(e, merchant, order) for e in payment.ledger_entries if e.entry_id in ids)
        for auth in payment.authorizations:
            if auth.authorization_id in sources.authorization_ids:
                events.append(BankingEvent(
                    kind="authorization", amount=auth.amount, occurred_at=auth.requested_at,
                    status=auth.status, merchant_name=merchant, order_reference=order,
                ))
        for release in payment.reversals:
            if release.reversal_id in sources.release_ids:
                events.append(BankingEvent(
                    kind="release", amount=release.amount, occurred_at=release.initiated_at,
                    status=release.status, merchant_name=merchant, order_reference=order,
                ))
    return tuple(sorted(events, key=lambda event: event.occurred_at))


class Citation(BaseModel, frozen=True):
    ref: Reference
    kind: str
    basis: str
    text: str
    events: tuple[BankingEvent, ...]

    @classmethod
    def saved(cls, out: InvestigationOutcome, fact: Fact) -> "Citation":
        return cls(ref=fact.ref, kind=fact.kind, basis=fact.basis, text=fact.text, events=_events(out, fact))


class EvidenceEvent(BaseModel, frozen=True):
    """Safe chronological evidence. Lifecycle observations are never ledger credits."""

    origin: Literal["bank", "submitted_customer", "submitted_merchant", "submitted_processor"]
    kind: str
    at: Instant
    amount: Money | None
    status: str | None = None


def financial_events(out: InvestigationOutcome) -> tuple[EvidenceEvent, ...]:
    sources = out.sources
    if not sources:
        return ()
    p = sources.payment
    events = [EvidenceEvent(origin=f"submitted_{o.source}", kind=o.kind, at=o.observed_at, amount=o.amount)
              for o in sources.observations]

    def add(kind: str, at: Instant | None, amount: Money, status: str | None = None) -> None:
        if at:
            events.append(EvidenceEvent(origin="bank", kind=kind, at=at, amount=amount, status=status))

    add("purchase_attempt", p.transaction.initiated_at, p.transaction.amount, p.transaction.processing_status)
    for auth in dict.fromkeys(p.authorizations):
        add("authorization_request", auth.requested_at, auth.amount, auth.status)
        add("approval", auth.authorized_at, auth.amount)
    for c in dict.fromkeys(p.clearings):
        add("clearing", c.processed_at or c.received_at, c.amount, c.status)
    for r in dict.fromkeys(p.reversals):
        kind = "hold_release" if r.authorization_id else "reversal"
        add(kind + "_initiated", r.initiated_at, r.amount)
        add(kind + "_completed", r.completed_at, r.amount)
        add(kind + "_failed", r.failed_at, r.amount)
    for refund in dict.fromkeys(p.refunds):
        add("refund_observed", refund.observed_at, refund.amount, refund.status)
        add("refund_submitted", refund.initiated_at, refund.amount)
        add("issuer_receipt", refund.issuer_received_at, refund.amount)
        add("refund_failed", refund.failed_at, refund.amount)
    for entry in dict.fromkeys(p.ledger_entries):
        add("posted_debit" if entry.clearing_id else "posted_refund" if entry.refund_id else "posted_reversal",
            entry.posted_at, entry.amount)
    if sources.trace:
        unlinked = {r.refund_id for r in sources.trace.candidates if not r.transaction_id}
        for entry in dict.fromkeys(sources.trace.credits):
            if entry.refund_id in unlinked:
                add("unallocated_credit", entry.posted_at, entry.amount)
    for dispute in out.dispute_sources:
        add("prior_" + dispute.category.lower(), dispute.opened_at, dispute.disputed_amount, dispute.status)
    return tuple(sorted(events, key=lambda e: e.at))


class SubmissionSummary(BaseModel, frozen=True):
    """Display submitted leads separately from ledger observations."""
    merchant: str | None
    purchase_date: str | None
    amount: Money | None
    promised_amount: Money | None
    order_supplied: bool
    refund_reference_supplied: bool
    documents: tuple[str, ...]
    observations: tuple[EvidenceEvent, ...]

    @classmethod
    def from_complaint(cls, complaint: Complaint) -> "SubmissionSummary":
        from app.investigations.contracts import Clues

        clues = complaint.clues or Clues()
        docs = tuple(f"{kind} {i} · page {row.pdf.page} · SHA-256 {row.pdf.sha256}"
                     for kind, rows in (("Receipt", complaint.receipts), ("Observation", complaint.observations))
                     for i, row in enumerate(rows, 1) if row.pdf)
        return cls(
            merchant=_display(clues.merchant_name) if clues.merchant_name else None,
            purchase_date=clues.purchase_date.isoformat() if clues.purchase_date else None,
            amount=clues.amount, promised_amount=clues.promised_amount,
            order_supplied=bool(clues.order_reference), refund_reference_supplied=bool(clues.refund_reference),
            documents=docs, observations=tuple(EvidenceEvent(origin=f"submitted_{o.source}", kind=o.kind,
                                                             at=o.observed_at, amount=o.amount)
                                               for o in complaint.observations),
        )

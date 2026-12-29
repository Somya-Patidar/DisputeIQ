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

"""Pure C1 rules. A supported finding alone never authorizes a write."""

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from uuid import UUID

from app.agent.graph import EvidenceProvenance, InvestigationOutcome, PairedEvidence
from app.investigations.contracts import INDIA, Complaint
from app.investigations.policy_v4 import PROVISIONS
from app.rules.reconciliation import PairedResult


class Withheld(StrEnum):
    NOT_VISIBLE = "not_visible"
    NOT_COMPLETED = "not_completed"
    UNSUPPORTED_VERSION = "unsupported_version"
    RECOGNITION = "recognition"
    ROUTING = "routing"
    FINDING = "finding"
    POLICY = "policy"
    EVIDENCE = "evidence"
    BANKING_DISPUTE = "banking_dispute"
    REGISTERED = "registered"
    UNAVAILABLE = "unavailable"
    STALE = "stale"


@dataclass(frozen=True)
class DuplicateScope:
    amount: Decimal
    transactions: tuple[UUID, ...]
    debits: tuple[UUID, UUID]


def candidate(complaint: Complaint, out: InvestigationOutcome) -> DuplicateScope | Withheld:
    """Evaluate the validated saved duplicate facts before independent banking and overlap checks."""
    if complaint.payment_recognition != "recognized" or out.assertion != "ordinary":
        return Withheld.RECOGNITION
    if out.duplicate_v5 and (
        complaint.clues and (complaint.clues.refund_reference or complaint.clues.promised_amount)
        or any(item.kind not in ("timeout", "payment_confirmed") for item in complaint.observations)
    ):
        return Withheld.EVIDENCE
    if out.dispute_sources:
        return Withheld.BANKING_DISPUTE
    if not out.routing or out.routing.action != "financial_review" or out.routing.dispute_statuses:
        return Withheld.ROUTING
    r, p = out.reconciliation, out.provenance
    if (out.result.status != "unresolved" or out.termination_reason != "determined"
            or out.fallback_reason or r is None or r.determination != "determined"
            or r.reasons != ("duplicate_debit",) or len(complaint.receipts) != 1):
        return Withheld.FINDING
    receipt = complaint.receipts[0]
    if out.duplicate_v5:
        clues = complaint.clues
        if (not out.events or any(o.order_reference not in (None, receipt.order_reference)
                                  or o.observed_at < out.events[0].initiated_at for o in complaint.observations)
                or clues and (clues.amount not in (None, receipt.amount)
                              or clues.order_reference not in (None, receipt.order_reference)
                              or clues.merchant_name and clues.merchant_name.casefold() != receipt.merchant_name.casefold()
                              or clues.purchase_date not in (None, out.events[0].initiated_at.astimezone(INDIA).date()))):
            return Withheld.EVIDENCE
    amount = receipt.amount
    if (amount <= 0 or r.purchase_obligation != amount or r.outstanding_excess != amount
            or r.gross_posted_debits != 2 * amount or r.net_deduction != 2 * amount
            or r.posted_reversal_credits or r.posted_refund_credits
            or out.result.outstanding_excess != amount or out.result.net_deduction != r.net_deduction):
        return Withheld.FINDING

    if isinstance(p, PairedEvidence) and isinstance(r, PairedResult):
        if r.outstanding_hold != 0 or r.second_receipt_reference or r.distinct_debit_count != 2:
            return Withheld.FINDING
        txs = (r.transaction_id, r.related_transaction_id)
        postings = tuple(e for payment in p.payments for e in payment.ledger_entries)
    elif isinstance(p, EvidenceProvenance) and not isinstance(r, PairedResult):
        txs = (r.transaction_id,)
        postings = p.postings
    else:
        return Withheld.EVIDENCE
    entries = sorted(e.entry_id for e in postings)
    if (len(entries) != 2 or entries[0] == entries[1] or tuple(entries) != r.entry_ids
            or any(e.direction != "DEBIT" or not e.clearing_id or e.amount != amount for e in postings)
            or {e.transaction_id for e in postings} != set(txs)):
        return Withheld.EVIDENCE

    rec = out.policy.recommendation if out.policy else None
    if (not rec or rec.source != "validated_selection" or rec.failure or rec.missing
            or rec.action != "financial_review" or out.explanation.failure
            or any(PROVISIONS[code] not in rec.citations for code in ("2.1", "3.1", "3.2", "5.1", "5.2"))):
        return Withheld.POLICY
    return DuplicateScope(amount, tuple(sorted(txs)), (entries[0], entries[1]))

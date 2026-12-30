"""Internal proposal creation only. Caller owns the transaction and any rollback."""

import json
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from uuid import UUID, uuid4

from sqlalchemy import Connection, RowMapping, select
from sqlalchemy.exc import SQLAlchemyError

from app.agent.graph import EvidenceProvenance, InvestigationOutcome, M2_SNAPSHOT, PairedEvidence
from app.banking.disputes import get_existing_disputes
from app.banking.evidence import PaymentUnavailable, get_payment_evidence
from app.banking.search import TransactionSearch, search_transactions
from app.db.models import ActionAuditEvent, ActionProposal, Investigation, RegisteredPayment
from app.investigations.contracts import EMPLOYEE_ID, Complaint, InvestigationContext
from app.investigations.service import validated_outcome
from app.rules.reconciliation import reconcile_payment
from app.rules.registration import DuplicateScope, Withheld, candidate

PROPOSALS = ActionProposal.__table__
CASES = Investigation.__table__


@dataclass(frozen=True)
class PendingProposal:
    id: UUID
    investigation_id: UUID
    version: int
    created_at: datetime
    scope: DuplicateScope
    evidence_digest: str


def overlap(db: Connection, context: InvestigationContext, scope: DuplicateScope) -> Withheld | None:
    """No status or partial amount establishes clearance. Operational claims have no snapshot filter."""
    if (context.employee_id != EMPLOYEE_ID or context.effective_at != M2_SNAPSHOT
            or not 1 <= len(scope.transactions) <= 2 or len(set(scope.transactions)) != len(scope.transactions)):
        return Withheld.UNAVAILABLE
    try:
        for tx in scope.transactions:
            # This read also checks ownership even when there are no snapshot disputes.
            records = get_existing_disputes(db, context, tx)
            if not isinstance(records, tuple):
                return Withheld.UNAVAILABLE
            if records:
                return Withheld.BANKING_DISPUTE
        if db.scalar(select(RegisteredPayment.action_id).where(
            RegisteredPayment.transaction_id.in_(scope.transactions)
        ).limit(1)) is not None:
            return Withheld.REGISTERED
    except (PaymentUnavailable, SQLAlchemyError, ValueError):
        return Withheld.UNAVAILABLE
    return None


def _matches_bank(db: Connection, context: InvestigationContext, complaint: Complaint,
                  out: InvestigationOutcome, scope: DuplicateScope) -> bool:
    receipt, = complaint.receipts
    clues = TransactionSearch(merchant_name=receipt.merchant_name, amount=receipt.amount)
    page = search_transactions(db, context, clues)
    # Use the same full merchant comparison as discovery after SQL substring search.
    attempts = {tx.transaction_id for tx in page.candidates
                if tx.merchant_name.strip().lower() == receipt.merchant_name.strip().lower()}
    if page.has_more or attempts != set(scope.transactions):
        return False
    p = out.provenance
    if isinstance(p, EvidenceProvenance):
        payment = get_payment_evidence(db, context, p.transaction_id)
        tx = payment.transaction
        # Single-payment V4 retained postings and identities but not the authorization history.
        return (tx.channel == out.events[0].channel and tx.initiated_at == out.events[0].initiated_at
                and set(payment.ledger_entries) == set(p.postings)
                and reconcile_payment(payment, receipt, cutoff=context.effective_at) == out.reconciliation)
    if isinstance(p, PairedEvidence):
        for saved in p.payments:
            current = get_payment_evidence(db, context, saved.transaction.transaction_id)
            # V4 intentionally discarded network references before persisting paired evidence.
            if current.model_copy(update={
                "clearings": tuple(c.model_copy(update={"network_reference": None}) for c in current.clearings),
                "refunds": tuple(r.model_copy(update={"refund_reference": None}) for r in current.refunds),
            }) != saved:
                return False
        return True
    return False


def _assess(db: Connection, row: RowMapping) -> tuple[Complaint, DuplicateScope] | Withheld:
    if row["execution_status"] != "completed":
        return Withheld.NOT_COMPLETED
    saved = row["outcome"]
    if not isinstance(saved, dict) or not (
        saved.get("version") == "v4" or saved.get("version") == "v5" and saved.get("kind") == "duplicate"
    ):
        return Withheld.UNSUPPORTED_VERSION
    context = InvestigationContext(customer_id=row["customer_id"], employee_id=row["employee_id"],
                                   effective_at=row["effective_at"])
    try:
        complaint = Complaint.model_validate(row["complaint"])
        out = validated_outcome(row, complaint)
        scope = candidate(complaint, out)
        if isinstance(scope, Withheld):
            return scope
        if not _matches_bank(db, context, complaint, out, scope):
            return Withheld.EVIDENCE
        return overlap(db, context, scope) or (complaint, scope)
    except (PaymentUnavailable, SQLAlchemyError):
        return Withheld.UNAVAILABLE
    except (ValueError, TypeError, ArithmeticError, KeyError):
        return Withheld.EVIDENCE


def propose(db: Connection, investigation_id: UUID) -> PendingProposal | Withheld:
    """Serialize competing proposals for one case. Never decide, execute or restart an investigation."""
    row = db.execute(select(CASES).where(
        CASES.c.id == investigation_id, CASES.c.employee_id == EMPLOYEE_ID,
    ).with_for_update()).mappings().one_or_none()
    if row is None:
        return Withheld.NOT_VISIBLE
    calculated = proposal_contents(db, row)
    if isinstance(calculated, Withheld):
        return calculated
    scope, contents = calculated
    digest = contents["evidence_digest"]
    prior = db.execute(select(PROPOSALS).where(
        PROPOSALS.c.investigation_id == investigation_id,
    ).order_by(PROPOSALS.c.version.desc()).limit(1)).mappings().first()
    if prior and prior["status"] != "invalidated":
        if prior["status"] != "pending" or any(prior[k] != v for k, v in contents.items()):
            return Withheld.STALE
        return PendingProposal(prior["id"], investigation_id, prior["version"], prior["created_at"], scope, digest)
    if prior and db.scalar(select(PROPOSALS.c.id).where(
        PROPOSALS.c.investigation_id == investigation_id, PROPOSALS.c.evidence_digest == digest,
    )):
        return Withheld.STALE

    key = uuid4()
    version = prior["version"] + 1 if prior else 1
    created = db.execute(PROPOSALS.insert().values(
        id=key, version=version, **contents,
    ).returning(PROPOSALS.c.created_at)).scalar_one()
    db.execute(ActionAuditEvent.__table__.insert().values(action_id=key, employee_id=EMPLOYEE_ID))
    return PendingProposal(key, investigation_id, version, created, scope, digest)


def proposal_contents(db: Connection, row: RowMapping) -> tuple[DuplicateScope, dict] | Withheld:
    investigation_id = row["id"]
    assessment = _assess(db, row)
    if isinstance(assessment, Withheld):
        return assessment
    complaint, scope = assessment

    # Normalize submitted timestamps and INR scale. Execution counters are not evidence.
    submitted = complaint.model_dump(mode="json")
    # Previously approved V4 digests predate the optional discovery fields.
    for key in ("observations", "clues"):
        if key not in row["complaint"]:
            submitted.pop(key)
    submitted["receipts"][0]["amount"] = format(scope.amount, ".2f")
    outcome = row["outcome"].copy()
    outcome.pop("metrics")
    outcome["policy"] = outcome["policy"].copy()
    outcome["policy"].pop("metrics")
    material = {"complaint": submitted, "outcome": outcome}
    digest = sha256(json.dumps(material, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    refs = [{key: item[key] for key in ("source_id", "version", "section_id", "sha256")}
            for item in row["outcome"]["policy"]["recommendation"]["citations"]]
    contents = dict(
        investigation_id=investigation_id, employee_id=EMPLOYEE_ID, customer_id=row["customer_id"],
        kind="register_duplicate", currency="INR", amount=scope.amount,
        transaction_id=scope.transactions[0],
        related_transaction_id=scope.transactions[1] if len(scope.transactions) == 2 else None,
        debit_a=scope.debits[0], debit_b=scope.debits[1], evidence_digest=digest, policy_refs=refs,
    )
    return scope, contents

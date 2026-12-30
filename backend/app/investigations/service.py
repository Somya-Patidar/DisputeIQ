"""Synchronous investigation lifecycle for the single simulated M2 employee."""

from datetime import datetime
from time import sleep
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ValidationError
from sqlalchemy import Connection, Engine, RowMapping, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.dialects.postgresql import insert

from app.actions.contracts import Action, Conflict, Unavailable
from app.investigations.clarification import Addition, Question, child_id, merge, questions
from app.agent.discovery import DiscoveryRecord
from app.agent.finalization import Assessment
from app.agent.graph import M2_SNAPSHOT, EvidenceProvenance, InvestigationOutcome, PairedEvidence, run_investigation
from app.db.models import Customer, Investigation
from app.investigations.contracts import (
    EMPLOYEE_ID, AggregateMoney, Complaint, Instant, Interpretation, InvestigationContext, InvestigationInput, InvestigationResult,
)
from app.investigations.projection import Citation, ComplaintContext, EvidenceEvent, SubmissionSummary, financial_events
from app.investigations.persistence import deserialize_outcome, serialize_outcome
from app.retrieval.recommend import recommend
from app.investigations.policy_v4 import Recommendation
from app.rules.financial import Financial, describe
from app.rules.routing import Route, recognition
from app.rules.reconciliation import PairedResult

TABLE = Investigation.__table__
FailureCode = Literal["execution_failed", "invalid_outcome"]


class NotFound(Exception):
    """No visible customer or investigation."""


class InvalidComplaint(Exception):
    """The submission cannot be used at the fixed snapshot."""


class PersistenceError(Exception):
    def __init__(self, investigation_id: UUID):
        self.investigation_id = investigation_id


class CustomerOption(BaseModel):
    customer_id: UUID
    full_name: str


class InvestigationView(BaseModel):
    id: UUID
    action: Action | None = None
    approval_unavailable: bool = False
    context: ComplaintContext
    submitted: SubmissionSummary
    parent_id: UUID | None = None
    continuation_id: UUID | None = None
    clarification: tuple[Question, ...] = ()
    execution_status: Literal["running", "completed", "failed"]
    effective_at: Instant
    created_at: Instant
    completed_at: Instant | None
    failure_code: FailureCode | None
    discovery: DiscoveryRecord | None = None
    interpretation: Interpretation | None = None
    financial: Financial | None = None
    evidence: tuple[EvidenceEvent, ...] = ()
    policy: Recommendation | None = None
    routing: Route | None = None
    result: InvestigationResult | None = None
    outstanding_hold: AggregateMoney | None = None
    termination_reason: Literal["determined", "indeterminate", "fallback"] | None = None
    explanation: str | None = None
    explanation_source: Literal["assessment", "fallback", "deterministic"] | None = None
    citations: tuple[Citation, ...] = ()
    assessment: Assessment | None = None


def customers(engine: Engine, limit: int, offset: int, search: str = "") -> list[CustomerOption]:
    statement = (
        select(Customer.customer_id, Customer.full_name)
        .where(Customer.created_at <= M2_SNAPSHOT)
    )
    term = search.strip()
    if term:
        # PostgreSQL text cannot contain NUL. Treat LIKE wildcards as literal input.
        if "\x00" in term:
            return []
        try:
            customer_id = UUID(term)
            if term.lower() not in (str(customer_id), customer_id.hex):
                return []
        except ValueError:
            statement = statement.where(Customer.full_name.icontains(term, autoescape=True))
        else:
            statement = statement.where(Customer.customer_id == customer_id)
    statement = statement.order_by(Customer.full_name, Customer.customer_id).limit(limit).offset(offset)
    with engine.connect() as db:
        return [CustomerOption.model_validate(row) for row in db.execute(statement).mappings()]


def validated_outcome(row: RowMapping, complaint: Complaint) -> InvestigationOutcome:
    """Shared integrity checks for a completed row loaded within the employee scope."""
    out = deserialize_outcome(row["outcome"])
    if (row["net_deduction"] != out.result.net_deduction
            or row["outstanding_excess"] != out.result.outstanding_excess
            or row["effective_at"] != M2_SNAPSHOT):
        raise ValueError("Inconsistent stored investigation")
    if out.routing and recognition(complaint) != out.assertion:
        raise ValueError("Inconsistent customer assertion")
    if out.duplicate_v5 and not out.policy:
        raise ValueError("Missing policy")
    if out.sources:
        s = out.sources
        tx = s.payment.transaction
        reviewed = complaint.review_clues(tx.merchant_order_reference, tx.initiated_at)
        if (not out.policy or s.clues not in (complaint.clues, reviewed) or s.observations != complaint.observations
                or complaint.receipts != ((s.receipt,) if s.receipt else ())):
            raise ValueError("Inconsistent financial submission")
    receipts = complaint.receipts
    if isinstance(out.provenance, PairedEvidence) and receipts != out.provenance.receipts:
        raise ValueError("Inconsistent paired receipts")
    if isinstance(out.provenance, EvidenceProvenance):
        r = out.reconciliation
        if (len(receipts) != 1 or r is None or receipts[0].order_reference != r.receipt_reference
                or receipts[0].amount != r.purchase_obligation
                or receipts[0].issued_at != out.provenance.receipt_issued_at):
            raise ValueError("Inconsistent receipt")
    return out


def _view(row: RowMapping) -> InvestigationView:
    fields = {k: row[k] for k in (
        "id", "execution_status", "effective_at", "created_at", "completed_at", "failure_code",
    )}
    complaint = Complaint.model_validate(row["complaint"])
    fields["submitted"] = SubmissionSummary.from_complaint(complaint)
    fields["parent_id"] = complaint.parent_id
    if complaint.parent_id and child_id(complaint.parent_id) != row["id"]:
        raise ValueError("Invalid continuation link")
    fields["context"] = ComplaintContext.submitted(row["customer_id"], complaint)
    if row["execution_status"] != "completed":
        return InvestigationView(**fields)

    out = validated_outcome(row, complaint)
    explanation = out.explanation
    financial = out.financial
    routing = out.routing
    policy = out.policy.recommendation if out.policy else None
    finding = explanation.text
    if financial and policy:
        guidance = policy
        financial = financial.model_copy(update={"next_step": guidance.next_step})
        if not guidance.citations or guidance.action == "urgent_review":
            financial = financial.model_copy(update={"deadline": None, "clock": "unverified",
                                                       "late_posting": False, "recoverable": None})
            routing = routing.model_copy(update={"instruction": guidance.next_step})
            finding = describe(financial)
            policy = policy.model_copy(update={"finding": finding})
    pending = questions(out, complaint)
    if pending and pending[0].source == "operations":
        # Keep the saved assessment. The employee cannot supply the missing bank-side link.
        message = pending[0].request
        routing = routing.model_copy(update={"instruction": message})
        if financial:
            financial = financial.model_copy(update={"next_step": message, "missing": (message,)})
        if policy:
            policy = policy.model_copy(update={"next_step": message, "missing": (message,)})
    return InvestigationView(
        interpretation=out.sources.interpretation if out.sources else None,
        **fields, clarification=pending, discovery=out.discovery, financial=financial,
        routing=routing, evidence=financial_events(out),
        result=out.result, termination_reason=out.termination_reason,
        outstanding_hold=financial.outstanding_hold if financial else (
            out.reconciliation.outstanding_hold if isinstance(out.reconciliation, PairedResult) else None),
        explanation=finding, explanation_source=explanation.source,
        citations=tuple(Citation.saved(out, f) for f in explanation.facts),
        assessment=explanation.assessment, policy=policy,
    )


def get_investigation(engine: Engine, investigation_id: UUID) -> InvestigationView:
    with engine.connect() as db:
        row = db.execute(select(TABLE).where(
            TABLE.c.id == investigation_id, TABLE.c.employee_id == EMPLOYEE_ID,
        )).mappings().one_or_none()
    if row is None:
        raise NotFound
    try:
        view = _view(row)
    except (ValueError, TypeError, ArithmeticError):
        raise PersistenceError(investigation_id) from None

    if view.clarification:
        with engine.connect() as db:
            view.continuation_id = db.scalar(select(TABLE.c.id).where(
                TABLE.c.id == child_id(investigation_id), TABLE.c.employee_id == EMPLOYEE_ID,
                TABLE.c.customer_id == row["customer_id"],
            ))
    if row["outcome"] and (row["outcome"].get("version") == "v4" or row["outcome"].get("kind") == "duplicate"):
        from app.actions.business import current

        try:
            with engine.connect() as db:
                view.action = current(db, investigation_id)
        except (SQLAlchemyError, Unavailable, ValueError):
            view.approval_unavailable = True
    return view


def _completion_time(db: Connection, key: UUID) -> datetime:
    # A small backwards wall-clock adjustment can otherwise violate completion_time.
    # Recheck the database clock once. Never substitute an estimated timestamp.
    row = db.execute(select(TABLE.c.created_at, func.clock_timestamp()).where(
        TABLE.c.id == key, TABLE.c.employee_id == EMPLOYEE_ID, TABLE.c.execution_status == "running",
    )).one_or_none()
    if row is None:
        raise PersistenceError(key)
    created, now = row
    delay = (created - now).total_seconds()
    if 0 < delay <= 0.25:
        sleep(delay)
        now = db.scalar(select(func.clock_timestamp()))
    if now < created:
        raise PersistenceError(key)
    return now


def _finish(engine: Engine, investigation_id: UUID, *, outcome: dict[str, object] | None = None,
            failure: FailureCode | None = None) -> InvestigationView:
    if (outcome is None) == (failure is None):
        raise ValueError("Expected exactly one terminal state")
    result = deserialize_outcome(outcome).result if outcome is not None else None
    statement = TABLE.update().where(
        TABLE.c.id == investigation_id,
        TABLE.c.employee_id == EMPLOYEE_ID,
        TABLE.c.execution_status == "running",
    ).values(
        execution_status="failed" if failure else "completed",
        failure_code=failure, outcome=outcome,
        net_deduction=result.net_deduction if result else None,
        outstanding_excess=result.outstanding_excess if result else None,
    ).returning(TABLE)
    with engine.begin() as db:
        row = db.execute(statement.values(completed_at=_completion_time(db, investigation_id))).mappings().one_or_none()
        if row is None:
            raise PersistenceError(investigation_id)
        return _view(row)


def start_investigation(engine: Engine, customer_id: UUID, complaint: Complaint) -> InvestigationView:
    context = InvestigationContext(customer_id=customer_id, employee_id=EMPLOYEE_ID, effective_at=M2_SNAPSHOT)
    try:
        case = InvestigationInput(context=context, complaint=complaint)
    except ValidationError:
        raise InvalidComplaint from None

    duplicate = False
    key = child_id(complaint.parent_id) if complaint.parent_id else uuid4()
    try:
        with engine.begin() as db:
            if db.scalar(select(Customer.customer_id).where(
                Customer.customer_id == customer_id, Customer.created_at <= M2_SNAPSHOT,
            )) is None:
                raise NotFound
            submitted = complaint.model_dump(mode="json")
            statement = insert(TABLE).values(id=key, **context.model_dump(), complaint=submitted)
            if complaint.parent_id:
                created = db.scalar(statement.on_conflict_do_nothing(index_elements=[TABLE.c.id]).returning(TABLE.c.id))
                if not created:
                    prior = db.execute(select(TABLE).where(
                        TABLE.c.id == key, TABLE.c.customer_id == customer_id, TABLE.c.employee_id == EMPLOYEE_ID,
                    )).mappings().one_or_none()
                    if prior is None or prior["complaint"] != submitted:
                        raise Conflict
                    duplicate = True
            else:
                db.execute(statement)
    except SQLAlchemyError:
        raise PersistenceError(key) from None

    if duplicate:
        return get_investigation(engine, key)

    # The running row is committed and the connection returned before either model call.
    failure: FailureCode | None = None
    stored = None
    try:
        outcome = run_investigation(case, engine)
    except Exception:
        failure = "execution_failed"
    else:
        try:
            discovery_only = outcome.discovery and not outcome.financial
            stored = serialize_outcome(outcome if discovery_only else recommend(outcome, engine))
        except Exception:
            failure = "invalid_outcome"

    try:
        view = _finish(engine, key, outcome=stored, failure=failure)
    except (SQLAlchemyError, ValueError, TypeError, ArithmeticError):
        # A lost commit acknowledgement is ambiguous. Never replay or overwrite the result.
        raise PersistenceError(key) from None

    if view.execution_status == "completed" and not view.discovery and not view.financial:
        from app.actions import business, workflow

        try:
            view.action = business.initialize(engine, key)
            view.action = workflow.advance(engine, view.action)
        except Exception:
            # The financial commit stands even when operational storage is unavailable.
            view.approval_unavailable = True
    return view


def continue_investigation(engine: Engine, parent: UUID, extra: Addition) -> InvestigationView:
    with engine.connect() as db:
        row = db.execute(select(TABLE).where(
            TABLE.c.id == parent, TABLE.c.employee_id == EMPLOYEE_ID,
        )).mappings().one_or_none()
    if row is None:
        raise NotFound
    if row["execution_status"] != "completed":
        raise Conflict
    try:
        original = Complaint.model_validate(row["complaint"])
        out = validated_outcome(row, original)
    except (ValueError, ArithmeticError, TypeError):
        raise PersistenceError(parent) from None
    combined = merge(parent, original, extra, questions(out, original))
    if out.sources:
        tx = out.sources.payment.transaction
        orders = {item.order_reference for item in (*extra.observations, *extra.receipts) if item.order_reference}
        if extra.clues and extra.clues.order_reference:
            orders.add(extra.clues.order_reference)
        if tx.merchant_order_reference and orders - {tx.merchant_order_reference}:
            raise Conflict
    return start_investigation(engine, row["customer_id"], combined)

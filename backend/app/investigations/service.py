"""Synchronous investigation lifecycle for the single simulated M2 employee."""

from datetime import datetime
from time import sleep
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ValidationError
from sqlalchemy import Connection, Engine, RowMapping, func, select
from sqlalchemy.exc import SQLAlchemyError

from app.actions.contracts import Action, Unavailable
from app.agent.discovery import DiscoveryRecord
from app.agent.finalization import Assessment
from app.agent.graph import M2_SNAPSHOT, EvidenceProvenance, InvestigationOutcome, PairedEvidence, run_investigation
from app.db.models import Customer, Investigation
from app.investigations.contracts import (
    EMPLOYEE_ID, AggregateMoney, Complaint, Instant, InvestigationContext, InvestigationInput, InvestigationResult,
)
from app.investigations.projection import Citation, ComplaintContext
from app.investigations.persistence import deserialize_outcome, serialize_outcome
from app.retrieval.recommend import recommend
from app.investigations.policy_v4 import Recommendation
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
    execution_status: Literal["running", "completed", "failed"]
    effective_at: Instant
    created_at: Instant
    completed_at: Instant | None
    failure_code: FailureCode | None
    discovery: DiscoveryRecord | None = None
    policy: Recommendation | None = None
    routing: Route | None = None
    result: InvestigationResult | None = None
    outstanding_hold: AggregateMoney | None = None
    termination_reason: Literal["determined", "indeterminate", "fallback"] | None = None
    explanation: str | None = None
    explanation_source: Literal["assessment", "fallback", "deterministic"] | None = None
    citations: tuple[Citation, ...] = ()
    assessment: Assessment | None = None


def customers(engine: Engine, limit: int, offset: int) -> list[CustomerOption]:
    statement = (
        select(Customer.customer_id, Customer.full_name)
        .where(Customer.created_at <= M2_SNAPSHOT)
        .order_by(Customer.full_name, Customer.customer_id).limit(limit).offset(offset)
    )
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
    fields["context"] = ComplaintContext.submitted(row["customer_id"], complaint)
    if row["execution_status"] != "completed":
        return InvestigationView(**fields)

    out = validated_outcome(row, complaint)
    explanation = out.explanation
    return InvestigationView(
        **fields, discovery=out.discovery, routing=out.routing, result=out.result, termination_reason=out.termination_reason,
        outstanding_hold=out.reconciliation.outstanding_hold if isinstance(out.reconciliation, PairedResult) else None,
        explanation=explanation.text, explanation_source=explanation.source,
        citations=tuple(Citation.saved(out, f) for f in explanation.facts),
        assessment=explanation.assessment, policy=out.policy.recommendation if out.policy else None,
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

    if row["outcome"] and row["outcome"].get("version") == "v4":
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

    key = uuid4()
    try:
        with engine.begin() as db:
            if db.scalar(select(Customer.customer_id).where(
                Customer.customer_id == customer_id, Customer.created_at <= M2_SNAPSHOT,
            )) is None:
                raise NotFound
            db.execute(TABLE.insert().values(
                id=key, **context.model_dump(), complaint=complaint.model_dump(mode="json"),
            ))
    except SQLAlchemyError:
        raise PersistenceError(key) from None

    # The running row is committed and the connection returned before either model call.
    failure: FailureCode | None = None
    stored = None
    try:
        outcome = run_investigation(case, engine)
    except Exception:
        failure = "execution_failed"
    else:
        try:
            stored = serialize_outcome(outcome if outcome.discovery else recommend(outcome, engine))
        except Exception:
            failure = "invalid_outcome"

    try:
        view = _finish(engine, key, outcome=stored, failure=failure)
    except (SQLAlchemyError, ValueError, TypeError, ArithmeticError):
        # A lost commit acknowledgement is ambiguous. Never replay or overwrite the result.
        raise PersistenceError(key) from None

    if view.execution_status == "completed" and not view.discovery:
        from app.actions import business, workflow

        try:
            view.action = business.initialize(engine, key)
            view.action = workflow.advance(engine, view.action)
        except Exception:
            # The financial commit stands even when operational storage is unavailable.
            view.approval_unavailable = True
    return view

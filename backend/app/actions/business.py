"""Authoritative transactions. Only a committed employee decision can authorize a receipt."""

from uuid import UUID

from sqlalchemy import Connection, Engine, RowMapping, select, text

from app.actions.contracts import Action, Conflict, Decision, Event, Receipt, Unavailable
from app.actions.proposals import CASES, PROPOSALS, proposal_contents, propose
from app.db.models import ActionAuditEvent, ActionDecision, DisputeRegistration, RegisteredPayment
from app.investigations.contracts import EMPLOYEE_ID
from app.investigations.service import NotFound
from app.rules.registration import Withheld

P = PROPOSALS.c
C = CASES.c
D = ActionDecision.__table__.c
R = DisputeRegistration.__table__.c
E = ActionAuditEvent.__table__.c
OWNED = PROPOSALS.join(CASES, (P.investigation_id == C.id) & (P.customer_id == C.customer_id)
                       & (P.employee_id == C.employee_id))


def _case(db: Connection, key: UUID, *, lock: bool) -> RowMapping:
    q = select(CASES).where(C.id == key, C.employee_id == EMPLOYEE_ID)
    row = db.execute(q.with_for_update() if lock else q).mappings().one_or_none()
    if row is None:
        raise NotFound
    return row


def timeline(engine: Engine, key: UUID) -> list[Event]:
    with engine.connect() as db:
        _case(db, key, lock=False)
        rows = db.execute(select(E.action_id, P.version, E.event, E.created_at).select_from(
            OWNED.join(ActionAuditEvent.__table__, E.action_id == P.id)
        ).where(C.id == key, E.employee_id == EMPLOYEE_ID, P.employee_id == EMPLOYEE_ID)
            .order_by(P.version, E.created_at, E.id))
        return [Event.model_validate(row) for row in rows.mappings()]


def _attempts(row: RowMapping) -> tuple[UUID, ...]:
    return tuple(tx for tx in (row["transaction_id"], row["related_transaction_id"]) if tx)


def _verify_claims(db: Connection, row: RowMapping) -> None:
    claims = db.scalars(select(RegisteredPayment.transaction_id).where(
        RegisteredPayment.action_id == row["id"]).order_by(RegisteredPayment.transaction_id))
    if tuple(claims) != _attempts(row):
        raise Unavailable


def current(db: Connection, key: UUID) -> Action | None:
    row = db.execute(select(PROPOSALS, D.decision, R.reference, R.registered_at).select_from(
        OWNED.outerjoin(ActionDecision.__table__, P.id == D.action_id)
        .outerjoin(DisputeRegistration.__table__, P.id == R.action_id)
    ).where(C.id == key, P.employee_id == EMPLOYEE_ID).order_by(P.version.desc()).limit(1)).mappings().first()
    if row is None:
        return None
    receipt = None
    if row["status"] == "executed":
        if row["decision"] != "approved" or not row["reference"]:
            raise Unavailable
        _verify_claims(db, row)
        receipt = Receipt.model_validate(row)
    elif row["reference"]:
        raise Unavailable
    return Action.model_validate({**row, "receipt": receipt})


def initialize(engine: Engine, key: UUID) -> Action | None:
    with engine.begin() as db:
        row = _case(db, key, lock=True)
        if row["execution_status"] != "completed":
            raise Conflict
        existing = db.scalar(select(P.id).where(P.investigation_id == key))
        if existing is None:
            result = propose(db, key)
            if result == Withheld.UNAVAILABLE:
                raise Unavailable
        action = current(db, key)
        if existing and action and action.status == "pending":
            case, locked = _lock(db, action.id, action.version)
            if not _valid(db, case, locked):
                _transition(db, locked, "invalidated")
                action = current(db, key)
        if action is None and existing:
            raise NotFound
        return action


def recovered(db: Connection, action: Action) -> None:
    _transition(db, action.model_dump(), "recovered")


def _transition(db: Connection, row: RowMapping | dict, target: str) -> None:
    db.execute(text("SELECT public.advance_registration(:id, :version, :employee, :target)"),
               dict(id=row["id"], version=row["version"], employee=EMPLOYEE_ID, target=target))


def _lock(db: Connection, action_id: UUID, version: int) -> tuple[RowMapping, RowMapping]:
    key = db.scalar(select(C.id).select_from(OWNED).where(P.id == action_id, P.employee_id == EMPLOYEE_ID))
    if not key:
        raise NotFound
    case = _case(db, key, lock=True)
    row = db.execute(select(PROPOSALS).select_from(OWNED).where(
        C.id == key, P.employee_id == EMPLOYEE_ID).order_by(P.version.desc()).limit(1)).mappings().first()
    if not row or row["id"] != action_id or row["version"] != version:
        raise Conflict
    _transition(db, row, "lock")
    return case, row


def _valid(db: Connection, case: RowMapping, row: RowMapping) -> bool:
    # Transaction advisory locks serialize shared attempts without UPDATE privileges on banking rows.
    for lock in sorted({tx.int & 0x7FFFFFFF for tx in _attempts(row)}):
        db.execute(text("SELECT pg_advisory_xact_lock(52, :lock)"), {"lock": lock})
    result = proposal_contents(db, case)
    if result == Withheld.UNAVAILABLE:
        raise Unavailable
    return not isinstance(result, Withheld) and all(row[k] == v for k, v in result[1].items())


def decide(engine: Engine, action_id: UUID, request: Decision) -> Action:
    with engine.begin() as db:
        case, row = _lock(db, action_id, request.version)
        prior = db.scalar(select(D.decision).where(D.action_id == action_id))
        if prior:
            if prior != request.decision:
                raise Conflict
        elif row["status"] != "pending":
            raise Conflict
        elif not _valid(db, case, row):
            _transition(db, row, "invalidated")
        else:
            _transition(db, row, request.decision)
        action = current(db, case["id"])
        if not action:
            raise NotFound
        return action


def execute(engine: Engine, action_id: UUID, version: int) -> None:
    with engine.begin() as db:
        case, row = _lock(db, action_id, version)
        if row["status"] != "approved":
            return
        if db.scalar(select(D.decision).where(D.action_id == action_id, D.employee_id == EMPLOYEE_ID)) != "approved":
            _transition(db, row, "failed")
        elif not _valid(db, case, row):
            _transition(db, row, "invalidated")
        else:
            _transition(db, row, "executed")
            _verify_claims(db, row)

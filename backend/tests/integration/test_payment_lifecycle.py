"""Lifecycle evidence from guarded, rollback-only PostgreSQL fixtures."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import Connection, event, select, text

from app.banking.evidence import PaymentEvidence, PaymentUnavailable, get_payment_evidence
from app.db.base import Base
from app.db.models import (
    Authorization, Card, ClearingRecord, Customer, LedgerEntry, Merchant,
    Refund, Reversal, Transaction,
)
from app.investigations.contracts import InvestigationContext
from migrations.schema import APPROVAL_REVISION
from migrations.database import APP, MIGRATOR, guarded_connection

pytestmark = [pytest.mark.integration, pytest.mark.banking]
START = datetime(2026, 3, 1, tzinfo=UTC)
AMOUNT = Decimal("400.50")


def uid(n: int) -> UUID:
    return UUID(int=n)


def at(minutes: int) -> datetime:
    return START + timedelta(minutes=minutes)


def context(minutes: int = 20) -> InvestigationContext:
    return InvestigationContext(customer_id=uid(1), employee_id=uid(3), effective_at=at(minutes))


@pytest.fixture(scope="module")
def db() -> Iterator[Connection]:
    with guarded_connection(MIGRATOR, test=True) as conn:
        assert conn.scalars(text("SELECT version_num FROM public.alembic_version")).all() == [
            APPROVAL_REVISION
        ]
        for table in Base.metadata.tables.values():
            assert conn.scalar(select(1).select_from(table).limit(1)) is None

        def insert(model: type[Base], **values: object) -> None:
            conn.execute(model.__table__.insert().values(**values))

        for owner in (1, 2):
            insert(Customer, customer_id=uid(owner), full_name="Test Customer", created_at=at(-20))
            insert(Card, customer_id=uid(owner), card_id=uid(owner + 10), last_four="1122",
                   network="VISA", card_type="DEBIT", status="ACTIVE", issued_at=at(-10))
        insert(Merchant, merchant_id=uid(20), merchant_name="Market", country_code="IN")
        # 30 is the selected payment, 31 shares its card, 32 is foreign, 33 is bare.
        for tx in (30, 31, 32, 33, 34):
            insert(Transaction, transaction_id=uid(tx), card_id=uid(12 if tx == 32 else 11),
                   merchant_id=uid(20), amount=AMOUNT, currency="INR", channel="POS",
                   processing_status="APPROVED", initiated_at=at(21 if tx == 34 else 0))
        insert(Authorization, authorization_id=uid(40), transaction_id=uid(30), amount=AMOUNT,
               requested_at=at(1), authorized_at=at(2), status="CAPTURED")
        insert(Authorization, authorization_id=uid(41), transaction_id=uid(30), amount=AMOUNT,
               requested_at=at(15), authorized_at=at(16), expires_at=at(60),
               released_at=at(24), status="RELEASED")
        for n, tx, received in [(51, 30, 5), (50, 30, 3), (52, 31, 3)]:
            insert(ClearingRecord, transaction_id=uid(tx), clearing_id=uid(n), amount=AMOUNT,
                   authorization_id=uid(40) if tx == 30 else None, status="ACCEPTED",
                   received_at=at(received), processed_at=at(received + 1))
        for n, state, start, end in [
            (60, "COMPLETED", 8, 9), (61, "PENDING", 11, None),
            (62, "COMPLETED", 12, 13), (63, "FAILED", 19, 22),
        ]:
            insert(Reversal, reversal_id=uid(n), transaction_id=uid(30), clearing_id=uid(51),
                   amount=AMOUNT, status=state, initiated_at=at(start),
                   completed_at=at(end) if state == "COMPLETED" else None,
                   failed_at=at(end) if state == "FAILED" else None)
        # Matching amounts on a different transaction, a different card and an unmatched refund.
        for n, tx, observed in [(70, 30, 14), (71, 31, 14), (72, 32, 14), (73, None, 14), (74, 30, 21)]:
            insert(Refund, refund_id=uid(n), transaction_id=uid(tx) if tx else None,
                   card_id=uid(12 if tx == 32 else 11), amount=AMOUNT, currency="INR",
                   initiated_at=at(13), observed_at=at(observed), issuer_received_at=at(14),
                   status="POSTED")
            insert(LedgerEntry, entry_id=uid(n + 100), refund_id=uid(n), direction="CREDIT",
                   amount=AMOUNT, posted_at=at(21 if n == 74 else 20))
        for n, tx, source in [(81, 30, 51), (80, 30, 50), (82, 31, 52)]:
            insert(LedgerEntry, entry_id=uid(n), transaction_id=uid(tx), clearing_id=uid(source),
                   direction="DEBIT", amount=AMOUNT, posted_at=at(7))
        insert(LedgerEntry, entry_id=uid(83), transaction_id=uid(30), reversal_id=uid(60),
               direction="CREDIT", amount=AMOUNT, posted_at=at(10))
        yield conn
    with guarded_connection(APP, test=True) as reader:
        for table in Base.metadata.tables.values():
            assert reader.scalar(select(1).select_from(table).limit(1)) is None


@pytest.fixture
def statements(db: Connection) -> Iterator[list[str]]:
    calls = []

    def record(conn, cursor, statement, parameters, context, executemany):
        calls.append(statement.split()[0])

    event.listen(db, "before_cursor_execute", record)
    try:
        yield calls
    finally:
        event.remove(db, "before_cursor_execute", record)


def test_linked_evidence(db: Connection, statements: list[str]) -> None:
    result = get_payment_evidence(db, context(), uid(30))
    assert statements == ["SELECT"] * 6
    assert result == get_payment_evidence(db, context(), uid(30))
    assert PaymentEvidence.model_validate_json(result.model_dump_json()) == result
    assert result.transaction.transaction_id == uid(30)
    assert result.transaction.merchant_name == "Market"
    assert result.transaction.amount == AMOUNT
    assert result.transaction.processing_status == "APPROVED"
    assert [(a.authorization_id, a.status) for a in result.authorizations] == [
        (uid(40), "CAPTURED"), (uid(41), None),
    ]
    assert [(c.clearing_id, c.authorization_id, c.status) for c in result.clearings] == [
        (uid(50), uid(40), "ACCEPTED"), (uid(51), uid(40), "ACCEPTED"),
    ]
    assert [(r.reversal_id, r.clearing_id, r.status) for r in result.reversals] == [
        (uid(60), uid(51), "COMPLETED"), (uid(61), uid(51), "PENDING"),
        (uid(62), uid(51), "COMPLETED"), (uid(63), uid(51), None),
    ]
    refund, = result.refunds
    assert (refund.refund_id, refund.transaction_id, refund.status) == (uid(70), uid(30), "POSTED")
    assert [(e.entry_id, e.direction, e.clearing_id, e.reversal_id, e.refund_id, e.transaction_id)
            for e in result.ledger_entries] == [
        (uid(80), "DEBIT", uid(50), None, None, uid(30)),
        (uid(81), "DEBIT", uid(51), None, None, uid(30)),
        (uid(83), "CREDIT", None, uid(60), None, uid(30)),
        (uid(170), "CREDIT", None, None, uid(70), None),
    ]
    assert all(e.amount == AMOUNT for e in result.ledger_entries)


@pytest.mark.parametrize("tx", [32, 34, 999])
def test_unavailable(db: Connection, statements: list[str], tx: int) -> None:
    with pytest.raises(PaymentUnavailable, match="^Payment unavailable$"):
        get_payment_evidence(db, context(), uid(tx))
    assert statements == ["SELECT"]


def test_bare_attempt_at_cutoff(db: Connection) -> None:
    result = get_payment_evidence(db, context(0), uid(33))
    assert result.transaction.initiated_at == START
    assert result.authorizations == result.clearings == result.reversals == ()
    assert result.refunds == result.ledger_entries == ()


def test_authorization_and_clearing_cutoffs(db: Connection) -> None:
    assert get_payment_evidence(db, context(0), uid(30)).authorizations == ()
    early = get_payment_evidence(db, context(1), uid(30))
    assert early.transaction.processing_status is None
    auth, = early.authorizations
    assert auth.status is auth.authorized_at is None
    assert auth.requested_at == at(1)
    assert early.clearings == ()
    partial = get_payment_evidence(db, context(5), uid(30))
    assert partial.authorizations[0].status is None
    assert partial.clearings[0].processed_at == at(4)
    assert partial.clearings[1].processed_at is partial.clearings[1].status is None
    assert partial.ledger_entries == ()
    complete = get_payment_evidence(db, context(6), uid(30))
    assert complete.authorizations[0].status == "CAPTURED"
    assert complete.clearings[1].processed_at == at(6)


def test_reversal_and_refund_cutoffs(db: Connection) -> None:
    before = get_payment_evidence(db, context(7), uid(30))
    assert before.reversals == before.refunds == ()
    assert [e.entry_id for e in before.ledger_entries] == [uid(80), uid(81)]
    started = get_payment_evidence(db, context(8), uid(30))
    reversal, = started.reversals
    assert reversal.status is reversal.completed_at is None
    completed = get_payment_evidence(db, context(9), uid(30))
    assert completed.reversals[0].completed_at == at(9)
    assert len(completed.ledger_entries) == 2
    observed = get_payment_evidence(db, context(14), uid(30))
    assert observed.refunds[0].status is None
    assert observed.refunds[0].observed_at == at(14)
    assert [e.entry_id for e in observed.ledger_entries] == [uid(80), uid(81), uid(83)]
    assert not observed.reversals[-1].failed_at
    assert observed.reversals[-1].completed_at == at(13)


def test_scheduled_expiry_and_later_events(db: Connection) -> None:
    current = get_payment_evidence(db, context(), uid(30))
    auth = current.authorizations[-1]
    assert auth.expires_at == at(60) and auth.released_at is auth.status is None
    assert current.reversals[-1].failed_at is None
    later = get_payment_evidence(db, context(24), uid(30))
    assert later.authorizations[-1].released_at == at(24)
    assert later.authorizations[-1].status == "RELEASED"
    assert later.reversals[-1].failed_at == at(22)
    assert later.reversals[-1].status == "FAILED"
    assert [r.refund_id for r in later.refunds] == [uid(70), uid(74)]
    assert [e.entry_id for e in later.ledger_entries] == [uid(80), uid(81), uid(83), uid(170), uid(174)]


def test_refund_observation_and_later_milestones(db: Connection) -> None:
    savepoint = db.begin_nested()
    try:
        for n, state, received, failed in [
            (90, "ISSUER_RECEIVED", at(22), None), (91, "FAILED", None, at(22)),
        ]:
            db.execute(Refund.__table__.insert().values(
                refund_id=uid(n), transaction_id=uid(33), card_id=uid(11), amount=AMOUNT,
                currency="INR", status=state, observed_at=at(20), issuer_received_at=received,
                failed_at=failed,
            ))
        assert get_payment_evidence(db, context(19), uid(33)).refunds == ()
        current = get_payment_evidence(db, context(), uid(33))
        assert [r.refund_id for r in current.refunds] == [uid(90), uid(91)]
        assert all(r.status is r.issuer_received_at is r.failed_at is None for r in current.refunds)
        later = get_payment_evidence(db, context(22), uid(33))
        assert [(r.status, r.issuer_received_at, r.failed_at) for r in later.refunds] == [
            ("ISSUER_RECEIVED", at(22), None), ("FAILED", None, at(22)),
        ]
        assert later.ledger_entries == ()
    finally:
        savepoint.rollback()

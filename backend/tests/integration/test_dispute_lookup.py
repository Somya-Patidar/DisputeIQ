"""Scoped lookup against rollback-only disputeiq_test fixtures."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import Connection, event, select, text

from app.banking.disputes import get_existing_disputes
from app.banking.evidence import PaymentUnavailable
from app.db.base import Base
from app.db.models import Card, Customer, Dispute, Merchant, Transaction
from app.investigations.contracts import InvestigationContext
from migrations.schema import APPROVAL_REVISION
from migrations.database import APP, MIGRATOR, guarded_connection

pytestmark = [pytest.mark.integration, pytest.mark.banking]


def uid(n: int) -> UUID:
    return UUID(int=n)


def at(minutes: int) -> datetime:
    return datetime(2026, 3, 1, tzinfo=UTC) + timedelta(minutes=minutes)


def context(minutes: int) -> InvestigationContext:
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
        for tx in (30, 31, 32, 33, 34):
            insert(Transaction, transaction_id=uid(tx), card_id=uid(12 if tx == 32 else 11),
                   merchant_id=uid(20), amount=Decimal("400.50"), currency="INR", channel="POS",
                   processing_status="APPROVED", initiated_at=at(21 if tx == 34 else 0))
        for n, tx, category, status, opened, closed in [
            (43, 30, "DUPLICATE", "RESOLVED", 2, 10),
            (42, 30, "MISSING_REFUND", "AWAITING_INFORMATION", 5, None),
            (41, 30, "FAILED_PAYMENT", "REJECTED", 5, 8),
            (40, 30, "DUPLICATE", "OPEN", 21, None),
            (44, 31, "DUPLICATE", "UNDER_REVIEW", 1, None),
            (45, 32, "MISSING_REFUND", "OPEN", 1, None),
            (46, 34, "FAILED_PAYMENT", "CLOSED", 22, None),
        ]:
            insert(Dispute, dispute_id=uid(n), transaction_id=uid(tx), dispute_reference=f"D-{n}",
                   category=category, disputed_amount=Decimal("80.25"), status=status,
                   opened_at=at(opened), due_at=at(30) if n == 43 else None,
                   closed_at=at(closed) if closed is not None else None)
        yield conn
    with guarded_connection(APP, test=True) as reader:
        for table in Base.metadata.tables.values():
            assert reader.scalar(select(1).select_from(table).limit(1)) is None


@pytest.fixture(autouse=True)
def one_select(db: Connection) -> Iterator[None]:
    statements = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement.split()[0])

    event.listen(db, "before_cursor_execute", record)
    try:
        yield
    finally:
        event.remove(db, "before_cursor_execute", record)
    assert statements == ["SELECT"]


@pytest.mark.parametrize("tx", [32, 34, 999])
def test_unavailable(db: Connection, tx: int) -> None:
    with pytest.raises(PaymentUnavailable, match="^Payment unavailable$"):
        get_existing_disputes(db, context(20), uid(tx))


@pytest.mark.parametrize(("tx", "minute"), [(33, 0), (30, 1), (34, 21)])
def test_no_visible_disputes(db: Connection, tx: int, minute: int) -> None:
    assert get_existing_disputes(db, context(minute), uid(tx)) == ()


def test_same_customer_other_payment(db: Connection) -> None:
    dispute, = get_existing_disputes(db, context(20), uid(31))
    assert dispute.dispute_id == uid(44) and dispute.transaction_id == uid(31)
    assert dispute.dispute_reference == "D-44" and dispute.status == "UNDER_REVIEW"
    assert dispute.disputed_amount == Decimal("80.25")
    assert dispute.due_at is dispute.closed_at is None


def test_opening_boundary_hides_later_resolution(db: Connection) -> None:
    dispute, = get_existing_disputes(db, context(2), uid(30))
    assert dispute.opened_at == at(2) and dispute.due_at == at(30)
    assert dispute.status is dispute.closed_at is None


def test_order_and_closure_boundary(db: Connection) -> None:
    rows = get_existing_disputes(db, context(10), uid(30))
    assert isinstance(rows, tuple)
    assert all(d.transaction_id == uid(30) for d in rows)
    assert [(d.dispute_id, d.category, d.status, d.closed_at) for d in rows] == [
        (uid(43), "DUPLICATE", "RESOLVED", at(10)),
        (uid(41), "FAILED_PAYMENT", "REJECTED", at(8)),
        (uid(42), "MISSING_REFUND", "AWAITING_INFORMATION", None),
    ]


def test_later_dispute_preserved_at_opening(db: Connection) -> None:
    rows = get_existing_disputes(db, context(21), uid(30))
    assert [d.dispute_id for d in rows] == [uid(43), uid(41), uid(42), uid(40)]
    assert rows[-1].status == "OPEN"


def test_undated_terminal_status(db: Connection) -> None:
    dispute, = get_existing_disputes(db, context(22), uid(34))
    assert dispute.status is dispute.closed_at is None

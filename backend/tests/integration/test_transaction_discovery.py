"""Exercise the actual PostgreSQL search with rollback-only payment attempts."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import Connection, select, text

from app.banking.search import TransactionSearch, TransactionSearchResult, search_transactions
from app.db.base import Base
from app.db.models import Card, Customer, Merchant, Transaction
from app.investigations.contracts import InvestigationContext
from migrations.schema import APPROVAL_REVISION
from migrations.database import APP, MIGRATOR, guarded_connection

pytestmark = [pytest.mark.integration, pytest.mark.banking]

CUTOFF = datetime(2026, 2, 2, 12, tzinfo=UTC)
HOUR = timedelta(hours=1)
CONTEXT = InvestigationContext(customer_id=UUID(int=1), employee_id=UUID(int=3), effective_at=CUTOFF)


@pytest.fixture(scope="module")
def db() -> Iterator[Connection]:
    with guarded_connection(MIGRATOR, test=True) as conn:
        assert conn.scalars(text("SELECT version_num FROM public.alembic_version")).all() == [
            APPROVAL_REVISION
        ]
        for table in Base.metadata.tables.values():
            assert conn.scalar(select(1).select_from(table).limit(1)) is None
        conn.execute(Customer.__table__.insert(), [
            dict(customer_id=UUID(int=i), full_name="Test Customer", created_at=CUTOFF - 100 * HOUR)
            for i in (1, 2)
        ])
        conn.execute(Card.__table__.insert(), [
            dict(card_id=UUID(int=card), customer_id=UUID(int=owner), last_four="1234",
                 network="VISA", card_type="DEBIT", status="ACTIVE", issued_at=CUTOFF - 90 * HOUR)
            for card, owner in [(10, 1), (11, 1), (12, 2)]
        ])
        conn.execute(Merchant.__table__.insert(), [
            dict(merchant_id=UUID(int=i), merchant_name=name, country_code="IN")
            for i, name in enumerate(
                ["Test Market", "Other Shop", "50% Off", "50X Off", "A_B", "AXB",
                 "A/B", r"A\B", "Repeat Store"], start=20,
            )
        ])
        # ID, card, merchant, amount, reference, hours before the cutoff.
        attempts = [
            (100, 10, 20, "123.40", "Order-A", 2),
            (101, 11, 20, "123.41", None, 1),
            (102, 10, 20, "123.40", "Order-B", 0),
            (103, 10, 21, "123.40", "order-a", 3),
            (104, 12, 20, "123.40", "Order-A", 2),
            (105, 10, 20, "123.40", "Order-A", -1),
            *((i + 100, 10, i, "5.00", None, 4) for i in range(22, 28)),
            *((i, 10, 28, "8.00", None, 6 if i < 210 else 5) for i in range(211, 199, -1)),
        ]
        conn.execute(Transaction.__table__.insert(), [
            dict(transaction_id=UUID(int=i), card_id=UUID(int=card), merchant_id=UUID(int=merchant),
                 amount=Decimal(amount), merchant_order_reference=reference, currency="INR",
                 initiated_at=CUTOFF - hours * HOUR, channel="POS", processing_status="APPROVED")
            for i, card, merchant, amount, reference, hours in attempts
        ])
        yield conn
    # Closing the guarded connection rolls back the uncommitted fixtures.
    with guarded_connection(APP, test=True) as reader:
        for table in Base.metadata.tables.values():
            assert reader.scalar(select(1).select_from(table).limit(1)) is None


def ids(result: TransactionSearchResult) -> list[int]:
    return [candidate.transaction_id.int for candidate in result.candidates]


def test_merchant_search_across_owned_cards(db: Connection) -> None:
    result = search_transactions(db, CONTEXT, TransactionSearch(merchant_name="sT mArK"))
    assert ids(result) == [102, 101, 100]
    assert not result.has_more
    assert result.candidates[1].merchant_order_reference is None
    first = result.candidates[0]
    assert first.model_dump() == {
        "transaction_id": UUID(int=102), "merchant_name": "Test Market",
        "amount": Decimal("123.40"), "currency": "INR", "initiated_at": CUTOFF,
        "merchant_order_reference": "Order-B",
    }
    assert first.initiated_at.tzinfo is UTC
    assert first.model_dump(mode="json")["amount"] == "123.40"


def test_amount_combination_and_customer_scope(db: Connection) -> None:
    amount = Decimal("123.40")
    assert ids(search_transactions(db, CONTEXT, TransactionSearch(amount=amount))) == [102, 100, 103]
    clues = TransactionSearch(merchant_name="market", amount=amount)
    assert ids(search_transactions(db, CONTEXT, clues)) == [102, 100]
    other = InvestigationContext(
        customer_id=UUID(int=2), employee_id=CONTEXT.employee_id, effective_at=CUTOFF,
    )
    assert ids(search_transactions(db, other, clues)) == [104]


@pytest.mark.parametrize("reference,expected", [
    ("Order-A", [100]), ("order-a", [103]), ("Order", []), ("Order-%", []),
])
def test_exact_reference(db: Connection, reference: str, expected: list[int]) -> None:
    clues = TransactionSearch(merchant_order_reference=reference)
    result = search_transactions(db, CONTEXT, clues)
    assert ids(result) == expected
    assert not result.has_more


@pytest.mark.parametrize("clue,expected", [
    ("%", [122]), ("_", [124]), ("/", [126]), ("\\", [127]),
    ("50% oF", [122]), ("A_B", [124]), ("' OR TRUE --", []),
])
def test_literal_merchant_substrings(db: Connection, clue: str, expected: list[int]) -> None:
    result = search_transactions(db, CONTEXT, TransactionSearch(merchant_name=clue))
    assert ids(result) == expected
    assert not result.has_more


def test_inclusive_range_and_mandatory_cutoff(db: Connection) -> None:
    clues = TransactionSearch(start_at=CUTOFF - 2 * HOUR, end_at=CUTOFF - HOUR)
    assert ids(search_transactions(db, CONTEXT, clues)) == [101, 100]
    exact = TransactionSearch(start_at=CUTOFF, end_at=CUTOFF)
    assert ids(search_transactions(db, CONTEXT, exact)) == [102]
    wider = TransactionSearch(merchant_name="Market", end_at=CUTOFF + 2 * HOUR)
    assert ids(search_transactions(db, CONTEXT, wider)) == [102, 101, 100]
    future = TransactionSearch(start_at=CUTOFF + HOUR)
    assert search_transactions(db, CONTEXT, future) == TransactionSearchResult(
        candidates=(), has_more=False,
    )


def test_ties_and_truncation(db: Connection) -> None:
    clues = TransactionSearch(merchant_name="repeat")
    result = search_transactions(db, CONTEXT, clues)
    assert ids(result) == [210, 211, *range(200, 208)]
    assert result.has_more
    assert search_transactions(db, CONTEXT, clues) == result
    ten = TransactionSearch(merchant_name="repeat", end_at=CUTOFF - 6 * HOUR)
    result = search_transactions(db, CONTEXT, ten)
    assert ids(result) == list(range(200, 210))
    assert not result.has_more


@contextmanager
def refund_fixture(db: Connection) -> Iterator[None]:
    savepoint = db.begin_nested()
    try:
        yield
    finally:
        savepoint.rollback()


def test_reference_ownership_cutoff_and_indirect_credits(db: Connection) -> None:
    from app.banking.refunds import trace_refund_reference
    from app.db.models import LedgerEntry, Refund

    with refund_fixture(db):
        for key, card, tx, ref, age in [
            (1, 10, 100, "shared", 1), (2, 11, None, "shared", 1),
            (3, 12, 104, "shared", 1), (4, 12, None, "foreign", 1),
            (5, 10, 105, "future-payment", 1), (6, 11, None, "future", -1),
            (7, 11, None, "pending", 1), (8, 10, 100, "failed", 1),
            (9, 10, 100, "replacement", 1),
        ]:
            db.execute(Refund.__table__.insert().values(
                refund_id=UUID(int=key), card_id=UUID(int=card), transaction_id=UUID(int=tx) if tx else None,
                refund_reference=ref, amount="8.00", currency="INR", status="FAILED" if key == 8 else "POSTED",
                observed_at=CUTOFF - age*HOUR, initiated_at=CUTOFF - age*HOUR,
                failed_at=CUTOFF if key == 8 else None,
            ))
            if key != 8:
                db.execute(LedgerEntry.__table__.insert().values(
                    entry_id=UUID(int=key), refund_id=UUID(int=key), direction="CREDIT", amount="8.00",
                    posted_at=CUTOFF + HOUR if key in (6, 7) else CUTOFF,
                ))
        shared = trace_refund_reference(db, CONTEXT, "shared")
        assert shared.exact and shared.linked is None
        assert [c.refund_id.int for c in shared.candidates] == [1, 2]
        assert [c.entry_id.int for c in shared.credits] == [1, 2]
        for ref in ("foreign", "future-payment", "future", "SHARED", "sh%"):
            result = trace_refund_reference(db, CONTEXT, ref)
            assert not result.candidates and not result.credits
        unknown = trace_refund_reference(db, CONTEXT, "no-match", Decimal("8.00"))
        assert not unknown.exact and unknown.linked is None
        assert [c.refund_id.int for c in unknown.candidates] == [2, 7]
        assert [e.entry_id.int for e in unknown.credits] == [2]
        pending = trace_refund_reference(db, CONTEXT, "pending")
        assert pending.candidates[0].status is None and not pending.credits
        failed = trace_refund_reference(db, CONTEXT, "failed")
        assert failed.candidates[0].status == "FAILED" and not failed.credits
        assert failed.linked == trace_refund_reference(db, CONTEXT, "replacement").linked == UUID(int=100)


def test_refund_reference_is_not_a_unique_key(db: Connection) -> None:
    from app.banking.refunds import trace_refund_reference
    from app.db.models import Refund

    with refund_fixture(db):
        db.execute(Refund.__table__.insert(), [
            dict(refund_id=UUID(int=i), card_id=UUID(int=10), transaction_id=UUID(int=100),
                 refund_reference="many", amount="1.00", currency="INR", status="PROCESSING",
                 observed_at=CUTOFF, initiated_at=CUTOFF)
            for i in range(1, 12)
        ])
        trace = trace_refund_reference(db, CONTEXT, "many")
        assert trace.exact and trace.has_more and trace.linked is None
        assert [c.refund_id.int for c in trace.candidates] == list(range(1, 11))

"""PostgreSQL checks on the isolated, already migrated test database."""

from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import Connection, func, select, text
from sqlalchemy.exc import IntegrityError, ProgrammingError

from app.db import models
from app.db.base import Base
from migrations.schema import APPROVAL_REVISION, CHECKPOINT_TABLES
from migrations.database import APP, MIGRATOR, DatabaseGuardError, guarded_connection

pytestmark = [pytest.mark.integration, pytest.mark.banking]
TABLES = models.BANKING_TABLES
REVISION = APPROVAL_REVISION


@contextmanager
def banking_connection(role: str) -> Iterator[Connection]:
    try:
        with guarded_connection(role, test=True) as connection:
            yield connection
    except DatabaseGuardError as error:
        pytest.fail(str(error), pytrace=False)


@pytest.fixture(scope="module")
def migrator() -> Iterator[Connection]:
    with banking_connection(MIGRATOR) as connection:
        if not connection.scalar(text("SELECT to_regclass('public.alembic_version')")):
            pytest.fail("Migrate disputeiq_test before running banking tests.")
        versions = connection.scalars(text("SELECT version_num FROM public.alembic_version"))
        assert versions.all() == [REVISION]
        yield connection


def test_catalog(migrator: Connection) -> None:
    owners = dict(migrator.execute(text("""
        SELECT tablename, tableowner FROM pg_tables WHERE schemaname = 'public'
    """)).all())
    assert owners.pop("alembic_version") == MIGRATOR
    assert set(owners) == set(Base.metadata.tables) | CHECKPOINT_TABLES
    assert set(TABLES) == set(ROWS) and len(TABLES) == 10
    banking = {"names": list(TABLES)}
    assert set(owners.values()) == {MIGRATOR}
    assert migrator.scalar(text("""
        SELECT count(*) FROM pg_attribute a JOIN pg_class t ON t.oid = a.attrelid
        WHERE t.relnamespace = 'public'::regnamespace AND t.relkind = 'r'
          AND t.relname = ANY(:names) AND a.attnum > 0 AND NOT a.attisdropped
    """), banking) == 80
    constraints = migrator.execute(text("""
        SELECT contype, cardinality(conkey), conname FROM pg_constraint
        WHERE connamespace = 'public'::regnamespace
          AND conrelid IN (SELECT oid FROM pg_class WHERE relnamespace = 'public'::regnamespace
                           AND relname = ANY(:names))
    """), banking).all()
    assert Counter(kind for kind, _, _ in constraints) == {"p": 10, "f": 16, "u": 5, "c": 36}
    assert sum(kind == "f" and size == 2 for kind, size, _ in constraints) == 6
    assert {name for _, _, name in constraints} == {
        constraint.name for table in TABLES.values() for constraint in table.constraints
    }
    indexes = migrator.scalars(text("""
        SELECT i.relname FROM pg_index idx JOIN pg_class i ON i.oid = idx.indexrelid
        WHERE i.relnamespace = 'public'::regnamespace AND idx.indisvalid
          AND idx.indrelid IN (SELECT oid FROM pg_class WHERE relnamespace = 'public'::regnamespace
                              AND relname = ANY(:names))
          AND NOT EXISTS (SELECT FROM pg_constraint WHERE conindid = i.oid)
    """), banking).all()
    assert len(indexes) == 7
    assert set(indexes) == {index.name for table in TABLES.values() for index in table.indexes}
    assert migrator.scalar(text("SELECT extversion FROM pg_extension WHERE extname = 'vector'"))


def test_runtime_permissions() -> None:
    with banking_connection(APP) as app:
        assert app.execute(text("""
            SELECT has_schema_privilege('public', 'CREATE'),
                   has_database_privilege(current_database(), 'CREATE'),
                   has_table_privilege('public.alembic_version',
                       'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
        """)).one() == (False, False, False)
        with pytest.raises(ProgrammingError) as denied, app.begin_nested():
            app.exec_driver_sql("SELECT * FROM public.alembic_version LIMIT 0")
        assert denied.value.orig.sqlstate == "42501"
        for name, table in TABLES.items():
            assert app.execute(text("""
                SELECT has_table_privilege(oid, 'SELECT'),
                       has_table_privilege(oid, 'INSERT,UPDATE,DELETE,TRUNCATE'),
                       pg_get_userbyid(relowner) = current_user
                FROM pg_class WHERE oid = to_regclass(:name)
            """), {"name": f"public.{name}"}).one() == (True, False, False)
            app.execute(select(table).limit(0))
            key = next(iter(table.primary_key.columns)).name
            for sql in (
                f"INSERT INTO public.{name} SELECT * FROM public.{name} WHERE false",
                f"UPDATE public.{name} SET {key} = {key} WHERE false",
                f"DELETE FROM public.{name} WHERE false",
            ):
                with pytest.raises(ProgrammingError) as failure, app.begin_nested():
                    app.exec_driver_sql(sql)
                assert failure.value.orig.sqlstate == "42501"


NOW = datetime(2026, 1, 1, tzinfo=UTC)
EARLIER = NOW - timedelta(seconds=1)
AMOUNT = Decimal("100.00")
CUSTOMER, MERCHANT, CARD, OTHER_CARD, TX, OTHER_TX, AUTH, CLEARING, REVERSAL, REFUND, ENTRY, DISPUTE = (
    UUID(int=n) for n in range(1, 13)
)

# One valid row per table, in dependency order. Negative cases change one fact.
ROWS = {
    "customers": dict(customer_id=CUSTOMER, full_name="Test Customer", created_at=NOW),
    "merchants": dict(merchant_id=MERCHANT, merchant_name="Test Merchant", country_code="IN"),
    "cards": dict(
        card_id=CARD, customer_id=CUSTOMER, last_four="0123", network="VISA",
        card_type="DEBIT", status="ACTIVE", issued_at=NOW,
    ),
    "transactions": dict(
        transaction_id=TX, card_id=CARD, merchant_id=MERCHANT, amount=AMOUNT,
        currency="INR", channel="POS", processing_status="APPROVED", initiated_at=NOW,
    ),
    "authorizations": dict(
        authorization_id=AUTH, transaction_id=TX, amount=AMOUNT,
        status="APPROVED", requested_at=NOW, authorized_at=NOW,
    ),
    "clearing_records": dict(
        clearing_id=CLEARING, transaction_id=TX, authorization_id=AUTH,
        amount=Decimal("50.00"), status="ACCEPTED", received_at=NOW, processed_at=NOW,
    ),
    "reversals": dict(
        reversal_id=REVERSAL, transaction_id=TX, clearing_id=CLEARING,
        amount=Decimal("10.00"), status="COMPLETED", initiated_at=NOW, completed_at=NOW,
    ),
    "refunds": dict(
        refund_id=REFUND, card_id=CARD, transaction_id=TX, amount=Decimal("5.00"),
        currency="INR", status="PROCESSING", observed_at=NOW, initiated_at=NOW,
    ),
    "ledger_entries": dict(
        entry_id=ENTRY, transaction_id=TX, clearing_id=CLEARING,
        direction="DEBIT", amount=Decimal("50.00"), posted_at=NOW,
    ),
    "disputes": dict(
        dispute_id=DISPUTE, transaction_id=TX, dispute_reference="TEST-001",
        category="DUPLICATE", disputed_amount=AMOUNT, status="OPEN", opened_at=NOW,
    ),
}


def insert_copy(db: Connection, name: str, number: int, **changes: object) -> None:
    table = TABLES[name]
    key = next(iter(table.primary_key.columns)).name
    db.execute(table.insert(), {**ROWS[name], key: UUID(int=number), **changes})


@pytest.fixture(scope="module")
def linked(migrator: Connection) -> Connection:
    # The module connection is never committed. Closing it rolls back all fixtures.
    for table in Base.metadata.tables.values():
        if migrator.scalar(select(1).select_from(table).limit(1)):
            pytest.fail("Banking fixtures require empty tables in disputeiq_test.")
    for name, row in ROWS.items():
        migrator.execute(TABLES[name].insert(), row)
    insert_copy(migrator, "cards", OTHER_CARD.int)
    insert_copy(migrator, "transactions", OTHER_TX.int)
    return migrator


@pytest.fixture
def db(linked: Connection) -> Iterator[Connection]:
    savepoint = linked.begin_nested()
    try:
        yield linked
    finally:
        savepoint.rollback()


def test_repeated_events_and_refunds(db: Connection) -> None:
    insert_copy(db, "clearing_records", 20)
    insert_copy(db, "refunds", 21)
    insert_copy(db, "ledger_entries", 22)
    insert_copy(db, "ledger_entries", 23, clearing_id=None, reversal_id=REVERSAL,
                direction="CREDIT", amount=Decimal("10.00"))
    for column, value in (
        (models.Transaction.amount, AMOUNT),
        (models.ClearingRecord.transaction_id, TX),
        (models.Refund.transaction_id, TX),
        (models.LedgerEntry.clearing_id, CLEARING),
    ):
        assert db.scalar(select(func.count()).where(column == value)) == 2
    assert db.scalar(select(func.sum(models.LedgerEntry.amount)).where(
        models.LedgerEntry.clearing_id == CLEARING
    )) == Decimal("100.00")


def test_unmatched_refund_credit(db: Connection) -> None:
    insert_copy(db, "refunds", 30, transaction_id=None, status="POSTED")
    insert_copy(db, "ledger_entries", 31, transaction_id=None, clearing_id=None,
                refund_id=UUID(int=30), direction="CREDIT", amount=Decimal("5.00"))
    assert db.execute(text("""
        SELECT r.card_id, r.transaction_id, e.transaction_id, e.amount
        FROM refunds r JOIN ledger_entries e USING (refund_id)
        WHERE r.refund_id = :refund
    """), {"refund": UUID(int=30)}).one() == (CARD, None, None, Decimal("5.00"))


def test_hold_release_without_credit(db: Connection) -> None:
    insert_copy(db, "reversals", 40, clearing_id=None, authorization_id=AUTH)
    assert db.scalar(select(func.count()).where(models.LedgerEntry.reversal_id == UUID(int=40))) == 0


def check_rejected(
    db: Connection, table: str, changes: dict[str, object],
    constraint: str, state: str = "23514",
) -> None:
    if table == "disputes" and state != "23505":
        changes = {**changes, "dispute_reference": "TEST-002"}
    with pytest.raises(IntegrityError) as error, db.begin_nested():
        insert_copy(db, table, 90, **changes)
    assert error.value.orig.sqlstate == state
    assert error.value.orig.diag.constraint_name == constraint


@pytest.mark.parametrize("amount", [Decimal("-0.01"), Decimal("0"), Decimal("NaN")])
@pytest.mark.parametrize("name", [
    "transactions", "authorizations", "clearing_records", "reversals",
    "refunds", "ledger_entries", "disputes",
])
def test_invalid_money(db: Connection, name: str, amount: Decimal) -> None:
    field = "disputed_amount" if name == "disputes" else "amount"
    check_rejected(db, name, {field: amount}, f"ck_{name}_{field}")


@pytest.mark.parametrize(("name", "changes", "check"), [
    ("cards", {"last_four": "12X4"}, "last_four"),
    ("cards", {"last_four": "123"}, "last_four"),
    ("cards", {"status": "UNKNOWN"}, "status"),
    ("transactions", {"currency": "USD"}, "currency"),
    ("transactions", {"processing_status": "POSTED"}, "processing_status"),
    ("authorizations", {"authorized_at": EARLIER}, "approval_time"),
    ("authorizations", {"released_at": EARLIER}, "release_time"),
    ("authorizations", {"expires_at": EARLIER}, "expiry_time"),
    ("clearing_records", {"processed_at": EARLIER}, "processing_time"),
    ("reversals", {"completed_at": EARLIER}, "completion_time"),
    ("reversals", {"failed_at": EARLIER, "completed_at": None}, "failure_time"),
    ("refunds", {"issuer_received_at": EARLIER}, "receipt_time"),
    ("refunds", {"failed_at": EARLIER}, "failure_time"),
    ("refunds", {"currency": "USD"}, "currency"),
    ("disputes", {"due_at": EARLIER}, "due_time"),
    ("disputes", {"closed_at": EARLIER}, "close_time"),
    ("reversals", {"clearing_id": None}, "target"),
    ("reversals", {"authorization_id": AUTH}, "target"),
    ("ledger_entries", {"clearing_id": None}, "source"),
    ("ledger_entries", {"reversal_id": REVERSAL}, "source"),
    ("ledger_entries", {"direction": "CREDIT"}, "source_direction"),
    ("ledger_entries", {"transaction_id": None}, "source_direction"),
    ("ledger_entries", {"clearing_id": None, "reversal_id": REVERSAL}, "source_direction"),
    ("ledger_entries", {"clearing_id": None, "refund_id": REFUND, "direction": "CREDIT"},
     "source_direction"),
])
def test_row_checks(db: Connection, name: str, changes: dict[str, object], check: str) -> None:
    check_rejected(db, name, changes, f"ck_{name}_{check}")


@pytest.mark.parametrize(("name", "changes", "columns"), [
    ("cards", {"customer_id": UUID(int=99)}, "customer_id"),
    ("refunds", {"card_id": UUID(int=99), "transaction_id": None}, "card_id"),
    ("clearing_records", {"transaction_id": OTHER_TX}, "transaction_id_authorization_id"),
    ("reversals", {"transaction_id": OTHER_TX}, "transaction_id_clearing_id"),
    ("reversals", {"transaction_id": OTHER_TX, "clearing_id": None, "authorization_id": AUTH},
     "transaction_id_authorization_id"),
    ("ledger_entries", {"transaction_id": OTHER_TX}, "transaction_id_clearing_id"),
    ("ledger_entries", {"transaction_id": OTHER_TX, "clearing_id": None,
                        "direction": "CREDIT", "reversal_id": REVERSAL},
     "transaction_id_reversal_id"),
    ("refunds", {"card_id": OTHER_CARD}, "card_id_transaction_id"),
])
def test_foreign_keys(db: Connection, name: str, changes: dict[str, object], columns: str) -> None:
    check_rejected(db, name, changes, f"fk_{name}_{columns}", "23503")


def test_required_parent(db: Connection) -> None:
    with pytest.raises(IntegrityError) as error, db.begin_nested():
        insert_copy(db, "refunds", 90, card_id=None, transaction_id=None)
    assert error.value.orig.sqlstate == "23502"
    assert error.value.orig.diag.column_name == "card_id"


def test_duplicate_dispute_reference(db: Connection) -> None:
    check_rejected(db, "disputes", {}, "uq_disputes_dispute_reference", "23505")


def test_referenced_authorization_cannot_be_deleted(db: Connection) -> None:
    table = TABLES["authorizations"]
    with pytest.raises(IntegrityError) as error, db.begin_nested():
        db.execute(table.delete().where(table.c.authorization_id == AUTH))
    assert error.value.orig.sqlstate == "23503"
    assert error.value.orig.diag.constraint_name == "fk_clearing_records_transaction_id_authorization_id"
    assert db.scalar(select(table.c.authorization_id).where(table.c.authorization_id == AUTH)) == AUTH

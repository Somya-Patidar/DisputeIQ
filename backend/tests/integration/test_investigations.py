"""Persistence constraints and actual runtime grants on the isolated test database."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from alembic.util import CommandError
from sqlalchemy import JSON, Connection, func, select, text
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.orm import Session

from app.db.base import Base
from app.db.models import Customer, Investigation
from migrations.database import APP, MIGRATOR, guarded_connection, verify_identity
from migrations.schema import APPROVAL_REVISION, CHECKPOINT_TABLES, check_test_schema
from scripts.generation import load

pytestmark = [pytest.mark.integration, pytest.mark.banking]
TABLE = Investigation.__table__
CUSTOMERS = Customer.__table__
NOW = datetime(2026, 1, 11, tzinfo=UTC)
CUSTOMER = dict(customer_id=UUID(int=1), full_name="Synthetic Customer", created_at=NOW)
INPUT = dict(customer_id=UUID(int=1), employee_id=UUID(int=2), effective_at=NOW,
             created_at=NOW, complaint={"text": "Check this payment"})
COMPLETED = dict(execution_status="completed", completed_at=NOW, outcome={"status": "unresolved"})
FAILED = dict(execution_status="failed", completed_at=NOW, failure_code="test_failure")
LARGE = Decimal("1999999999999.98")


def verify_empty(db: Connection) -> None:
    check_test_schema(db, downgrade=False)
    assert db.exec_driver_sql("SELECT version_num FROM public.alembic_version").scalar_one() == APPROVAL_REVISION
    for table in Base.metadata.tables.values():
        assert db.scalar(select(1).select_from(table).limit(1)) is None


@pytest.fixture
def db() -> Iterator[Connection]:
    with guarded_connection(MIGRATOR, test=True) as conn:
        verify_empty(conn)
        conn.execute(CUSTOMERS.insert(), CUSTOMER)
        yield conn


def test_migrated_schema_matches_defaults() -> None:
    with guarded_connection(MIGRATOR, test=True) as conn:
        verify_empty(conn)
        # The adapter's four tables are versioned by Alembic outside ORM metadata.
        context = MigrationContext.configure(conn, opts={
            "compare_server_default": True,
            "include_name": lambda name, kind, parents: kind != "table" or name not in CHECKPOINT_TABLES,
        })
        assert compare_metadata(context, Base.metadata) == []


def test_reference_and_delete_restriction(db: Connection) -> None:
    with pytest.raises(IntegrityError) as missing, db.begin_nested():
        db.execute(TABLE.insert(), {**INPUT, "customer_id": UUID(int=3)})
    assert missing.value.orig.sqlstate == "23503"
    db.execute(TABLE.insert(), INPUT)
    with pytest.raises(IntegrityError) as linked, db.begin_nested():
        db.execute(CUSTOMERS.delete().where(CUSTOMERS.c.customer_id == INPUT["customer_id"]))
    assert linked.value.orig.sqlstate == "23503"


@pytest.mark.parametrize("changes", [
    {}, FAILED, COMPLETED, {**COMPLETED, "net_deduction": LARGE, "outstanding_excess": LARGE},
    {**COMPLETED, "net_deduction": -LARGE, "outstanding_excess": Decimal("0.00")},
    {**COMPLETED, "net_deduction": Decimal("0.00"), "outstanding_excess": None},
])
def test_valid_records(db: Connection, changes: dict) -> None:
    db.execute(TABLE.insert(), {**INPUT, **changes})
    row = db.execute(select(TABLE)).mappings().one()
    assert row["id"].version == 4
    assert row["execution_status"] == changes.get("execution_status", "running")
    for field in ("net_deduction", "outstanding_excess", "completed_at", "outcome", "failure_code"):
        assert row[field] == changes.get(field)
    assert db.scalar(select(TABLE.c.outcome.is_(None))) == ("outcome" not in changes)


@pytest.mark.parametrize("changes", [
    {"execution_status": "other"}, {"completed_at": NOW}, {"outcome": {}},
    {"net_deduction": 0}, {"outstanding_excess": 0}, {"failure_code": "error"},
    {**COMPLETED, "completed_at": None}, {**COMPLETED, "outcome": None},
    {**COMPLETED, "failure_code": "error"}, {**COMPLETED, "completed_at": NOW - timedelta(seconds=1)},
    {**FAILED, "completed_at": None}, {**FAILED, "failure_code": None},
    {**FAILED, "failure_code": ""}, {**FAILED, "failure_code": " \t\n"},
    {**FAILED, "outcome": {}}, {**FAILED, "net_deduction": 0}, {**FAILED, "outstanding_excess": 0},
    {**COMPLETED, "outstanding_excess": Decimal("-0.01")},
    {"outcome": JSON.NULL}, {**FAILED, "outcome": JSON.NULL},
    *[{"complaint": value} for value in (JSON.NULL, [], "text", 1, False)],
    *[{**COMPLETED, "outcome": value} for value in (JSON.NULL, [], "text", 1, False)],
])
def test_invalid_records(db: Connection, changes: dict) -> None:
    with pytest.raises(IntegrityError) as error, db.begin_nested():
        db.execute(TABLE.insert(), {**INPUT, **changes})
    assert error.value.orig.sqlstate == "23514"
    assert db.scalar(select(func.count()).select_from(TABLE)) == 0


@pytest.mark.parametrize("field", ["net_deduction", "outstanding_excess"])
@pytest.mark.parametrize("amount", ["1.001", "1.230", "NaN", "Infinity", "-Infinity"])
def test_invalid_amount(db: Connection, field: str, amount: str) -> None:
    with pytest.raises(IntegrityError) as error, db.begin_nested():
        db.execute(TABLE.insert(), {**INPUT, **COMPLETED, field: Decimal(amount)})
    assert error.value.orig.sqlstate == "23514"
    assert error.value.orig.diag.constraint_name == "ck_investigations_" + field


def test_loader_preserves_investigation_and_downgrade_refuses_data(db: Connection) -> None:
    db.execute(TABLE.insert(), INPUT)
    before = db.execute(select(TABLE)).one()
    rows = {t.name: [] for t in load.TABLES}
    rows["customers"] = [CUSTOMER]
    assert load.provision(db, rows, test=True, apply=True).startswith("Exact match")
    assert db.execute(select(TABLE)).one() == before
    with pytest.raises(CommandError, match="populated"):
        check_test_schema(db, downgrade=True)


def test_runtime_permissions() -> None:
    with guarded_connection(APP, test=True) as app:
        assert app.scalar(text("SELECT has_table_privilege('public.investigations','SELECT')"))
        assert not app.scalar(text("""
            SELECT has_table_privilege('public.investigations',
                   'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
                OR pg_has_role(current_user, 'disputeiq_migrator', 'MEMBER')
        """))
        for privilege, expected in {
            "INSERT": {"id", "customer_id", "employee_id", "effective_at", "complaint"},
            "UPDATE": {"execution_status", "completed_at", "net_deduction", "outstanding_excess",
                       "outcome", "failure_code"},
        }.items():
            assert set(app.scalars(text("""
                SELECT attname FROM pg_attribute WHERE attrelid = 'public.investigations'::regclass
                AND attnum > 0 AND NOT attisdropped
                AND has_column_privilege(attrelid, attnum, :privilege)
            """), {"privilege": privilege})) == expected

        for statement in (
            "DELETE FROM public.investigations WHERE false",
            "TRUNCATE public.investigations",
            "INSERT INTO public.investigations (execution_status) VALUES ('completed')",
            *(f"UPDATE public.investigations SET {col} = {col} WHERE false" for col in
              ("id", "customer_id", "employee_id", "created_at", "effective_at", "complaint")),
        ):
            with pytest.raises(ProgrammingError) as denied, app.begin_nested():
                app.exec_driver_sql(statement)
            assert denied.value.orig.sqlstate == "42501"


def test_runtime_orm_insert_and_updates() -> None:
    # The two logins cannot share an uncommitted parent. Commit only this unique
    # synthetic customer, roll back all app work and remove exactly our own fixture.
    customer_id = uuid4()
    with guarded_connection(MIGRATOR, test=True) as owner:
        verify_empty(owner)
        owner.execute(CUSTOMERS.insert(), {**CUSTOMER, "customer_id": customer_id})
        owner.commit()
        try:
            with guarded_connection(APP, test=True) as app:
                with Session(app, join_transaction_mode="create_savepoint") as session:
                    for status in ("completed", "failed"):
                        row = Investigation(customer_id=customer_id, employee_id=UUID(int=2),
                                            effective_at=NOW, complaint={"text": "Check payment"})
                        session.add(row)
                        session.flush()
                        assert row.id.version == 4 and row.execution_status == "running"
                        assert row.created_at.tzinfo and row.completed_at is None
                        row.execution_status = status
                        row.completed_at = row.created_at + timedelta(seconds=1)
                        if status == "completed":
                            row.net_deduction = LARGE
                            row.outstanding_excess = Decimal("0.00")
                            row.outcome = {"status": "unresolved"}
                        else:
                            row.failure_code = "test_failure"
                        session.flush()
                        session.refresh(row)
                        assert row.execution_status == status
                        assert row.net_deduction == (LARGE if status == "completed" else None)
                        assert row.failure_code == ("test_failure" if status == "failed" else None)
                    assert app.scalar(select(func.count()).select_from(TABLE)) == 2
        finally:
            verify_identity(owner, MIGRATOR, test=True)
            removed = owner.execute(CUSTOMERS.delete().where(CUSTOMERS.c.customer_id == customer_id))
            assert removed.rowcount == 1
            owner.commit()
    with guarded_connection(MIGRATOR, test=True) as reader:
        verify_empty(reader)

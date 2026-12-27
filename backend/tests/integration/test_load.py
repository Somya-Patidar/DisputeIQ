"""Rollback-only verification of the approved development load on disputeiq_test."""

from collections.abc import Iterator

import pytest
from sqlalchemy import Connection, event, func, select
from sqlalchemy.exc import DBAPIError

from app.db.base import Base
from migrations.database import APP, MIGRATOR, DatabaseGuardError, guarded_connection
from scripts.generation.dataset import generate_dataset
from scripts.generation.load import OPTIONS, TABLES, Rows, development_rows, provision

pytestmark = [pytest.mark.integration, pytest.mark.banking]


@pytest.fixture(scope="module")
def rows() -> Rows:
    return development_rows()


@pytest.fixture
def db() -> Iterator[Connection]:
    with guarded_connection(MIGRATOR, test=True) as connection:
        assert_empty(connection)
        yield connection
    with guarded_connection(APP, test=True) as reader:
        assert_empty(reader)


def assert_empty(db: Connection) -> None:
    for table in Base.metadata.tables.values():
        assert db.scalar(select(func.count()).select_from(table)) == 0


def test_partition_and_replay(db: Connection, rows: Rows) -> None:
    assert provision(db, rows, test=True, apply=False).startswith("Dry run")
    assert_empty(db)
    assert provision(db, rows, test=True, apply=True).startswith("Inserted")

    # Derive the excluded IDs independently, starting with held-out complaints.
    data = generate_dataset(seed=42, **OPTIONS)
    bank = data.banking
    excluded = {data.complaints[k].customer_id for k, case in data.private.items()
                if case.partition == "held_out"}
    assert len(excluded) == 100
    excluded.update(c.card_id for c in bank["cards"] if c.customer_id in excluded)
    excluded.update(t.transaction_id for t in bank["transactions"] if t.card_id in excluded)
    excluded.update(r.refund_id for r in bank["refunds"] if r.card_id in excluded)
    for table in TABLES:
        pk, = table.primary_key.columns
        expected = {getattr(row, pk.key) for row in bank[table.name]
                    if not any(getattr(row, c.key) in excluded for c in table.columns)}
        assert set(db.scalars(select(pk))) == expected

    def reject_write(conn, cursor, statement, parameters, context, executemany):
        assert statement.strip().split()[0].upper() in {"SELECT", "LOCK"}

    event.listen(db, "before_cursor_execute", reject_write)
    assert provision(db, rows, test=True, apply=True).startswith("Exact match")


def test_partial(db: Connection, rows: Rows) -> None:
    db.execute(TABLES[0].insert(), rows[TABLES[0].name][0])
    with pytest.raises(DatabaseGuardError, match="has 1 rows"):
        provision(db, rows, test=True, apply=True)
    assert sum(db.scalar(select(func.count()).select_from(t)) for t in TABLES) == 1


def test_conflict(db: Connection, rows: Rows) -> None:
    altered = [dict(r) for r in rows["customers"]]
    altered[0]["full_name"] = "Another Name"
    for table in TABLES:
        db.execute(table.insert(), altered if table.name == "customers" else rows[table.name])
    with pytest.raises(DatabaseGuardError, match="Conflicting row in customers"):
        provision(db, rows, test=True, apply=True)


def test_late_failure(db: Connection, rows: Rows) -> None:
    def fail_last(conn, cursor, statement, parameters, context, executemany):
        if context.isinsert and context.compiled.statement.table is TABLES[-1]:
            assert conn.scalar(select(func.count()).select_from(TABLES[0])) == 400
            raise RuntimeError("simulated failure")

    event.listen(db, "before_cursor_execute", fail_last)
    with pytest.raises(RuntimeError, match="simulated failure"), db.begin_nested():
        provision(db, rows, test=True, apply=True)
    assert_empty(db)


def test_wrong_database_or_role(db: Connection, rows: Rows) -> None:
    with pytest.raises(DatabaseGuardError, match="Unexpected database"):
        provision(db, rows, test=False, apply=True)
    with guarded_connection(APP, test=True) as reader:
        with pytest.raises(DatabaseGuardError, match="Unexpected database"):
            provision(reader, rows, test=True, apply=True)
    assert_empty(db)


def test_competing_writer(db: Connection, rows: Rows) -> None:
    db.exec_driver_sql("LOCK TABLE public.customers IN ROW EXCLUSIVE MODE")
    with guarded_connection(MIGRATOR, test=True) as other:
        with pytest.raises(DBAPIError) as failure:
            provision(other, rows, test=True, apply=True)
        assert failure.value.orig.sqlstate == "55P03"
    assert_empty(db)

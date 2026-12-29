"""Bulk insert the three families together, always inside an isolated savepoint."""

import os
from datetime import UTC, datetime

import pytest
from sqlalchemy import func, select, text

from app.db.base import Base
from app.db.models import SORTED_BANKING_TABLES
from migrations.schema import APPROVAL_REVISION
from migrations.database import MIGRATOR, guarded_connection
from scripts.generation.dataset import generate_dataset
from scripts.generation.validate import validate

pytestmark = [pytest.mark.integration, pytest.mark.banking]


def test_scaled_dataset_rollback() -> None:
    count = int(os.environ.get("DISPUTEIQ_TEST_CASES_PER_SCENARIO", "2"))
    cutoff = datetime(2026, 1, 10, 12, 30, tzinfo=UTC)
    data = generate_dataset(seed=42, reference_time=cutoff, cases_per_scenario=count)
    validate(data, reference_time=cutoff, cases_per_scenario=count)
    counts = {table.name: select(func.count()).select_from(table) for table in Base.metadata.tables.values()}
    with guarded_connection(MIGRATOR, test=True) as connection:
        assert connection.scalars(text("SELECT version_num FROM public.alembic_version")).all() == [
            APPROVAL_REVISION
        ]
        assert all(connection.scalar(q) == 0 for q in counts.values())
        savepoint = connection.begin_nested()
        try:
            for table in SORTED_BANKING_TABLES:
                rows = data.banking[table.name]
                values = [{c.key: getattr(row, c.key) for c in table.columns} for row in rows]
                connection.execute(table.insert(), values)
                assert connection.scalar(counts[table.name]) == len(rows)
        finally:
            savepoint.rollback()
        assert all(connection.scalar(q) == 0 for q in counts.values())

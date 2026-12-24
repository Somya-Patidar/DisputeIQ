from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.db.models import LedgerEntry
from migrations.database import MIGRATOR, guarded_connection
from scripts.generation.duplicates import generate_group

pytestmark = [pytest.mark.integration, pytest.mark.banking]


def test_generated_rows_round_trip_in_savepoint() -> None:
    data = generate_group(seed=42, reference_time=datetime(2026, 1, 10, 12, 30, tzinfo=UTC))
    with guarded_connection(MIGRATOR, test=True) as connection:
        revision = connection.scalars(text("SELECT version_num FROM public.alembic_version"))
        assert revision.all() == ["716314628ebb"]
        count = select(func.count()).select_from(LedgerEntry)
        assert connection.scalar(count) == 0

        # Bind to the already verified transaction. Closing the session rolls back
        # its savepoint. The outer connection also closes without a commit.
        with Session(connection, join_transaction_mode="create_savepoint") as session:
            for bank in data.banking.values():
                # The models have no relationship writers. Flush parents first.
                for row in (
                    bank.customer, bank.card, bank.merchant, *bank.attempts,
                    *bank.authorizations, *bank.clearings, *bank.entries,
                ):
                    session.add(row)
                    session.flush()
            assert session.scalar(count) == 5
            unit = next(iter(data.receipts.values()))[0].amount
            total = session.scalar(select(func.sum(LedgerEntry.amount)))
            assert isinstance(total, Decimal) and total == 5 * unit
        assert connection.scalar(count) == 0

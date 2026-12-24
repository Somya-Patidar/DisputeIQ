from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.db.base import Base
from app.db.models import LedgerEntry
from migrations.database import MIGRATOR, guarded_connection
from scripts.generation.duplicates import generate_group

pytestmark = [pytest.mark.integration, pytest.mark.banking]


def test_generated_rows_round_trip_in_savepoint() -> None:
    data = generate_group(seed=42, reference_time=datetime(2026, 1, 10, 12, 30, tzinfo=UTC))
    with guarded_connection(MIGRATOR, test=True) as connection:
        revision = connection.scalars(text("SELECT version_num FROM public.alembic_version"))
        assert revision.all() == ["716314628ebb"]
        counts = {
            name: select(func.count()).select_from(table)
            for name, table in Base.metadata.tables.items()
        }
        for query in counts.values():
            assert connection.scalar(query) == 0

        # Bind to the already verified transaction. Closing the session rolls back
        # its savepoint. The outer connection also closes without a commit.
        with Session(connection, join_transaction_mode="create_savepoint") as session:
            for bank in data.banking.values():
                # The models have no relationship writers. Flush parents first.
                for row in (
                    bank.customer, bank.card, bank.merchant, *bank.attempts,
                    *bank.authorizations, *bank.clearings, *bank.reversals,
                    *bank.refunds, *bank.disputes, *bank.entries,
                ):
                    session.add(row)
                    session.flush()
            assert {name: session.scalar(query) for name, query in counts.items()} == {
                "customers": 8, "cards": 8, "merchants": 8, "transactions": 12,
                "authorizations": 12, "clearing_records": 15, "ledger_entries": 17,
                "refunds": 1, "reversals": 1, "disputes": 1,
            }
            unit = next(iter(data.banking.values())).attempts[0].amount
            totals = session.execute(text("""
                SELECT sum(amount) FILTER (WHERE direction = 'DEBIT'),
                       sum(amount) FILTER (WHERE reversal_id IS NOT NULL AND direction = 'CREDIT'),
                       sum(amount) FILTER (WHERE refund_id IS NOT NULL AND direction = 'CREDIT')
                FROM ledger_entries
            """)).one()
            assert all(isinstance(value, Decimal) for value in totals)
            assert totals == (15 * unit, unit, unit)

            original = [
                e.entry_id for key, bank in data.banking.items()
                if data.answers[key].scenario in ("S1", "S2", "S3") for e in bank.entries
            ]
            assert len(original) == 5
            assert session.scalar(select(func.sum(LedgerEntry.amount)).where(
                LedgerEntry.entry_id.in_(original)
            )) == 5 * unit
        for query in counts.values():
            assert connection.scalar(query) == 0

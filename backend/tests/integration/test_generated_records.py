from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.db.base import Base
from app.db.models import BANKING_TABLES, LedgerEntry
from migrations.schema import APPROVAL_REVISION
from migrations.database import MIGRATOR, guarded_connection
from scripts.generation import duplicates, failed_payments, refunds
from scripts.generation.common import BankingRecords

pytestmark = [pytest.mark.integration, pytest.mark.banking]


def insert_case(session: Session, bank: BankingRecords) -> None:
    # The models have no relationship writers. Flush parents first.
    for row in (
        bank.customer, bank.card, bank.merchant, *bank.attempts,
        *bank.authorizations, *bank.clearings, *bank.reversals,
        *bank.refunds, *bank.disputes, *bank.entries,
    ):
        session.add(row)
        session.flush()


def test_generated_rows_round_trip_in_savepoint() -> None:
    cutoff = datetime(2026, 1, 10, 12, 30, tzinfo=UTC)
    data = duplicates.generate_group(seed=42, reference_time=cutoff)
    failed = failed_payments.generate_group(seed=42, reference_time=cutoff)
    returns = refunds.generate_group(seed=42, reference_time=cutoff)
    with guarded_connection(MIGRATOR, test=True) as connection:
        revision = connection.scalars(text("SELECT version_num FROM public.alembic_version"))
        assert revision.all() == [APPROVAL_REVISION]
        all_counts = {
            name: select(func.count()).select_from(table)
            for name, table in Base.metadata.tables.items()
        }
        for query in all_counts.values():
            assert connection.scalar(query) == 0

        counts = {name: all_counts[name] for name in BANKING_TABLES}

        # Bind to the already verified transaction. Closing the session rolls back
        # its savepoint. The outer connection also closes without a commit.
        with Session(connection, join_transaction_mode="create_savepoint") as session:
            for bank in data.banking.values():
                insert_case(session, bank)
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

            # All three families coexist in the same savepoint, including shared tables.
            for bank in failed.banking.values():
                insert_case(session, bank)
            assert {name: session.scalar(query) for name, query in counts.items()} == {
                "customers": 16, "cards": 16, "merchants": 16, "transactions": 21,
                "authorizations": 21, "clearing_records": 22, "ledger_entries": 25,
                "refunds": 1, "reversals": 4, "disputes": 1,
            }
            for key, bank in failed.banking.items():
                scenario = failed.answers[key].scenario
                amount = bank.attempts[0].amount
                gross, restored = session.execute(text("""
                    SELECT coalesce(sum(e.amount) FILTER (WHERE e.direction = 'DEBIT'), 0),
                           coalesce(sum(e.amount) FILTER (WHERE e.direction = 'CREDIT'), 0)
                    FROM transactions t
                    LEFT JOIN ledger_entries e ON e.transaction_id = t.transaction_id
                    WHERE t.card_id = :card
                """), {"card": bank.card.card_id}).one()
                attempts_posted = 0 if scenario in ("F1", "F2") else 2 if scenario == "F8" else 1
                assert gross == attempts_posted * amount
                assert restored == (amount if scenario == "F4" else 0)

            for bank in returns.banking.values():
                insert_case(session, bank)
            assert {name: session.scalar(query) for name, query in counts.items()} == {
                "customers": 25, "cards": 25, "merchants": 25, "transactions": 30,
                "authorizations": 30, "clearing_records": 31, "ledger_entries": 39,
                "refunds": 8, "reversals": 5, "disputes": 1,
            }
            for key, bank in returns.banking.items():
                purchase, = bank.attempts
                answer = returns.answers[key]
                # Read each posting once and follow the refund for purchase identity.
                totals = session.execute(text("""
                    SELECT coalesce(sum(e.amount) FILTER (WHERE e.direction = 'DEBIT'), 0),
                           coalesce(sum(e.amount) FILTER (WHERE e.reversal_id IS NOT NULL), 0),
                           coalesce(sum(e.amount) FILTER (WHERE r.transaction_id = :tx), 0),
                           coalesce(sum(e.amount) FILTER (WHERE r.transaction_id IS NULL
                               AND r.refund_id IS NOT NULL), 0)
                    FROM ledger_entries e LEFT JOIN refunds r ON r.refund_id = e.refund_id
                    WHERE e.transaction_id = :tx OR r.card_id = :card
                """), {"tx": purchase.transaction_id, "card": purchase.card_id}).one()
                assert totals == (
                    purchase.amount, answer.reversal_credit,
                    answer.refund_credit - answer.unmatched, answer.unmatched,
                )
        for query in all_counts.values():
            assert connection.scalar(query) == 0

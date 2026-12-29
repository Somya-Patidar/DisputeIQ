"""Read-only dispatch against isolated, rollback-only banking records."""

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from sqlalchemy import Connection, event, select, text
from sqlalchemy.orm import Session

from app.agent.tools import BankingTools
from app.banking.disputes import get_existing_disputes
from app.banking.evidence import get_payment_evidence
from app.banking.search import TransactionSearch, search_transactions
from app.db.base import Base
from app.db.models import Merchant, Transaction
from app.investigations.contracts import Complaint, InvestigationContext, InvestigationInput, Receipt
from migrations.schema import APPROVAL_REVISION
from migrations.database import APP, MIGRATOR, guarded_connection
from scripts.generation.common import BankingRecords
from scripts.generation.duplicates import generate_group

pytestmark = [pytest.mark.integration, pytest.mark.banking]
CUTOFF = datetime(2026, 1, 10, 12, 30, tzinfo=UTC)
CLUES = {"amount": "244.33"}
REF = {"transaction_ref": "txn_1"}


def context(bank: BankingRecords) -> InvestigationContext:
    return InvestigationContext(
        customer_id=bank.customer.customer_id, employee_id=UUID(int=1), effective_at=CUTOFF,
    )


def investigation(bank: BankingRecords, scope: InvestigationContext | None = None) -> InvestigationInput:
    scope = scope or context(bank)
    tx = bank.attempts[0]
    receipt = Receipt(
        merchant_name=bank.merchant.merchant_name, order_reference=tx.merchant_order_reference,
        amount=tx.amount, currency="INR", issued_at=scope.effective_at,
    )
    return InvestigationInput(
        context=scope, complaint=Complaint(text="Duplicate debit", receipts=(receipt,)),
    )


@pytest.fixture(scope="module")
def records() -> Iterator[tuple[Connection, dict[str, BankingRecords]]]:
    group = generate_group(seed=42, reference_time=CUTOFF)
    cases = {group.answers[k].scenario: bank for k, bank in group.banking.items()}
    with guarded_connection(MIGRATOR, test=True) as db:
        assert db.scalars(text("SELECT version_num FROM public.alembic_version")).all() == [
            APPROVAL_REVISION
        ]
        for table in Base.metadata.tables.values():
            assert db.scalar(select(1).select_from(table).limit(1)) is None
        with Session(db, join_transaction_mode="create_savepoint") as session:
            for bank in cases.values():
                for row in (
                    bank.customer, bank.card, bank.merchant, *bank.attempts,
                    *bank.authorizations, *bank.clearings, *bank.reversals,
                    *bank.refunds, *bank.disputes, *bank.entries,
                ):
                    session.add(row)
                    session.flush()

            # Same card, amount and search substring, but a different full merchant name.
            bank = cases["S3"]
            session.add(Merchant(merchant_id=UUID(int=10), country_code="IN",
                                 merchant_name=bank.merchant.merchant_name + " Annex"))
            session.flush()
            session.add(Transaction(
                transaction_id=UUID(int=11), merchant_id=UUID(int=10), card_id=bank.card.card_id,
                amount=bank.attempts[0].amount, currency="INR", channel="POS",
                processing_status="APPROVED", initiated_at=CUTOFF,
            ))
            session.flush()

            def require_select(conn, cursor, statement, parameters, context, executemany):
                assert statement.lstrip().startswith("SELECT")

            event.listen(db, "before_cursor_execute", require_select)
            try:
                yield db, cases
            finally:
                event.remove(db, "before_cursor_execute", require_select)
    with guarded_connection(APP, test=True) as reader:
        for table in Base.metadata.tables.values():
            assert reader.scalar(select(1).select_from(table).limit(1)) is None


@pytest.mark.parametrize("scenario,source", [("S4", "reversal"), ("S5", "refund")])
def test_payment_observations(
    records: tuple[Connection, dict[str, BankingRecords]], scenario: str, source: str,
) -> None:
    db, cases = records
    bank = cases[scenario]
    tools = BankingTools(investigation(bank))
    search = tools.dispatch(db, "search_transactions", CLUES)
    assert len(search["candidates"]) == 1 and not search["has_more"]
    view = tools.dispatch(db, "get_payment_evidence", REF)
    assert view == {
        "processing_status": "APPROVED", "currency": "INR",
        "authorizations": [{"status": "CAPTURED", "amount": "244.33"}],
        "clearing_count": 2, "clearings": [{"status": "ACCEPTED", "amount": "244.33"}] * 2,
        "reversals": [{"amount": "244.33", "status": "COMPLETED"}] if scenario == "S4" else [],
        "refunds": [{"amount": "244.33", "status": "POSTED"}] if scenario == "S5" else [],
        "posted_debits": ["244.33", "244.33"],
        "posted_credits": [{"source": source, "amount": "244.33"}],
    }
    assert tools.dispatch(db, "get_existing_disputes", REF) == {"disputes": []}
    tx = bank.attempts[0]
    assert tools.payments["txn_1"] == get_payment_evidence(db, context(bank), tx.transaction_id)
    public = json.dumps([search, view])
    for value in (tx.transaction_id, tx.card_id, tx.merchant_id, bank.customer.customer_id,
                  tx.merchant_order_reference):
        assert str(value) not in public


def test_dispute_and_customer_isolation(
    records: tuple[Connection, dict[str, BankingRecords]],
) -> None:
    db, cases = records
    bank = cases["S8"]
    owner = BankingTools(investigation(bank))
    other = BankingTools(investigation(cases["S3"]))
    assert len(owner.dispatch(db, "search_transactions", CLUES)["candidates"]) == 1
    assert other.dispatch(db, "get_payment_evidence", REF) == {"error": "unknown_transaction_ref"}
    assert len(other.dispatch(db, "search_transactions", CLUES)["candidates"]) == 2
    assert other.dispatch(db, "get_existing_disputes", REF) == {"disputes": []}
    tx = bank.attempts[0]
    order = {"merchant_order_reference": tx.merchant_order_reference}
    assert other.dispatch(db, "search_transactions", order) == {"error": "receipt_conflict"}
    # A receipt from the first customer cannot authorize reads under the second.
    borrowed = BankingTools(investigation(bank, context(cases["S3"])))
    assert borrowed.dispatch(db, "search_transactions", order) == {
        "candidates": [], "has_more": False,
    }
    assert owner.dispatch(db, "get_existing_disputes", REF) == {"disputes": [{
        "category": "DUPLICATE", "status": "UNDER_REVIEW", "disputed_amount": "244.33",
        "opened_at": bank.disputes[0].opened_at.isoformat().replace("+00:00", "Z"),
        "closed_at": None, "due_at": None,
    }]}
    assert owner.disputes["txn_1"] == get_existing_disputes(db, context(bank), tx.transaction_id)
    earlier = context(bank).model_copy(update={"effective_at": tx.initiated_at - timedelta(seconds=1)})
    assert BankingTools(investigation(bank, earlier)).dispatch(db, "search_transactions", CLUES) == {
        "candidates": [], "has_more": False,
    }


@pytest.mark.parametrize("name", ["get_payment_evidence", "get_existing_disputes"])
def test_sql_rechecks_ownership_even_for_misbound_reference(
    records: tuple[Connection, dict[str, BankingRecords]], name: str,
) -> None:
    db, cases = records
    tools = BankingTools(investigation(cases["S3"]))
    tools.dispatch(db, "search_transactions", CLUES)
    tools._transactions["txn_1"] = cases["S8"].attempts[0].transaction_id
    assert tools.dispatch(db, name, REF) == {"error": "payment_unavailable"}
    assert not tools.payments and not tools.disputes


def test_same_amount_and_similar_merchant(
    records: tuple[Connection, dict[str, BankingRecords]],
) -> None:
    db, cases = records
    bank = cases["S3"]
    name = bank.merchant.merchant_name
    general = search_transactions(db, context(bank), TransactionSearch(merchant_name=name, **CLUES))
    assert len(general.candidates) == 3 and general.candidates[0].merchant_name == name + " Annex"

    tools = BankingTools(investigation(bank))
    result = tools.dispatch(db, "search_transactions", CLUES)
    assert tools.dispatch(db, "search_transactions", {"merchant_name": name.lower()}) == result
    assert not result["has_more"]
    assert [c["merchant_name"] for c in result["candidates"]] == [name, name]
    assert tools._transactions == {
        "txn_1": bank.attempts[1].transaction_id, "txn_2": bank.attempts[0].transaction_id,
    }
    narrow = tools.dispatch(db, "search_transactions", {
        "merchant_order_reference": bank.attempts[0].merchant_order_reference,
    })
    assert narrow == {"candidates": [result["candidates"][1]], "has_more": False}

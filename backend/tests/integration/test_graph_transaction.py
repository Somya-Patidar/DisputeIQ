"""Verify the graph's actual transaction boundary on the empty isolated database."""

from datetime import UTC, datetime
from unittest.mock import patch
from uuid import UUID

import pytest
from google.genai import interactions
from sqlalchemy import Connection, event

from app.agent.graph import run_investigation
from app.investigations.contracts import Complaint, InvestigationContext, InvestigationInput, Receipt
from migrations.database import APP, guarded_connection, verify_identity

pytestmark = [pytest.mark.integration, pytest.mark.banking]


def test_read_only_graph_transaction() -> None:
    cutoff = datetime(2026, 1, 10, 12, 30, tzinfo=UTC)
    case = InvestigationInput(
        context=InvestigationContext(customer_id=UUID(int=1), employee_id=UUID(int=2),
                                     effective_at=cutoff),
        complaint=Complaint(text="Check purchase", receipts=(Receipt(
            merchant_name="Test Shop", amount="12.00", currency="INR",
            order_reference="test", issued_at=cutoff,
        ),)),
    )
    with guarded_connection(APP, test=True) as db:
        engine = db.engine

    events = []

    @event.listens_for(engine, "begin")
    def check_transaction(connection: Connection) -> None:
        verify_identity(connection, APP, test=True)
        assert connection.exec_driver_sql("SHOW transaction_read_only").scalar_one() == "on"
        assert connection.exec_driver_sql("SHOW transaction_isolation").scalar_one() == "repeatable read"
        events.append("begin")

    event.listen(engine, "rollback", lambda conn: events.append("rollback"))
    event.listen(engine, "checkin", lambda conn, record: events.append("released"))

    def plan(prompt: str) -> tuple[interactions.FunctionCallStep, ...]:
        assert not events
        return (interactions.FunctionCallStep(
            id="one", name="search_transactions", arguments={"amount": "12.00"},
        ),)

    try:
        with patch("app.agent.graph.Gemini.send", side_effect=plan):
            outcome = run_investigation(case, engine)
        assert outcome.fallback_reason == "no_match"
        assert events == ["begin", "rollback", "released"]
    finally:
        engine.dispose()

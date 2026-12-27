"""Real PostgreSQL graph reads over rollback-only, connection-local fixtures."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from random import Random
from unittest.mock import Mock, patch
from uuid import UUID

import httpx2
import pytest
from google import genai
from google.genai import types
from sqlalchemy import Connection, event, select

from app.agent.graph import run_investigation
from app.config import LLMSettings
from app.db.base import Base
from app.db.models import Dispute, Transaction
from app.investigations.contracts import Complaint, InvestigationContext, InvestigationInput, Receipt
from migrations.database import APP, MIGRATOR, guarded_connection, verify_identity
from scripts.generation.common import BankingRecords, _attempt, _masters, _post, _reverse

pytestmark = [pytest.mark.integration, pytest.mark.banking]
CUTOFF = datetime(2026, 1, 10, 12, 30, tzinfo=UTC)
START = CUTOFF - timedelta(days=1)
PRICE = Decimal("31.47")


def _records(ambiguous: bool) -> tuple[BankingRecords, BankingRecords]:
    rng = Random(90)
    owner, other = (_masters(rng, "Test Bakery", START) for _ in range(2))
    for bank in (owner, other):
        auth = _attempt(rng, bank, PRICE, "order", START, captured=True)
        _post(rng, bank, auth, START + timedelta(minutes=1))
    _post(rng, owner, owner.authorizations[0], START + timedelta(minutes=2))
    _reverse(rng, owner, START + timedelta(minutes=3))
    other.disputes.append(Dispute(
        transaction_id=other.attempts[0].transaction_id, dispute_reference="other",
        category="DUPLICATE", disputed_amount=PRICE, status="OPEN", opened_at=CUTOFF,
    ))
    if ambiguous:
        second = _attempt(rng, owner, PRICE, "order", START, captured=True)
        _post(rng, owner, second, START + timedelta(minutes=1))
    return owner, other


def _empty(db: Connection) -> None:
    for table in Base.metadata.tables.values():
        assert db.scalar(select(1).select_from(table).limit(1)) is None


@pytest.mark.parametrize("ambiguous", [False, True], ids=["corrected", "ambiguous"])
def test_populated_graph(ambiguous: bool) -> None:
    owner, other = _records(ambiguous)
    case = InvestigationInput(
        context=InvestigationContext(customer_id=owner.customer.customer_id,
                                     employee_id=UUID(int=1), effective_at=CUTOFF),
        complaint=Complaint(text="Charged twice", receipts=(Receipt(
            merchant_name="Test Bakery", order_reference="order", amount=PRICE,
            currency="INR", issued_at=CUTOFF,
        ),)),
    )
    with guarded_connection(MIGRATOR, test=True) as db:
        engine = db.engine
    lifecycle: list[str] = []
    reads: list[tuple[str, int]] = []

    @event.listens_for(engine, "begin")
    def seed(conn: Connection) -> None:
        # Before the first query, allow only fixture setup to write on this test connection.
        assert conn.exec_driver_sql("SHOW transaction_read_only").scalar_one() == "on"
        conn.exec_driver_sql("SET TRANSACTION READ WRITE")
        verify_identity(conn, MIGRATOR, test=True)
        revision = conn.exec_driver_sql("SELECT version_num FROM public.alembic_version")
        assert revision.scalar_one() == "716314628ebb"
        _empty(conn)
        conn.exec_driver_sql("SAVEPOINT fixtures")
        for bank in (owner, other):
            for row in (bank.customer, bank.card, bank.merchant, *bank.attempts,
                        *bank.authorizations, *bank.clearings, *bank.reversals,
                        *bank.entries, *bank.disputes):
                table = row.__table__
                conn.execute(table.insert(), {c.name: getattr(row, c.name) for c in table.c
                                              if getattr(row, c.name) is not None})
        conn.exec_driver_sql("SET TRANSACTION READ ONLY")
        assert conn.exec_driver_sql("SHOW transaction_read_only").scalar_one() == "on"
        assert conn.exec_driver_sql("SHOW transaction_isolation").scalar_one() == "repeatable read"
        visible = conn.scalars(select(Transaction.transaction_id)).all()
        assert set(visible) == {tx.transaction_id for tx in owner.attempts + other.attempts}
        assert conn.scalars(select(Dispute.transaction_id)).all() == [other.attempts[0].transaction_id]
        lifecycle.append("reading")

    @event.listens_for(engine, "after_cursor_execute")
    def observe(conn, cursor, statement, parameters, context, many) -> None:
        if lifecycle == ["checkout", "reading"]:
            assert statement.lstrip().startswith("SELECT")
            assert owner.customer.customer_id in parameters.values()
            if reads:
                assert owner.attempts[0].transaction_id in parameters.values()
            reads.append((statement, cursor.rowcount))

    @event.listens_for(engine, "commit")
    def discard(conn: Connection) -> None:
        # A successful graph transaction would otherwise commit the test rows.
        lifecycle.append("discard")
        conn.exec_driver_sql("ROLLBACK TO SAVEPOINT fixtures")
        _empty(conn)

    event.listen(engine, "rollback", lambda conn: lifecycle.append("rollback"))
    event.listen(engine, "checkout", lambda *args: lifecycle.append("checkout"))
    event.listen(engine, "checkin", lambda *args: lifecycle.append("released"))

    def plan(request: httpx2.Request) -> httpx2.Response:
        assert not lifecycle
        return httpx2.Response(200, json={"status": "requires_action", "steps": [{
            "type": "function_call", "name": "search_transactions", "id": "search",
            "arguments": {"amount": "31.47"},
        }]})

    transport = Mock(side_effect=plan)
    client = genai.Client

    def offline(*, http_options: types.HttpOptions, **kwargs: object) -> genai.Client:
        http_options.client_args = {**(http_options.client_args or {}),
                                    "transport": httpx2.MockTransport(transport)}
        return client(http_options=http_options, **kwargs)

    settings = LLMSettings(_env_file=None, gemini_api_key="dummy")
    try:
        with (patch("app.llm.gemini.LLMSettings", return_value=settings),
              patch("app.llm.gemini.genai.Client", side_effect=offline)):
            out = run_investigation(case, engine)
        transport.assert_called_once()
        assert lifecycle == ["checkout", "reading", "rollback" if ambiguous else "discard", "released"]
        m = out.metrics
        assert (m.logical_calls, m.api_attempts, m.refinements) == (1, 1, 0)
        assert out.result.status == "unresolved"
        assert reads[0][1] == (2 if ambiguous else 1)
        if ambiguous:
            assert len(reads) == m.tool_executions == 1
            assert out.fallback_reason == "clarification_required"
            assert out.reconciliation is None
            assert out.result.net_deduction is out.result.outstanding_excess is None
            return
        assert m.tool_executions == 3
        assert len(reads) == 8  # Discovery, six payment queries and the dispute lookup.
        assert "LEFT OUTER JOIN disputes" in reads[-1][0] and reads[-1][1] == 1
        assert out.termination_reason == "determined" and out.fallback_reason is None
        finding = out.reconciliation
        assert finding is not None and finding.reasons == ("duplicate_reversed",)
        assert finding.transaction_id == owner.attempts[0].transaction_id
        assert len(finding.entry_ids) == len(set(finding.entry_ids)) == 3
        assert finding.entry_ids == tuple(sorted(e.entry_id for e in owner.entries))
        assert finding.reversal_ids == (owner.reversals[0].reversal_id,)
        assert finding.gross_posted_debits == Decimal("62.94")
        assert finding.posted_reversal_credits == Decimal("31.47")
        assert finding.posted_refund_credits == Decimal("0.00")
        assert out.result.net_deduction == Decimal("31.47")
        assert out.result.outstanding_excess == Decimal("0.00")
    finally:
        engine.dispose()
        with guarded_connection(APP, test=True) as reader:
            _empty(reader)

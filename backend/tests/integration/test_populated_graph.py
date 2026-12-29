"""Real PostgreSQL graph reads over rollback-only, connection-local fixtures."""

import json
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

from app.agent.graph import InvestigationOutcome, run_investigation
from app.config import LLMSettings
from app.db.base import Base
from app.db.models import Customer, Dispute, Investigation, Transaction
from app.investigations.contracts import Complaint, InvestigationContext, InvestigationInput, Receipt
from app.investigations.persistence import deserialize_outcome, resolve_citation, serialize_outcome
from migrations.schema import APPROVAL_REVISION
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
        second = _attempt(rng, owner, PRICE, "different-order", START, captured=True)
        _post(rng, owner, second, START + timedelta(minutes=1))
    return owner, other


def _empty(db: Connection) -> None:
    for table in Base.metadata.tables.values():
        assert db.scalar(select(1).select_from(table).limit(1)) is None


def _round_trip(case: InvestigationInput, out: InvestigationOutcome) -> InvestigationOutcome:
    # The graph's connection and fixtures are gone. Use a new rollback-only transaction.
    with guarded_connection(MIGRATOR, test=True) as db:
        assert db.exec_driver_sql("SELECT version_num FROM public.alembic_version").scalar_one() == APPROVAL_REVISION
        _empty(db)
        db.execute(Customer.__table__.insert().values(
            customer_id=case.context.customer_id, full_name="Synthetic Customer", created_at=START,
        ))
        table = Investigation.__table__
        key = db.scalar(table.insert().values(
            **case.context.model_dump(), complaint=case.complaint.model_dump(mode="json"),
            execution_status="completed", created_at=CUTOFF, completed_at=CUTOFF,
            net_deduction=out.result.net_deduction, outstanding_excess=out.result.outstanding_excess,
            outcome=serialize_outcome(out),
        ).returning(table.c.id))
        stored = db.execute(select(table.c.outcome).where(table.c.id == key)).scalar_one()
    assert isinstance(stored, dict)
    restored = deserialize_outcome(stored)
    assert restored == out
    return restored


@pytest.mark.parametrize("mode", ["corrected", "ambiguous", "indeterminate", "timeout", "quota", "refused", "retry"])
def test_populated_graph(mode: str) -> None:
    ambiguous = mode == "ambiguous"
    owner, other = _records(ambiguous)
    if mode == "indeterminate":
        owner.attempts[0].processing_status = "UNKNOWN"
        owner.disputes.append(Dispute(
            dispute_id=UUID(int=17), transaction_id=owner.attempts[0].transaction_id,
            dispute_reference="owned", category="DUPLICATE", disputed_amount=PRICE,
            status="OPEN", opened_at=CUTOFF,
        ))
    case = InvestigationInput(
        context=InvestigationContext(customer_id=owner.customer.customer_id,
                                     employee_id=UUID(int=1), effective_at=CUTOFF),
        complaint=Complaint(text="I was charged twice and the extra debit is still outstanding.", receipts=(Receipt(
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
        assert revision.scalar_one() == APPROVAL_REVISION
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
        disputes = conn.scalars(select(Dispute.transaction_id)).all()
        assert sorted(disputes) == sorted(d.transaction_id for d in owner.disputes + other.disputes)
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

    usage = {"total_input_tokens": 18, "total_output_tokens": 7, "total_tokens": 25}

    def provider(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        if "response_format" in body:
            assert not ambiguous and lifecycle[-1] == "released"
            assert "tools" not in body and isinstance(body["input"], str)
            if mode == "quota":
                return httpx2.Response(429, json={"error": {"code": 429}})
            if mode == "timeout":
                raise httpx2.ReadTimeout("offline timeout")
            if mode == "refused":
                return httpx2.Response(200, json={"status": "failed", "usage": usage,
                                                  "errors": [{"code": "safety", "message": "blocked"}]})
            if mode == "retry" and transport.call_count == 2:
                return httpx2.Response(503, json={"error": {"code": 503}})
            data = json.loads(body["input"].split("\n", 1)[1])
            refs = {f["kind"]: f["ref"] for f in data["facts"]}
            assert "Test Bakery" not in body["input"]
            assert str(owner.customer.customer_id) not in body["input"]
            answer = {
                "claims": [
                    {"topic": "charged_twice", "verdict": "supported",
                     "evidence": [refs["debits"], refs["receipt"]]},
                    {"topic": "excess_remains", "verdict": "contradicted",
                     "evidence": [refs["balance"], refs["reversal"]]},
                ],
                "findings": [refs[k] for k in ("debits", "reversal", "balance")],
                "concerns": [],
            }
            return httpx2.Response(200, json={"status": "completed", "usage": usage, "steps": [{
                "type": "model_output", "content": [{"type": "text", "text": json.dumps(answer)}],
            }]})
        assert not lifecycle
        return httpx2.Response(200, json={"status": "requires_action", "usage": usage, "steps": [{
            "type": "function_call", "name": "search_transactions", "id": "search",
            "arguments": {"amount": "31.47"},
        }]})

    transport = Mock(side_effect=provider)
    client = genai.Client

    def offline(*, http_options: types.HttpOptions, **kwargs: object) -> genai.Client:
        http_options.client_args = {**(http_options.client_args or {}),
                                    "transport": httpx2.MockTransport(transport)}
        return client(http_options=http_options, **kwargs)

    settings = LLMSettings(_env_file=None, gemini_api_key="dummy", llm_max_retries=1)
    try:
        with (patch("app.llm.gemini.sleep"),
              patch("app.llm.gemini.LLMSettings", return_value=settings),
              patch("app.llm.gemini.genai.Client", side_effect=offline)):
            out = run_investigation(case, engine)
        calls = 1 if ambiguous or mode == "indeterminate" else 2
        attempts = calls + int(mode in ("timeout", "retry"))
        assert transport.call_count == attempts
        assert lifecycle == ["checkout", "reading", "rollback" if ambiguous else "discard", "released"]
        m = out.metrics
        assert (m.logical_calls, m.api_attempts, m.refinements) == (calls, attempts, 0)
        reports = 1 if mode in ("timeout", "quota", "ambiguous", "indeterminate") else 2
        assert (m.input_tokens, m.output_tokens, m.total_tokens) == (18 * reports, 7 * reports, 25 * reports)
        assert m.usage_complete == (reports == attempts)
        assert out.result.status == "unresolved"
        assert reads[0][1] == (2 if ambiguous else 1)
        restored = _round_trip(case, out)
        if ambiguous:
            assert restored.provenance is None
            assert out.explanation.assessment is None
            assert len(reads) == m.tool_executions == 1
            assert out.fallback_reason == "clarification_required"
            assert out.reconciliation is None
            assert out.result.net_deduction is out.result.outstanding_excess is None
            return
        assert m.tool_executions == 3
        if mode == "indeterminate":
            assert restored.termination_reason == "indeterminate"
            assert restored.explanation.assessment is None
            dispute = next(f for f in restored.explanation.facts if f.kind == "dispute")
            assert resolve_citation(restored, dispute.ref).dispute_ids == (UUID(int=17),)
            return
        if mode in ("timeout", "quota", "refused"):
            assert out.explanation.source == "fallback" and out.explanation.assessment is None
            assert out.explanation.failure == "generation_failed"
        else:
            assert out.explanation.source == "assessment"
            assert [c.verdict for c in out.explanation.assessment.claims] == ["supported", "contradicted"]
            assert out.explanation.text.index("2 posted debits") < out.explanation.text.index("The receipt")
        for line in ("The calculation includes 2 posted debits totaling INR 62.94.",
                     "Posted reversal credits total INR 31.47.",
                     "The net deduction is INR 31.47. The outstanding excess is INR 0.00.",
                     "No dispute record was visible", "complaint remains unresolved"):
            assert line in out.explanation.text
        assert len(reads) == 8  # Discovery, six payment queries and the dispute lookup.
        assert "LEFT OUTER JOIN disputes" in reads[-1][0] and reads[-1][1] == 1
        assert out.termination_reason == "determined" and out.fallback_reason is None
        finding = out.reconciliation
        assert finding is not None and finding.reasons == ("duplicate_reversed",)
        assert finding.transaction_id == owner.attempts[0].transaction_id
        assert len(finding.entry_ids) == len(set(finding.entry_ids)) == 3
        assert finding.entry_ids == tuple(sorted(e.entry_id for e in owner.entries))
        assert finding.reversal_ids == (owner.reversals[0].reversal_id,)
        for fact in restored.explanation.facts:
            source = resolve_citation(restored, fact.ref)
            assert source.transaction_id == owner.attempts[0].transaction_id
            assert source.dispute_ids == ()
            if fact.kind == "reversal":
                assert source.posting_ids == tuple(e.entry_id for e in owner.entries if e.reversal_id)
            if fact.kind == "balance":
                assert source.posting_ids == finding.entry_ids
        assert finding.gross_posted_debits == Decimal("62.94")
        assert finding.posted_reversal_credits == Decimal("31.47")
        assert finding.posted_refund_credits == Decimal("0.00")
        assert out.result.net_deduction == Decimal("31.47")
        assert out.result.outstanding_excess == Decimal("0.00")
    finally:
        engine.dispose()
        with guarded_connection(APP, test=True) as reader:
            _empty(reader)

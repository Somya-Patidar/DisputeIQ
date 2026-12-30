"""Offline backend acceptance. Only the guarded isolated DB may receive committed fixtures."""

import json
import os
import re
from dataclasses import asdict, replace
from decimal import Decimal
from unittest.mock import Mock, patch
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from google.genai import interactions
from sqlalchemy import event, func, select, text
from sqlalchemy.exc import SQLAlchemyError

from app.actions.proposals import Withheld, propose
from app.config import LLMSettings
from app.db.base import Base
from app.db.models import SORTED_BANKING_TABLES, Customer, Investigation, Transaction
from app.db.session import get_engine
from app.investigations import service
from app.investigations.contracts import Complaint, InvestigationInput
from app.investigations.persistence import deserialize_outcome, resolve_citation, serialize_outcome
from app.main import app
from app.retrieval import recommend
from app.retrieval.corpus import SOP
from app.retrieval.search import Parent, Retrieval
from migrations.database import APP, MIGRATOR, guarded_connection, verify_identity
from migrations.schema import APPROVAL_REVISION, check_test_schema
from scripts.generation.development_input import DEVELOPMENT_BASELINE, _project, development_input
from scripts.generation.common import Receipt as GeneratedReceipt
from scripts.generation.dataset import Observation, generate_dataset
from app.investigations.contracts import EMPLOYEE_ID, InvestigationContext
from app.agent.graph import M2_SNAPSHOT
from scripts.generation.load import OPTIONS
from scripts.generation.refunds import MerchantMessage
from scripts.generation.validate import fingerprint

pytestmark = [pytest.mark.integration, pytest.mark.banking]
TABLE = Investigation.__table__


@pytest.fixture(scope="module")
def snapshot():
    data = generate_dataset(seed=42, development_only=True, **OPTIONS)
    assert fingerprint(data) == DEVELOPMENT_BASELINE
    return data


@pytest.fixture(scope="module")
def development(snapshot, request):
    data = snapshot
    discovery = False
    if hasattr(request, "param"):
        scenario, index, *full = request.param
        # Test selection only. The graph sees the same customer and complaint fields as POST.
        keys = [k for k, meta in data.private.items() if meta.answer.scenario == scenario]
        assert len(keys) == 16
        key = keys[index]
        source = data.complaints[key]
        discovery = scenario.startswith(("F", "R"))
        if discovery:
            # Only customer-facing text and submitted advice supply the clues.
            match = re.search(r"INR ([0-9.]+) at (.+) on \d{4}-", source.text)
            assert match
            clues = {"merchant_name": match[2], "amount": match[1]}
            for item in source.evidence:
                if isinstance(item, MerchantMessage) and item.refund_reference:
                    clues.update(refund_reference=item.refund_reference, promised_amount=str(item.amount))
            receipts, observations = [], []
            if full:
                for item in source.evidence:
                    if isinstance(item, GeneratedReceipt):
                        receipts.append(asdict(item))
                    elif isinstance(item, MerchantMessage):
                        kind = {"APPROVED": "refund_approved", "SUBMITTED": "refund_initiated",
                                "NOT_SUBMITTED": "refund_not_submitted", "PROMISED": "refund_promised",
                                "OFFERED": "refund_contested"}[item.event]
                        observations.append(dict(source="merchant", observed_at=item.recorded_at, kind=kind,
                                            amount=item.amount, order_reference=item.order_reference, currency="INR"))
                        if item.event in ("APPROVED", "PROMISED"):
                            clues["promised_amount"] = str(item.amount)
                    elif isinstance(item, Observation) and item.source == "payment log":
                        observations.append(dict(source="processor", kind="timeout", observed_at=item.recorded_at))
                    elif isinstance(item, Observation) and item.source == "merchant":
                        if "Order " in item.text:
                            order = item.text.rsplit("Order ", 1)[1].rstrip(".")
                            clues["order_reference"] = order
                            observations.append(dict(source="merchant", kind="fulfilment_failed",
                                                     observed_at=item.recorded_at, order_reference=order))
                        else:
                            observations.append(dict(source="merchant", kind="confirmation_unknown",
                                                     observed_at=item.recorded_at))
            statements = [o.text for o in source.evidence if isinstance(o, Observation) and o.source == "customer"]
            case = InvestigationInput(context=InvestigationContext(customer_id=source.customer_id,
                employee_id=EMPLOYEE_ID, effective_at=M2_SNAPSHOT),
                complaint=Complaint(text=" ".join([source.text, *statements]), clues=clues,
                                    receipts=receipts, observations=observations))
        else:
            # The approved adapter verifies one receipt at a time against customer-owned attempts.
            inputs = [_project(replace(data, complaints={key: replace(source, evidence=(item,))}), key)
                      for item in source.evidence if isinstance(item, GeneratedReceipt)]
            statements = [item.text for item in source.evidence if isinstance(item, Observation)
                          and item.source == "customer" and item.recorded_at <= M2_SNAPSHOT]
            case = InvestigationInput(context=InvestigationContext(customer_id=source.customer_id,
                employee_id=EMPLOYEE_ID, effective_at=M2_SNAPSHOT), complaint=Complaint(
                text=" ".join([source.text, *statements]), receipts=tuple(item.complaint.receipts[0] for item in inputs),
            ))
    else:
        case = development_input(development_only=True)
    bank = data.banking
    customer, = [c for c in bank["customers"] if c.customer_id == case.context.customer_id]
    card, = [c for c in bank["cards"] if c.customer_id == customer.customer_id]
    # Include the customer's background purchases for the full development sweep.
    transactions = [t for t in bank["transactions"] if t.card_id == card.card_id]
    if not hasattr(request, "param"):
        transactions = [t for t in transactions if
                        t.merchant_order_reference == case.complaint.receipts[0].order_reference]
        assert len(transactions) == 1
    tx_ids = {tx.transaction_id for tx in transactions}
    merchants = {tx.merchant_id for tx in transactions}
    rows = [customer, card, *transactions, *(m for m in bank["merchants"] if m.merchant_id in merchants)]
    for name in ("authorizations", "clearing_records", "reversals", "disputes"):
        rows.extend(r for r in bank[name] if r.transaction_id in tx_ids)
    visible = [r for r in bank["refunds"] if r.transaction_id in tx_ids
               or (discovery and r.transaction_id is None and r.card_id == card.card_id)]
    rows.extend(visible)
    refunds = {r.refund_id for r in visible}
    rows.extend(e for e in bank["ledger_entries"] if e.transaction_id in tx_ids or e.refund_id in refunds)
    return case, rows


def empty(db):
    check_test_schema(db, downgrade=False)
    assert db.exec_driver_sql("SELECT version_num FROM public.alembic_version").scalar_one() == APPROVAL_REVISION
    for table in Base.metadata.tables.values():
        assert db.scalar(select(1).select_from(table).limit(1)) is None


@pytest.fixture
def runtime(development):
    case, rows = development
    with guarded_connection(APP, test=True) as db:
        engine = db.engine
    event.listen(engine, "begin", lambda conn: verify_identity(conn, APP, test=True))
    investigation_ids = set()

    @event.listens_for(engine, "after_cursor_execute")
    def track_insert(conn, cursor, statement, params, context, many):
        if context.isinsert and context.compiled.statement.table.name == "investigations":
            investigation_ids.update(row["id"] for row in context.compiled_parameters)

    # Real commits are required for visibility between the graph and both service transactions.
    with guarded_connection(MIGRATOR, test=True) as owner:
        empty(owner)
        inserted = []
        for table in SORTED_BANKING_TABLES:
            for row in rows:
                if row.__table__ is table:
                    owner.execute(table.insert(), {c.name: getattr(row, c.name) for c in table.c})
                    pk, = table.primary_key
                    inserted.append((table, pk == getattr(row, pk.name)))
        owner.commit()
        try:
            yield engine
        finally:
            engine.dispose()
            verify_identity(owner, MIGRATOR, test=True)
            proposals = Base.metadata.tables["action_proposals"]
            scope = proposals.c.investigation_id.in_(investigation_ids)
            ids = owner.scalars(select(proposals.c.id).where(scope)).all()
            for key in ids:
                for name in ("checkpoint_writes", "checkpoint_blobs", "checkpoints"):
                    owner.execute(text(f"DELETE FROM public.{name} WHERE thread_id LIKE :thread"),
                                  {"thread": f"registration:{key}:%"})
            for name in ("registered_payments", "dispute_registrations", "action_decisions", "action_audit_events"):
                table = Base.metadata.tables[name]
                owner.execute(table.delete().where(table.c.action_id.in_(ids)))
            owner.execute(proposals.delete().where(scope))
            owner.execute(TABLE.delete().where(
                TABLE.c.customer_id == case.context.customer_id, TABLE.c.id.in_(investigation_ids),
            ))
            for table, key in reversed(inserted):
                removed = owner.execute(table.delete().where(key))
                assert removed.rowcount == 1
            owner.commit()
            verify_identity(owner, MIGRATOR, test=True)
            empty(owner)


@pytest.fixture
def client(runtime, monkeypatch):
    monkeypatch.setitem(app.dependency_overrides, get_engine, lambda: runtime)
    with TestClient(app) as http:
        yield http


@pytest.fixture
def payload(development):
    case, _ = development
    return {"customer_id": str(case.context.customer_id), "complaint": case.complaint.model_dump(mode="json")}


def record(engine):
    with engine.connect() as db:
        return db.execute(select(TABLE)).mappings().one()


@pytest.fixture(scope="module")
def comparison():
    if os.getenv("DISPUTEIQ_COMPARE_C1") != "1":
        yield None
        return
    from evaluation.benchmarks.c1 import Comparison
    runner = Comparison()
    try:
        yield runner
    finally:
        runner.finish()


@pytest.fixture
def policy_search(comparison, request):
    if comparison and request.node.originalname in ("test_duplicate_development", "test_development_routing"):
        return comparison
    # Stand-in corpus for the isolated API suite. The opt-in comparison supplies
    # a real read-only Retriever through its own pytest fixture.
    parents = tuple(Parent(p.section_id, SOP, p.locator, "synthetic", p.locator, p.authority, ())
                    for p in recommend.PROVISIONS.values() if p.source_id == SOP.source_id)
    service = Mock()
    service.search.return_value = Retrieval("rrf", (), parents, len(parents), "no_matches")
    return service


@pytest.fixture(autouse=True)
def provider(runtime, development, policy_search, monkeypatch):
    monkeypatch.setattr(recommend, "retriever", lambda engine: policy_search)
    connections = []
    event.listen(runtime, "checkout", lambda *args: connections.append("checkout"))
    event.listen(runtime, "checkin", lambda *args: connections.pop())

    def respond(**options):
        assert not connections
        with runtime.connect() as db:
            assert db.scalars(select(TABLE.c.id).where(TABLE.c.execution_status == "running")).one()
        if "tools" in options:
            # Follow the available evidence. Never supply a financial or routing label.
            tools = {t["name"]: t for t in options["tools"]}
            if "trace_refund_reference" in tools or "amount" not in tools["search_transactions"]["parameters"]["properties"]:
                trace = "trace_refund_reference" in tools and len(options["input"]) == 1
                return interactions.Interaction.model_validate({
                    "status": "requires_action", "steps": [{
                        "type": "function_call", "name": "trace_refund_reference" if trace else "search_transactions",
                        "id": str(len(options["input"])), "arguments": {"refund_ref": "refund_1"} if trace else {},
                    }],
                })
            return interactions.Interaction.model_validate({
                "status": "requires_action", "steps": [{
                    "type": "function_call", "name": "search_transactions", "id": "private_call",
                    "arguments": {"amount": str(development[0].complaint.receipts[0].amount)},
                }],
            })
        data = json.loads(options["input"].split("\n", 1)[1])
        if "provisions" in data:
            selection = {"action": data["action"], "finding": "F1",
                         "citations": [k for k, v in data["provisions"].items() if v["required"]]}
            return interactions.Interaction.model_validate({
                "status": "completed", "steps": [{"type": "model_output", "content": [
                    {"type": "text", "text": json.dumps(selection)},
                ]}],
            })
        facts = data["facts"]
        refs = {f["kind"]: f["ref"] for f in facts}
        answer = {"claims": [{"topic": "charged_twice", "verdict": "supported",
                              "evidence": [refs["debits"], refs["reversal"], refs["balance"]]}],
                  "findings": [refs["debits"], refs["reversal"]], "concerns": []}
        return interactions.Interaction.model_validate({
            "status": "completed", "steps": [{"type": "model_output", "content": [
                {"type": "text", "text": json.dumps(answer)},
            ]}],
        })

    sdk = Mock()
    sdk.interactions.create.side_effect = respond
    settings = LLMSettings(_env_file=None, gemini_api_key="private_key")
    monkeypatch.setattr(recommend, "LLMSettings", lambda: settings)
    with (patch("app.llm.gemini.LLMSettings", return_value=settings),
          patch("app.llm.gemini.genai.Client", return_value=sdk)):
        yield sdk.interactions.create
    assert not connections


def test_offline_development_case(client, runtime, development, payload, provider):
    case, rows = development
    options = client.get("/customers?limit=1").json()
    assert options == [{"customer_id": payload["customer_id"], "full_name": rows[0].full_name}]
    assert client.get("/customers?offset=1").json() == []
    with patch.object(service, "run_investigation", wraps=service.run_investigation) as graph:
        response = client.post("/investigations", json=payload)
        assert response.status_code == 201
        view = response.json()
        assert view["execution_status"] == "completed" and view["termination_reason"] == "determined"
        assert view["result"] == {"status": "unresolved", "net_deduction": "672.63",
                                  "outstanding_excess": "0.00"}
        assert view["explanation_source"] == "assessment" and "INR 672.63" in view["explanation"]
        citations = {c["ref"]: c["kind"] for c in view["citations"]}
        assert [citations[r] for r in view["assessment"]["findings"]] == ["debits", "reversal"]
        assert response.headers["location"] == "/investigations/" + view["id"]
        assert client.get(response.headers["location"]).json() == view
        graph.assert_called_once_with(case, runtime)
    assert provider.call_count == 3
    assert view["policy"]["source"] == "validated_selection"
    row = record(runtime)
    assert row["outcome"]["version"] == "v4"
    assert row["employee_id"] == case.context.employee_id and row["effective_at"] == case.context.effective_at
    assert row["complaint"] == payload["complaint"] and row["created_at"] <= row["completed_at"]
    restored = deserialize_outcome(row["outcome"])
    assert row["net_deduction"] == restored.result.net_deduction == Decimal("672.63")
    assert row["outstanding_excess"] == restored.result.outstanding_excess == Decimal("0.00")
    assert view["context"] == {
        "customer_id": payload["customer_id"], "complaint_text": case.complaint.text,
        "payment_recognition": None, "receipts": payload["complaint"]["receipts"],
    }
    assert rows[0].full_name not in response.text
    assert response.text.count(payload["customer_id"]) == 1
    events = {c["kind"]: c["events"] for c in view["citations"]}
    assert [e["kind"] for e in events["debits"]] == ["debit", "debit"]
    assert [e["kind"] for e in events["reversal"]] == ["reversal"]
    assert events["refund"] == events["dispute"] == events["receipt"] == []
    assert len(events["balance"]) == 3
    for item in events["balance"]:
        assert set(item) == {"kind", "amount", "occurred_at", "status", "merchant_name", "order_reference"}
        assert item["merchant_name"] is item["order_reference"] is None
        assert item["amount"] == "672.63" and item["status"] == "POSTED"
    assert [e["occurred_at"] for e in events["balance"]] == [
        e["posted_at"] for e in row["outcome"]["provenance"]["postings"]
    ]
    for value in (case.context.employee_id, *[getattr(r, c.name) for r in rows
                                             if not isinstance(r, Customer) for c in r.__table__.primary_key],
                  "provenance", "reconciliation", "private_call", "private_key", "metrics", "complaint\":"):
        assert str(value) not in response.text
    with pytest.raises(service.PersistenceError):
        service._finish(runtime, row["id"], failure="execution_failed")
    assert record(runtime) == row


def test_indeterminate(client, runtime, payload, provider):
    with guarded_connection(MIGRATOR, test=True) as owner:
        key = owner.scalars(select(Transaction.transaction_id)).one()
        owner.execute(Transaction.__table__.update().where(
            Transaction.transaction_id == key).values(processing_status="UNKNOWN"))
        owner.commit()
    response = client.post("/investigations", json=payload)
    assert response.status_code == 201
    view = response.json()
    assert view["termination_reason"] == "indeterminate" and view["execution_status"] == "completed"
    assert view["explanation_source"] == "deterministic" and view["assessment"] is None
    assert client.get(response.headers["location"]).json() == view
    assert provider.call_count == 1


def test_completed_fallback(client, runtime, payload, provider):
    provider.side_effect = OSError("private_key")
    response = client.post("/investigations", json=payload)
    assert response.status_code == 201 and "private_key" not in response.text
    view = response.json()
    assert view["execution_status"] == "completed" and view["termination_reason"] == "fallback"
    assert view["result"]["net_deduction"] is view["result"]["outstanding_excess"] is None
    row = record(runtime)
    assert row["net_deduction"] is row["outstanding_excess"] is row["failure_code"] is None
    assert row["outcome"]["fallback_reason"] == "planning_failed"
    assert client.get(response.headers["location"]).json() == view
    assert provider.call_count == 1


def test_assessment_failure_keeps_financial_result(client, runtime, payload, provider):
    respond = provider.side_effect

    def unavailable(**options):
        if "response_format" in options:
            raise OSError("private_key")
        return respond(**options)

    provider.side_effect = unavailable
    response = client.post("/investigations", json=payload)
    assert response.status_code == 201 and "private_key" not in response.text
    view = response.json()
    assert view["execution_status"] == "completed" and view["termination_reason"] == "determined"
    assert view["explanation_source"] == "fallback" and view["assessment"] is None
    assert view["result"]["outstanding_excess"] == "0.00"
    assert record(runtime)["outcome"]["explanation"]["failure"] == "generation_failed"
    assert client.get(response.headers["location"]).json() == view
    assert provider.call_count == 2


def test_invalid_input(client, payload, runtime, provider):
    for path in ("/customers?limit=101", "/customers?limit=0", "/customers?offset=-1",
                 "/investigations/private_key"):
        response = client.get(path)
        assert response.status_code == 422 and "private_key" not in response.text
    complaint = payload["complaint"]
    receipt = complaint["receipts"][0]
    invalid = [
        *[{**payload, field: "private_key"} for field in (
            "employee_id", "context", "effective_at", "net_deduction", "outstanding_excess",
            "execution_status", "outcome", "id",
        )],
        {**payload, "complaint": {**complaint, "result": "private_key"}},
        {**payload, "complaint": {"text": " "}},
        *[{**payload, "complaint": {**complaint, "receipts": [{**receipt, **change}]}}
          for change in ({"issued_at": "2030-01-01T00:00:00Z"}, {"amount": 1.25}, {"id": "private_key"})],
    ]
    for body in invalid:
        response = client.post("/investigations", json=body)
        assert response.status_code == 422 and "private_key" not in response.text
    assert client.post("/investigations", json={**payload, "customer_id": str(uuid4())}).status_code == 404
    with runtime.connect() as db:
        assert db.scalar(select(func.count()).select_from(TABLE)) == 0
    provider.assert_not_called()


def test_context_is_scoped_and_minimized(client, runtime, payload, provider):
    # A second customer with no cards must never inherit the first customer's input or evidence.
    first = client.post("/investigations", json=payload)
    assert first.status_code == 201
    other = uuid4()
    with guarded_connection(MIGRATOR, test=True) as owner:
        owner.execute(Customer.__table__.insert().values(
            customer_id=other, full_name="Second customer", created_at=M2_SNAPSHOT))
        owner.commit()
        try:
            response = client.post("/investigations", json={
                "customer_id": str(other),
                "complaint": {"text": "Please check CVV: secret and PIN is hidden", "payment_recognition": "unsure"},
            })
            assert response.status_code == 201
            assert response.json()["context"] == {
                "customer_id": str(other), "complaint_text": "Please check [redacted] and [redacted]",
                "receipts": [], "payment_recognition": "unsure",
            }
            assert response.json()["citations"] == []
            assert payload["customer_id"] not in response.text
            assert "secret" not in response.text and "hidden" not in response.text
            assert client.get(response.headers["location"]).json() == response.json()
            assert client.get(first.headers["location"]).json() == first.json()
            assert provider.call_count == 3
        finally:
            verify_identity(owner, MIGRATOR, test=True)
            owner.execute(TABLE.delete().where(TABLE.c.customer_id == other))
            owner.execute(Customer.__table__.delete().where(Customer.customer_id == other))
            owner.commit()


def test_saved_context_masks_sensitive_input_and_rejects_extra_fields(client, runtime, payload, provider):
    receipt = payload["complaint"]["receipts"][0]
    digits = "9876" * 4
    complaint = {"text": "Please check " + digits, "receipts": [
        {**receipt, "order_reference": "OTP is: private", "merchant_name": "Shop CVV=private"},
    ]}
    with runtime.begin() as db:
        key = db.scalar(TABLE.insert().values(
            customer_id=UUID(payload["customer_id"]), employee_id=EMPLOYEE_ID, effective_at=M2_SNAPSHOT,
            complaint=complaint,
        ).returning(TABLE.c.id))
    response = client.get(f"/investigations/{key}")
    assert response.status_code == 200 and digits not in response.text and "private" not in response.text
    assert response.json()["context"]["complaint_text"] == "Please check [redacted]"
    assert record(runtime)["complaint"] == complaint
    with runtime.begin() as db:
        invalid = db.scalar(TABLE.insert().values(
            customer_id=UUID(payload["customer_id"]), employee_id=EMPLOYEE_ID, effective_at=M2_SNAPSHOT,
            complaint={**complaint, "unexpected": "private"},
        ).returning(TABLE.c.id))
    error = client.get(f"/investigations/{invalid}")
    assert error.status_code == 503 and "private" not in error.text
    provider.assert_not_called()


def test_other_employee(client, runtime, development, provider):
    case, _ = development
    with runtime.begin() as db:
        key = db.scalar(TABLE.insert().values(
            customer_id=case.context.customer_id, employee_id=uuid4(), effective_at=case.context.effective_at,
            complaint=case.complaint.model_dump(mode="json"),
        ).returning(TABLE.c.id))
    response = client.get(f"/investigations/{key}")
    assert response.status_code == 404 and response.json() == client.get(f"/investigations/{uuid4()}").json()
    assert client.post(f"/investigations/{key}/clarifications", json={
        "payment_recognition": "recognized"}).status_code == 404
    with pytest.raises(service.PersistenceError):
        service._finish(runtime, key, failure="execution_failed")
    assert record(runtime)["execution_status"] == "running"
    provider.assert_not_called()


@pytest.mark.parametrize("failure", ["execution_failed", "invalid_outcome"])
def test_controlled_failure(client, runtime, payload, provider, failure):
    with patch.object(service, "run_investigation", return_value=object()) as graph:
        if failure == "execution_failed":
            graph.side_effect = RuntimeError("private_key")
        response = client.post("/investigations", json=payload)
        assert response.status_code == 500 and "private_key" not in response.text
        view = response.json()
        assert view["execution_status"] == "failed" and view["failure_code"] == failure
        assert view["result"] is view["explanation"] is None
        assert client.get(response.headers["location"]).json() == view
        graph.assert_called_once()
    row = record(runtime)
    assert row["outcome"] is row["net_deduction"] is row["outstanding_excess"] is None
    assert row["completed_at"] >= row["created_at"]
    with pytest.raises(service.PersistenceError):
        service._finish(runtime, row["id"], failure="execution_failed")
    provider.assert_not_called()


@pytest.mark.parametrize("stage", ["insert", "update", "commit"])
def test_storage_failure(client, runtime, payload, provider, stage):
    commits = []

    @event.listens_for(runtime, "before_cursor_execute")
    def fail_statement(conn, cursor, statement, params, context, many):
        if stage != "commit" and statement.lower().startswith(stage):
            raise SQLAlchemyError("private_key SQL parameters")

    @event.listens_for(runtime, "commit")
    def fail_commit(conn):
        commits.append(True)
        if stage == "commit" and len(commits) == 2:
            raise SQLAlchemyError("private_key commit")

    # No receipt exercises the real graph's controlled early stop without a banking transaction.
    payload["complaint"] = {"text": "Please review"}
    with patch.object(service, "run_investigation", wraps=service.run_investigation) as graph:
        response = client.post("/investigations", json=payload)
        assert response.status_code == 503 and "private_key" not in response.text
        result = client.get("/investigations/" + response.json()["id"])
        if stage == "insert":
            assert result.status_code == 404
            graph.assert_not_called()
        else:
            assert result.status_code == 200 and result.json()["execution_status"] == "running"
            assert result.json()["result"] is None and record(runtime)["outcome"] is None
            graph.assert_called_once()
    provider.assert_not_called()


def test_corrupt_summary(client, runtime, payload, provider):
    response = client.post("/investigations", json=payload)
    assert response.status_code == 201
    with runtime.begin() as db:
        db.execute(TABLE.update().where(TABLE.c.id == UUID(response.json()["id"])).values(net_deduction=0))
    response = client.get(response.headers["location"])
    assert response.status_code == 503 and "result" not in response.json()
    assert provider.call_count == 3


@pytest.mark.parametrize("development", [(f"S{i}", j) for i in range(1, 6) for j in range(16)],
                         indirect=True, ids=lambda x: f"{x[0]}-{x[1]}")
def test_duplicate_development(client, payload, runtime, provider, development, request, comparison):
    scenario, _ = request.node.callspec.params["development"]
    case, _ = development
    price = case.complaint.receipts[0].amount
    # Independent expectations for the five fixture shapes.
    zero = Decimal("0.00")
    reason, gross, reversal, refund, net, excess = {
        "S1": ("posted_and_held", price, zero, zero, price, zero),
        "S2": ("duplicate_debit", price * 2, zero, zero, price * 2, price),
        "S3": ("independent_purchases", price * 2, zero, zero, price * 2, zero),
        "S4": ("duplicate_reversed", price * 2, price, zero, price, zero),
        "S5": ("duplicate_refunded", price * 2, zero, price, price, zero),
    }[scenario]
    response = client.post("/investigations", json=payload)
    assert response.status_code == 201
    body = response.json()
    assert body["termination_reason"] == "determined" and body["execution_status"] == "completed"
    assert body["routing"]["action"] == "financial_review"
    assert body["result"] == {"status": "unresolved", "net_deduction": str(net),
                              "outstanding_excess": str(excess)}
    assert client.get(response.headers["location"]).json() == body
    row = record(runtime)
    assert (row["net_deduction"], row["outstanding_excess"]) == (net, excess)
    out = deserialize_outcome(row["outcome"])
    r = out.reconciliation
    assert r.reasons == (reason,)
    assert (r.gross_posted_debits, r.posted_reversal_credits, r.posted_refund_credits) == (
        gross, reversal, refund,
    )
    assert r.purchase_obligation == (2 * price if scenario == "S3" else price)
    assert body["context"]["receipts"] == payload["complaint"]["receipts"]
    events = {c["kind"]: c["events"] for c in body["citations"]}
    if scenario == "S1":
        assert {item["kind"] for item in events["hold"]} >= {"authorization"}
        assert all(item["merchant_name"] for item in events["debits"])
        assert body["outstanding_hold"] == str(price)
    elif "payments" in row["outcome"]["provenance"]:
        assert body["outstanding_hold"] == "0.00"
    else:
        assert body["outstanding_hold"] is None
    if scenario == "S5":
        assert "fully offset by a refund" in body["explanation"]
    sources = {c["kind"]: resolve_citation(out, c["ref"]) for c in body["citations"]}
    for kind in ("debits", "refund", "reversal"):
        assert len(events[kind]) == len(sources[kind].posting_ids)
    assert len(sources["debits"].posting_ids) == (1 if scenario == "S1" else 2)
    assert len(sources["refund"].posting_ids) == int(scenario == "S5")
    assert len(sources["reversal"].posting_ids) == int(scenario == "S4")
    assert all(str(key) not in response.text for key in (*r.entry_ids, r.transaction_id, *r.authorization_ids))
    assert out.metrics.tool_executions <= 6 and out.metrics.logical_calls <= 2
    assert provider.call_count == out.metrics.logical_calls + out.policy.metrics.logical_calls <= 3
    if comparison:
        comparison.observe(request.node.callspec.params["development"], case, out, provider.call_args_list)
    assert body["policy"]["action"] == "financial_review"
    assert body["policy"]["source"] == "validated_selection"
    assert {"2.1", "3.1", "3.2", "5.2"} <= {p["code"] for p in body["policy"]["citations"]}


@pytest.mark.parametrize("development", [("S1", 0)], indirect=True)
def test_reject_substituted_receipt(client, payload, runtime, provider):
    response = client.post("/investigations", json=payload)
    assert response.status_code == 201
    row = record(runtime)
    stored = row["outcome"]
    # Internally consistent, but no longer matches the immutable submitted receipt.
    stored["provenance"]["receipts"][0]["merchant_name"] = "Other merchant"
    for payment in stored["provenance"]["payments"]:
        payment["transaction"]["merchant_name"] = "Other merchant"
    deserialize_outcome(stored)
    with runtime.begin() as db:
        db.execute(TABLE.update().where(TABLE.c.id == row["id"]).values(outcome=stored))
    result = client.get(response.headers["location"])
    assert result.status_code == 503 and "Other merchant" not in result.text
    assert provider.call_count == 2


@pytest.mark.parametrize("development", [(f"S{i}", j) for i in range(6, 9) for j in range(16)], indirect=True)
def test_development_routing(client, payload, development, request, comparison, runtime, provider):
    scenario, _ = request.node.callspec.params["development"]
    response = client.post("/investigations", json=payload)
    assert response.status_code == 201
    body = response.json()
    assert client.get(response.headers["location"]).json() == body
    assert body["routing"]["action"] == {"S6": "urgent_review", "S7": "clarify", "S8": "existing_dispute"}[scenario]
    assert body["policy"]["action"] == body["routing"]["action"]
    codes = {c["code"] for c in body["policy"]["citations"]}
    if scenario == "S8":
        assert "5.1" in codes and "Avoid a second filing" in body["policy"]["next_step"]
        price = development[0].complaint.receipts[0].amount
        assert body["routing"]["dispute_statuses"] == ["UNDER_REVIEW"]
        assert Decimal(body["result"]["outstanding_excess"]) == price
        assert Decimal(body["result"]["net_deduction"]) == price * 2
    else:
        assert body["result"]["outstanding_excess"] is body["result"]["net_deduction"] is None
        assert ("1.1" if scenario == "S6" else "2.2") in codes
        assert body["policy"]["missing"]
    if comparison:
        out = deserialize_outcome(record(runtime)["outcome"])
        comparison.observe(request.node.callspec.params["development"], development[0], out, provider.call_args_list)


@pytest.mark.parametrize("development,version", [(("S1", 0), "v2"), (("S4", 0), "v1"), (("S8", 0), "v3")],
                         indirect=["development"])
def test_read_historical_without_policy_replay(client, runtime, payload, provider, policy_search, version):
    response = client.post("/investigations", json=payload)
    assert response.status_code == 201
    record_v4 = record(runtime)
    stored = record_v4["outcome"]
    assert stored["version"] == "v4"
    calls = provider.call_count
    policy_search.search.reset_mock()
    policy_search.search.side_effect = AssertionError("GET cannot retrieve")
    assert client.get(response.headers["location"]).json() == response.json()
    del stored["policy"]
    stored["version"] = version
    if version != "v3":
        for field in ("routing", "assertion", "dispute_sources"):
            del stored[field]
    with runtime.begin() as db:
        db.execute(TABLE.update().where(TABLE.c.id == record_v4["id"]).values(outcome=stored))
    statements = []

    def capture(conn, cursor, statement, parameters, context, many):
        statements.append(statement)

    event.listen(runtime, "before_cursor_execute", capture)
    try:
        historical = client.get(response.headers["location"])
    finally:
        event.remove(runtime, "before_cursor_execute", capture)
    # Apart from the fixture's database identity guard, GET reads the saved investigation alone.
    reads = [sql for sql in statements if "current_database()" not in sql]
    assert len(reads) == 1 and "FROM investigations" in reads[0]
    assert historical.status_code == 200 and historical.json()["policy"] is None
    assert historical.json()["result"] == response.json()["result"]
    with runtime.connect() as db:
        assert propose(db, record_v4["id"]) == Withheld.UNSUPPORTED_VERSION
    assert historical.json()["context"] == response.json()["context"]
    assert historical.json()["citations"] == response.json()["citations"]
    assert historical.json()["explanation"] == response.json()["explanation"]
    assert calls == provider.call_count
    policy_search.search.assert_not_called()


@pytest.mark.parametrize("development", [("S8", 0)], indirect=True)
def test_policy_search_outage_preserves_active_dispute(client, development, payload, policy_search, provider):
    policy_search.search.side_effect = OSError("private_key")
    response = client.post("/investigations", json=payload)
    assert response.status_code == 201
    body = response.json()
    assert body["policy"]["failure"] == "retrieval_failed"
    assert body["policy"]["action"] == "existing_dispute"
    assert body["policy"]["citations"] == []
    assert body["policy"]["next_step"] == body["routing"]["instruction"]
    assert "private_key" not in response.text
    assert client.get(response.headers["location"]).json() == body
    assert provider.call_count == 2


@pytest.mark.parametrize("fallback", [False, True])
def test_v4_get_independent_of_current_policy(client, runtime, payload, provider, policy_search, monkeypatch, fallback):
    from app.retrieval import guidance, search

    if fallback:
        respond = provider.side_effect

        def reject(**options):
            if options.get("response_format", {}).get("schema", {}).get("title") == "Selection":
                return interactions.Interaction.model_validate({
                    "status": "completed", "steps": [{"type": "model_output", "content": [
                        {"type": "text", "text": "{}"},
                    ]}],
                })
            return respond(**options)

        provider.side_effect = reject
    response = client.post("/investigations", json=payload)
    assert response.status_code == 201
    assert response.json()["policy"]["failure"] == ("invalid_recommendation" if fallback else None)
    row = record(runtime)
    original = deserialize_outcome(row["outcome"])
    changed = original.policy.requirements.model_copy(update={"mandatory": ("1.1",)})
    selector = Mock(return_value=changed)
    forbidden = Mock(side_effect=AssertionError("Historical replay called a current dependency"))
    monkeypatch.setattr(recommend, "requirements", selector)
    monkeypatch.setattr(guidance, "requirements", selector)
    monkeypatch.setattr(search.Applicability, "eligible", forbidden)
    monkeypatch.setattr(search, "local_encoder", forbidden)
    monkeypatch.setattr(recommend, "retriever", forbidden)
    monkeypatch.setattr(recommend, "Gemini", forbidden)
    provider.reset_mock()
    policy_search.search.reset_mock()
    for error in (None, RuntimeError("current selector unavailable")):
        selector.side_effect = error
        assert client.get(response.headers["location"]).json() == response.json()
        assert serialize_outcome(original) == row["outcome"]
    selector.assert_not_called()
    forbidden.assert_not_called()
    provider.assert_not_called()
    policy_search.search.assert_not_called()
    assert record(runtime) == row

    damaged = row["outcome"]
    damaged["policy"]["recommendation"]["citations"][0]["sha256"] = "fabricated"
    with runtime.begin() as db:
        db.execute(TABLE.update().where(TABLE.c.id == row["id"]).values(outcome=damaged))
    assert client.get(response.headers["location"]).status_code == 503
    assert record(runtime)["outcome"] == damaged


@pytest.mark.parametrize("first", ["search_transactions", "trace_refund_reference"])
def test_adaptive_discovery_isolated_reload(client, runtime, payload, provider, first):
    receipt = payload["complaint"]["receipts"][0]
    payload["complaint"] = {
        "text": "The payment failed, then the store sent a refund notice.",
        "clues": {"merchant_name": receipt["merchant_name"], "amount": receipt["amount"],
                  "refund_reference": "private-reference"},
    }
    checked_out = []
    event.listen(runtime, "checkout", lambda *args: checked_out.append(True))
    event.listen(runtime, "checkin", lambda *args: checked_out.pop())
    calls = ["search_transactions", "trace_refund_reference"]
    if first == calls[1]:
        calls.reverse()

    def respond(**options):
        assert not checked_out
        assert "private-reference" not in str(options)
        index = provider.call_count - 1
        name = calls[index]
        if index:
            observation = json.loads(options["input"][-1]["result"])
            assert observation["remaining"] == [name]
            assert observation["count"] == int(first == "search_transactions")
        return interactions.Interaction.model_validate({
            "status": "requires_action", "steps": [{
                "type": "function_call", "name": name, "id": str(index),
                "arguments": {} if name == "search_transactions" else {"refund_ref": "refund_1"},
            }],
        })

    provider.side_effect = respond
    response = client.post("/investigations", json=payload)
    assert response.status_code == 201
    body = response.json()
    assert body["action"] is body["policy"] is None and body["routing"]["action"] == "clarify"
    assert body["result"]["net_deduction"] is body["result"]["outstanding_excess"] is None
    assert body["discovery"]["operations"] == calls
    assert body["discovery"]["checked_payment"] and body["discovery"]["missing"] == [
        "refund_trace", "order_confirmation",
    ]
    assert "private-reference" not in response.text
    stored = record(runtime)["outcome"]
    assert stored["version"] == "discovery_v1" and "private-reference" not in str(stored)
    assert stored["metrics"]["tool_executions"] == 4
    assert stored["metrics"]["logical_calls"] == stored["metrics"]["api_attempts"] == 2
    assert client.get(response.headers["location"]).json() == body
    assert provider.call_count == 2


@pytest.mark.parametrize("development,expected", [
    (("F1", 0), (None, False, 0, 1)),
    (("F3", 0), (None, False, 0, 1)),
    (("R5", 0), (True, True, 0, 1)),
    (("R7", 0), (False, False, 1, 2)),
], indirect=["development"])
def test_discovery_development_examples(client, runtime, payload, provider, expected):
    def choose(**options):
        names = {t["name"] for t in options["tools"]}
        first = provider.call_count == 1
        trace = first and "trace_refund_reference" in names
        if not first:
            assert json.loads(options["input"][-1]["result"])["remaining"] == ["search_transactions"]
        return interactions.Interaction.model_validate({
            "status": "requires_action", "steps": [{
                "type": "function_call", "name": "trace_refund_reference" if trace else "search_transactions",
                "id": f"op{provider.call_count}", "arguments": {"refund_ref": "refund_1"} if trace else {},
            }],
        })

    provider.side_effect = choose
    response = client.post("/investigations", json=payload)
    assert response.status_code == 201
    body = response.json()
    observed = body["discovery"]
    assert observed["checked_payment"]
    assert (observed["exact_reference"], observed["linked_refund"],
            observed["unallocated_credits"], provider.call_count) == expected
    if expected[1]:
        assert body["financial"]["movement"] == "refund_failed"
        assert body["result"]["net_deduction"] == payload["complaint"]["clues"]["amount"]
    else:
        assert body["result"]["net_deduction"] is None
    assert body["result"]["outstanding_excess"] is body["action"] is None
    assert client.post(response.headers["location"] + "/run").json() is None
    assert client.get(response.headers["location"]).json() == body
    assert provider.call_count == expected[-1]


@pytest.mark.parametrize("development", [
    (code, i, True) for code in [*(f"F{n}" for n in range(1, 9)), *(f"R{n}" for n in range(1, 10))]
    for i in range(16)
], indirect=True)
def test_financial_development(client, runtime, payload, provider, development, request, snapshot):
    response = client.post("/investigations", json=payload)
    assert response.status_code == 201
    view = response.json()
    assert client.get(response.headers["location"]).json() == view
    assert provider.call_count <= 4 and view["action"] is None
    # Expectations stay exclusively in the test, after the real POST and GET.
    code, index, _ = request.node.callspec.params["development"]
    expected = [m.answer for m in snapshot.private.values() if m.answer.scenario == code][index]
    f, result = view["financial"], view["result"]
    assert record(runtime)["outcome"]["version"] == "v5"
    assert view["policy"]["citations"] and view["policy"]["failure"] in (None, "incomplete_evidence")
    if code == "F8":
        assert Decimal(result["outstanding_excess"]) == expected.excess
        assert Decimal(result["net_deduction"]) == expected.net
        assert view["routing"]["action"] == "financial_review"
        return
    assert f and f["deadline"] is None and f["clock"] != "overdue"
    assert Decimal(f["gross_posted_debits"]) == expected.posted
    assert Decimal(f["posted_reversal_credits"]) == expected.reversal_credit
    assert Decimal(f["outstanding_hold"]) == getattr(expected, "held", Decimal("0"))
    assert result["outstanding_excess"] is None
    if code in ("F1", "F2", "F3", "F4", "F5", "F6"):
        assert f["association"] == "candidate" and result["net_deduction"] is None
        assert view["routing"]["action"] == "clarify"
        return
    assert f["association"] == "linked"
    if code == "R7":
        assert Decimal(f["unallocated_credits"]) == expected.unmatched
        assert result["net_deduction"] is f["refund_balance"] is None
        assert view["routing"]["action"] == "clarify"
        return
    assert Decimal(result["net_deduction"]) == expected.net
    assert view["routing"]["action"] == ("manual_review" if code == "R8" else "financial_review")
    if code.startswith("R"):
        assert Decimal(f["posted_refund_credits"]) == expected.refund_credit
        if expected.entitlement is not None:
            assert Decimal(f["expected_refund"]) == expected.entitlement
            assert Decimal(f["refund_balance"]) == expected.outstanding
        else:
            assert f["refund_balance"] is None


@pytest.mark.parametrize("development", [("R4", 1, True)], indirect=True)
def test_v5_evidence_get_without_replay(client, payload, runtime, provider, policy_search, monkeypatch):
    reply = client.post("/investigations", json=payload)
    assert reply.status_code == 201
    body = reply.json()
    events = body["evidence"]
    assert any(e["origin"] == "submitted_merchant" and e["kind"] == "refund_approved" for e in events)
    assert sum(e["kind"] == "posted_refund" for e in events) >= 2
    stored = record(runtime)
    saved = stored["outcome"]
    assert serialize_outcome(deserialize_outcome(saved)) == saved
    assert str(saved["sources"]["payment"]["transaction"]["transaction_id"]) not in reply.text
    assert payload["complaint"]["clues"]["refund_reference"] not in reply.text
    provider.reset_mock()
    policy_search.reset_mock()
    monkeypatch.setattr(service, "run_investigation", Mock(side_effect=AssertionError))
    monkeypatch.setattr(recommend, "requirements", Mock(side_effect=AssertionError))
    assert client.get(reply.headers["location"]).json() == body
    assert client.post(reply.headers["location"] + "/run").json() is None
    provider.assert_not_called()
    policy_search.search.assert_not_called()
    saved["financial"]["refund_balance"] = "0.00"
    with runtime.begin() as db:
        db.execute(TABLE.update().where(TABLE.c.id == stored["id"]).values(outcome=saved))
    assert client.get(reply.headers["location"]).status_code == 503


@pytest.mark.parametrize("development", [("R2", 0, True)], indirect=True)
def test_v5_retrieval_failure_keeps_postings(client, payload, runtime, policy_search):
    policy_search.search.side_effect = RuntimeError("private")
    response = client.post("/investigations", json=payload)
    assert response.status_code == 201 and "private" not in response.text
    view = response.json()
    assert view["policy"]["failure"] == "retrieval_failed" and not view["policy"]["citations"]
    assert Decimal(view["result"]["net_deduction"]) == Decimal(payload["complaint"]["clues"]["amount"])
    assert view["financial"]["deadline"] is None and view["action"] is None
    assert client.get(response.headers["location"]).json() == view


class TestCheckoutEvidence:
    """Independent receipt-free purchases. No generated labels or expected answers in intake."""

    @pytest.fixture
    def development(self, request):
        from datetime import UTC, datetime, timedelta
        from app.db.models import Authorization, Card, ClearingRecord, LedgerEntry, Merchant, Reversal

        day, captured, reversal, reports, anchor = request.param
        start = datetime(2026, 1, day, 6, tzinfo=UTC)
        price = Decimal("615.40")
        order = "SHOP-283"
        customer = Customer(customer_id=uuid4(), full_name="Demo Customer", created_at=start - timedelta(days=40))
        card = Card(card_id=uuid4(), customer_id=customer.customer_id, last_four="1122", network="VISA",
                    card_type="DEBIT", status="ACTIVE", issued_at=start - timedelta(days=30))
        merchant = Merchant(merchant_id=uuid4(), merchant_name="Demo Books", country_code="IN")
        tx = Transaction(transaction_id=uuid4(), card_id=card.card_id, merchant_id=merchant.merchant_id,
                         merchant_order_reference=order if anchor != "absent" else None, amount=price,
                         currency="INR", channel="ECOMMERCE", initiated_at=start,
                         processing_status="UNKNOWN" if "timeout" in reports else "APPROVED")
        common = dict(transaction_id=tx.transaction_id, amount=price)
        auth = Authorization(**common, authorization_id=uuid4(), status="CAPTURED" if captured else "APPROVED",
                             requested_at=start, authorized_at=start + timedelta(seconds=1))
        rows = [customer, card, merchant, tx, auth]
        if captured:
            clearing = ClearingRecord(**common, clearing_id=uuid4(), authorization_id=auth.authorization_id,
                                      status="ACCEPTED", received_at=start + timedelta(minutes=10),
                                      processed_at=start + timedelta(minutes=11))
            rows += [clearing, LedgerEntry(**common, entry_id=uuid4(), clearing_id=clearing.clearing_id,
                                           direction="DEBIT", posted_at=start + timedelta(minutes=12))]
            if reversal:
                credit = start + timedelta(days=1) if reversal == "COMPLETED" else None
                rev = Reversal(**common, reversal_id=uuid4(), clearing_id=clearing.clearing_id,
                               status=reversal, initiated_at=start + timedelta(hours=1), completed_at=credit)
                rows.append(rev)
                if credit:
                    rows.append(LedgerEntry(**common, entry_id=uuid4(), reversal_id=rev.reversal_id,
                                            direction="CREDIT", posted_at=credit + timedelta(minutes=1)))
        complaint = Complaint(
            text="The checkout stalled while I was buying books. Can you check what happened?",
            clues=dict(merchant_name=merchant.merchant_name, amount=price, purchase_date=start.date(),
                       order_reference=order if anchor == "explicit" else None),
            observations=[dict(source="processor" if kind in ("non_customer_failure", "timeout") else "merchant",
                               kind=kind, order_reference=order if anchor != "absent" else None,
                               observed_at=start + timedelta(seconds=15)) for kind in reports],
        )
        return InvestigationInput(context=InvestigationContext(customer_id=customer.customer_id,
            employee_id=EMPLOYEE_ID, effective_at=M2_SNAPSHOT), complaint=complaint), rows

    qualified = ("confirmation_not_received", "non_customer_failure")

    @pytest.mark.parametrize("development,movement,net,hold,clock,action", [
        ((9, False, None, (), "explicit"), "authorization_hold", "0", "615.40", "not_applicable", "financial_review"),
        ((9, False, None, ("timeout",), "observation"), "timeout_after_approval", "0", "615.40",
         "not_applicable", "financial_review"),
        ((7, True, None, qualified, "observation"), "posted_debit", "615.40", "0", "open", "financial_review"),
        ((7, True, "COMPLETED", (), "explicit"), "payment_reversed", "0", "0", "not_applicable", "financial_review"),
        ((5, True, "PENDING", qualified, "explicit"), "reversal_pending", "615.40", "0", "open", "financial_review"),
        ((4, True, "PENDING", qualified, "explicit"), "reversal_pending", "615.40", "0", "overdue", "manual_review"),
        ((4, True, "COMPLETED", qualified, "explicit"), "payment_reversed", "0", "0",
         "restored_receipt_unknown", "clarify"),
        ((4, True, "PENDING", ("confirmation_unknown", "non_customer_failure"), "explicit"),
         "reversal_pending", "615.40", "0", "unverified", "clarify"),
        ((4, True, "PENDING", qualified, "absent"), "reversal_pending", None, "0", "unverified", "clarify"),
        ((9, False, None, (), "none"), "authorization_hold", None, "615.40", "not_applicable", "clarify"),
    ], indirect=["development"])
    def test_checkout(self, client, payload, provider, policy_search, movement, net, hold, clock, action):
        from app.retrieval.corpus import SOURCES

        parents = tuple(Parent(p.section_id, source, p.locator, "Synthetic", p.locator, p.authority, ())
                        for p in recommend.PROVISIONS.values() for source in SOURCES if source.source_id == p.source_id)
        policy_search.search.return_value = Retrieval("rrf", (), parents, len(parents), "no_matches")
        response = client.post("/investigations", json=payload)
        assert response.status_code == 201
        body = response.json()
        f = body["financial"]
        assert body["routing"]["action"] == action and body["action"] is None
        assert f["movement"] == movement and f["clock"] == clock
        assert Decimal(f["outstanding_hold"]) == Decimal(hold)
        assert f["net_deduction"] == body["result"]["net_deduction"]
        assert (Decimal(f["net_deduction"]) if net else f["net_deduction"]) == (Decimal(net) if net else None)
        qualified = clock in ("open", "overdue", "restored_receipt_unknown")
        assert ("tat_card" in {p["code"] for p in body["policy"]["citations"]}) == qualified
        if qualified:
            assert Decimal(f["recoverable"]) == Decimal(net)
        else:
            assert f["deadline"] is f["recoverable"] is None
        calls = provider.call_count
        assert client.get(response.headers["location"]).json() == body
        assert provider.call_count == calls

    @pytest.mark.parametrize("development", [(9, True, None, (), "none")], indirect=True)
    def test_continue_once(self, client, payload, provider, runtime):
        first = client.post("/investigations", json=payload)
        assert first.status_code == 201
        initial = first.json()
        assert initial["financial"]["association"] == "candidate"
        path = first.headers["location"]
        url = path + "/clarifications"
        original = record(runtime)
        for change in ({"customer_id": str(uuid4())}, {"employee_id": str(uuid4())}, {"text": "different"}):
            assert client.post(url, json=change).status_code == 422
        assert client.post(url, json={"clues": {"amount": "30"}}).status_code == 409
        assert client.post(url, json={}).status_code == 409
        assert client.post(url, json={"clues": {"order_reference": "wrong-order"}}).status_code == 409
        assert client.post("/investigations", json={**payload, "complaint": {
            **payload["complaint"], "parent_id": initial["id"]}}).status_code == 422
        assert record(runtime) == original
        extra = {"observations": [{"source": "merchant", "kind": "payment_confirmed",
                                  "order_reference": "SHOP-283", "observed_at": "2026-01-09T07:00:00Z",
                                  "pdf": {"sha256": "a"*64, "page": 1}}]}
        child = client.post(url, json=extra)
        assert child.status_code == 201
        view = child.json()
        assert view["id"] != initial["id"] and view["parent_id"] == initial["id"]
        assert view["submitted"]["documents"] and view["result"]["net_deduction"] == "615.40"
        assert view["financial"]["association"] == "linked" and view["routing"]["action"] == "financial_review"
        calls = provider.call_count
        assert client.post(url, json=extra).json() == view
        assert client.post(url, json={"clues": {"order_reference": "SHOP-283"}}).status_code == 409
        assert client.get(path).json() == {**initial, "continuation_id": view["id"]}
        assert client.get(child.headers["location"]).json() == view
        assert provider.call_count == calls
        with runtime.connect() as db:
            assert db.execute(select(TABLE).where(TABLE.c.id == original["id"])).mappings().one() == original
            assert db.scalar(select(func.count()).select_from(TABLE)) == 2

    @pytest.mark.parametrize("development", [(9, True, None, (), "absent")], indirect=True)
    def test_no_order_requires_operations(self, client, payload, provider):
        first = client.post("/investigations", json=payload)
        assert first.json()["clarification"][0]["source"] == "operations"
        count = provider.call_count
        response = client.post(first.headers["location"] + "/clarifications",
                               json={"clues": {"order_reference": "SHOP-283"}})
        assert response.status_code == 409 and provider.call_count == count


@pytest.mark.parametrize("development", [("R7", 0, True)], indirect=True)
def test_unallocated_followup_needs_bank_trace(client, payload, runtime, provider):
    first = client.post("/investigations", json=payload)
    assert first.status_code == 201
    url = first.headers["location"] + "/clarifications"
    assert first.json()["clarification"][0]["source"] == "refund_trace"
    provider.reset_mock()
    second = client.post(url, json={"clues": {"refund_reference": "different-unverified-reference"}})
    assert second.status_code == 201
    body = second.json()
    assert body["financial"]["refund_balance"] is body["result"]["net_deduction"] is None
    assert body["financial"]["unallocated_credits"] == first.json()["financial"]["unallocated_credits"]
    assert body["clarification"][0]["source"] == "operations"
    calls = provider.call_count
    assert client.post(second.headers["location"] + "/clarifications", json={
        "clues": {"order_reference": "unverified"}}).status_code == 409
    assert provider.call_count == calls


def test_continuation_cannot_reopen_registration(client, payload, provider):
    payload["complaint"]["receipts"][0]["pdf"] = {"sha256": "a"*64, "page": 1}
    first = client.post("/investigations", json=payload)
    assert first.status_code == 201
    assert first.json()["submitted"]["documents"]
    assert "a"*64 not in str(provider.call_args_list)
    calls = provider.call_count
    assert client.post(first.headers["location"] + "/clarifications", json={
        "payment_recognition": "recognized"}).status_code == 409
    assert client.get(first.headers["location"]).json() == first.json()
    assert provider.call_count == calls


class TestClarificationReview:
    development = TestCheckoutEvidence.development

    @pytest.mark.parametrize("development", [(7, True, None, TestCheckoutEvidence.qualified, "explicit")], indirect=True)
    def test_withheld_policy_amount_is_absent_from_guidance(self, client, payload, policy_search):
        policy_search.search.side_effect = RuntimeError
        response = client.post("/investigations", json=payload)
        assert response.status_code == 201
        view = response.json()
        assert view["financial"]["recoverable"] is None
        assert view["result"]["net_deduction"] == "615.40"
        assert "Unrestored debit" not in view["explanation"]
        assert view["policy"]["finding"] == view["explanation"]
        assert client.get(response.headers["location"]).json() == view

    @pytest.mark.parametrize("development", [(9, True, None, (), "none")], indirect=True)
    def test_in_flight_and_conflicting_retries(self, client, payload, runtime, monkeypatch):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event

        parent = client.post("/investigations", json=payload).headers["location"]
        url = parent + "/clarifications"
        change = {"clues": {"order_reference": "SHOP-283"}}
        entered, release = Event(), Event()
        run = service.run_investigation

        def paused(*args):
            entered.set()
            assert release.wait(10)
            return run(*args)

        graph = Mock(side_effect=paused)
        monkeypatch.setattr(service, "run_investigation", graph)
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(client.post, url, json=change)
            try:
                assert entered.wait(10)
                same = client.post(url, json=change)
                assert same.status_code == 201 and same.json()["execution_status"] == "running"
                other = {**change, "payment_recognition": "recognized"}
                assert client.post(url, json=other).status_code == 409
            finally:
                release.set()
            saved = first.result()
        assert saved.status_code == 201 and saved.json()["execution_status"] == "completed"
        assert saved.json()["id"] == same.json()["id"] == client.get(parent).json()["continuation_id"]
        assert client.post(url, json=other).status_code == 409
        assert graph.call_count == 1
        with runtime.connect() as db:
            assert db.scalar(select(func.count()).select_from(TABLE)) == 2

    @pytest.mark.parametrize("development", [(9, True, None, (), "none")], indirect=True)
    def test_interrupted_child_remains_visible_without_replay(self, client, payload, runtime, provider, monkeypatch):
        parent = client.post("/investigations", json=payload).headers["location"]
        url = parent + "/clarifications"
        change = {"clues": {"order_reference": "SHOP-283"}}
        with monkeypatch.context() as patcher:
            patcher.setattr(service, "EMPLOYEE_ID", uuid4())
            assert client.post(url, json=change).status_code == 404
        with patch.object(service, "_finish", side_effect=SQLAlchemyError):
            lost = client.post(url, json=change)
        assert lost.status_code == 503
        key = lost.json()["id"]
        calls = provider.call_count
        assert client.get(parent).json()["continuation_id"] == key
        running = client.get("/investigations/" + key).json()
        assert running["execution_status"] == "running"
        assert client.post(url, json=change).json() == running
        assert provider.call_count == calls

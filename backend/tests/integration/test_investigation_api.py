"""Offline M2 acceptance. Only the guarded isolated DB may receive committed fixtures."""

import json
from decimal import Decimal
from unittest.mock import Mock, patch
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from google.genai import interactions
from sqlalchemy import event, func, select
from sqlalchemy.exc import SQLAlchemyError

from app.config import LLMSettings
from app.db.base import Base
from app.db.models import SORTED_BANKING_TABLES, Investigation, Transaction
from app.db.session import get_engine
from app.investigations import service
from app.investigations.persistence import deserialize_outcome
from app.main import app
from migrations.database import APP, MIGRATOR, guarded_connection, verify_identity
from migrations.schema import check_test_schema
from scripts.generation.development_input import DEVELOPMENT_BASELINE, development_input
from scripts.generation.dataset import generate_dataset
from scripts.generation.load import OPTIONS
from scripts.generation.validate import fingerprint

pytestmark = [pytest.mark.integration, pytest.mark.banking]
TABLE = Investigation.__table__


@pytest.fixture(scope="module")
def development():
    case = development_input(development_only=True)
    data = generate_dataset(seed=42, development_only=True, **OPTIONS)
    assert fingerprint(data) == DEVELOPMENT_BASELINE
    bank = data.banking
    customer, = [c for c in bank["customers"] if c.customer_id == case.context.customer_id]
    card, = [c for c in bank["cards"] if c.customer_id == customer.customer_id]
    receipt, = case.complaint.receipts
    tx, = [t for t in bank["transactions"] if t.card_id == card.card_id
           and t.merchant_order_reference == receipt.order_reference and t.amount == receipt.amount]
    merchant, = [m for m in bank["merchants"] if m.merchant_id == tx.merchant_id]
    rows = [customer, card, merchant, tx]
    for name in ("authorizations", "clearing_records", "reversals", "ledger_entries", "disputes"):
        rows.extend(r for r in bank[name] if r.transaction_id == tx.transaction_id)
    assert not any(r.transaction_id == tx.transaction_id for r in bank["refunds"])
    return case, rows


def empty(db):
    check_test_schema(db, downgrade=False)
    assert db.exec_driver_sql("SELECT version_num FROM public.alembic_version").scalar_one() == "bad661726a74"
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


@pytest.fixture(autouse=True)
def provider(runtime):
    connections = []
    event.listen(runtime, "checkout", lambda *args: connections.append("checkout"))
    event.listen(runtime, "checkin", lambda *args: connections.pop())

    def respond(**options):
        assert not connections
        assert record(runtime)["execution_status"] == "running"
        if "tools" in options:
            return interactions.Interaction.model_validate({
                "status": "requires_action", "steps": [{
                    "type": "function_call", "name": "search_transactions", "id": "private_call",
                    "arguments": {"amount": "672.63"},
                }],
            })
        facts = json.loads(options["input"].split("\n", 1)[1])["facts"]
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
    assert provider.call_count == 2
    row = record(runtime)
    assert row["employee_id"] == case.context.employee_id and row["effective_at"] == case.context.effective_at
    assert row["complaint"] == payload["complaint"] and row["created_at"] <= row["completed_at"]
    restored = deserialize_outcome(row["outcome"])
    assert row["net_deduction"] == restored.result.net_deduction == Decimal("672.63")
    assert row["outstanding_excess"] == restored.result.outstanding_excess == Decimal("0.00")
    for value in (case.context.employee_id, *[getattr(r, c.name) for r in rows for c in r.__table__.primary_key],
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


def test_other_employee(client, runtime, development, provider):
    case, _ = development
    with runtime.begin() as db:
        key = db.scalar(TABLE.insert().values(
            customer_id=case.context.customer_id, employee_id=uuid4(), effective_at=case.context.effective_at,
            complaint=case.complaint.model_dump(mode="json"),
        ).returning(TABLE.c.id))
    response = client.get(f"/investigations/{key}")
    assert response.status_code == 404 and response.json() == client.get(f"/investigations/{uuid4()}").json()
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
    assert provider.call_count == 2

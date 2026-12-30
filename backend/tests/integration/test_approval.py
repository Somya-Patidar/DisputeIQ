"""Real restricted runtime, checkpoint tables and operational commits. Mock only the providers."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, text

from app.actions import business
from app.actions.contracts import Decision, Unavailable
from app.db.models import ActionProposal, Customer, DisputeRegistration, Investigation, RegisteredPayment
from migrations.database import MIGRATOR, guarded_connection
from test_investigation_api import (
    client, comparison, development, payload, policy_search, provider, record, runtime, snapshot,
)

pytestmark = [pytest.mark.integration, pytest.mark.banking]
APPROVE = {"decision": "approved", "version": 1}
REJECT = {"decision": "rejected", "version": 1}


def start(client, payload):
    payload["complaint"]["payment_recognition"] = "recognized"
    response = client.post("/investigations", json=payload)
    assert response.status_code == 201
    return response.json()


def decide(client, view, body=APPROVE):
    return client.post(f"/actions/{view['action']['id']}/decision", json=body)


def count(db, table):
    return db.scalar(select(func.count()).select_from(table))


@pytest.mark.parametrize("development, legs", [(("S2", 0), 1), (("S2", 2), 2)], indirect=["development"])
def test_durable(client, runtime, payload, provider, policy_search, legs):
    view = start(client, payload)
    action = view["action"]
    assert action and action["status"] == "pending"
    url = "/investigations/" + view["id"]
    calls = provider.call_count
    provider.side_effect = policy_search.search.side_effect = AssertionError
    original = record(runtime)
    thread = f"registration:{action['id']}:1"
    with runtime.connect() as db:
        n = db.scalar(text("select count(*) from checkpoints where thread_id=:t"), {"t": thread})
        assert n and not view["approval_unavailable"]
    runtime.dispose()
    assert client.get(url).json() == view
    assert client.post(url + "/run").json() == action
    with runtime.connect() as db:
        assert db.scalar(text("select count(*) from checkpoints where thread_id=:t"), {"t": thread}) == n
    result = decide(client, view)
    assert result.status_code == 200
    saved = result.json()
    assert saved["status"] == "executed" and saved["receipt"]["reference"]
    assert decide(client, view).json() == saved == client.post(url + "/run").json()
    assert decide(client, view, REJECT).status_code == 409
    assert client.get(url).json() == {**view, "action": saved}
    assert [e["event"] for e in client.get(url + "/timeline").json()] == ["proposed", "approved", "executed"]
    assert record(runtime) == original
    assert provider.call_count == calls
    with runtime.connect() as db:
        assert count(db, DisputeRegistration) == 1 and count(db, RegisteredPayment) == legs
        assert not db.scalar(text("select has_table_privilege('checkpoints','DELETE,TRUNCATE')"))
        assert not db.scalar(text("select has_column_privilege('checkpoints','thread_id','UPDATE')"))
        assert not db.scalar(text("select has_column_privilege('checkpoint_writes','task_id','UPDATE')"))
        assert not db.scalar(text("select has_table_privilege('checkpoint_migrations','INSERT,UPDATE,DELETE')"))


@pytest.mark.parametrize("development", [("S2", 2)], indirect=True)
def test_reject_and_input_scope(client, runtime, payload):
    view = start(client, payload)
    url = "/investigations/" + view["id"]
    assert decide(client, view, {**APPROVE, "version": 2}).status_code == 409
    for extra in ({"amount": "1"}, {"customer_id": str(uuid4())}, {"employee_id": str(uuid4())},
                  {"version": True}, {"decision": "execute"}):
        assert decide(client, view, {**APPROVE, **extra}).status_code == 422
    assert client.post(f"/actions/{uuid4()}/decision", json=APPROVE).status_code == 404
    saved = decide(client, view, REJECT).json()
    assert saved["status"] == "rejected" and not saved["receipt"]
    assert decide(client, view, REJECT).json() == saved == client.post(url + "/run").json()
    assert decide(client, view).status_code == 409
    assert [e["event"] for e in client.get(url + "/timeline").json()] == ["proposed", "rejected"]
    with runtime.connect() as db:
        assert not count(db, DisputeRegistration)


@pytest.mark.parametrize("development", [("S2", 0)], indirect=True)
@pytest.mark.parametrize("boundary", ["investigation", "proposal", "decision", "execution"])
def test_interrupted(client, runtime, payload, provider, boundary):
    if boundary in ("investigation", "proposal"):
        target = "app.actions.business.initialize" if boundary == "investigation" else "app.actions.workflow._drive"
        with patch(target, side_effect=OSError()):
            view = start(client, payload)
        assert view["approval_unavailable"] and view["execution_status"] == "completed"
    else:
        view = start(client, payload)
        execute = business.execute

        def interrupted(*args):
            if boundary == "execution":
                execute(*args)
            raise OSError()

        with patch.object(business, "execute", side_effect=interrupted):
            result = decide(client, view)
        assert result.status_code == (503 if boundary == "decision" else 200)
    calls = provider.call_count
    url = "/investigations/" + view["id"]
    read = client.get(url).json()
    assert read["result"] == view["result"]
    if boundary == "investigation":
        assert read["action"] is None and not read["approval_unavailable"]
    with runtime.connect() as db:
        assert count(db, ActionProposal) == int(boundary != "investigation")
        assert count(db, DisputeRegistration) == int(boundary == "execution")
    with patch("app.investigations.service.run_investigation", side_effect=AssertionError) as graph:
        recovered = client.post(url + "/run").json()
        graph.assert_not_called()
    if boundary in ("investigation", "proposal"):
        assert recovered["status"] == "pending"
        view["action"] = recovered
        recovered = decide(client, view).json()
    assert recovered["status"] == "executed"
    assert [e["event"] for e in client.get(url + "/timeline").json()].count("recovered") == 1
    assert decide(client, view).json() == recovered
    assert provider.call_count == calls
    with runtime.connect() as db:
        assert count(db, DisputeRegistration) == 1


@pytest.mark.parametrize("development", [("S2", 2)], indirect=True)
@pytest.mark.parametrize("race", ["same", "opposed", "overlap"])
def test_concurrent(client, runtime, payload, provider, race):
    first = start(client, payload)
    second = start(client, payload) if race == "overlap" else first
    if race == "overlap":
        assert second["action"]["id"] != first["action"]["id"]
    barrier = Barrier(2, timeout=10)

    def submit(view, body):
        barrier.wait()
        return decide(client, view, body)

    with ThreadPoolExecutor(2) as pool:
        tasks = [pool.submit(submit, first, APPROVE),
                 pool.submit(submit, second, REJECT if race == "opposed" else APPROVE)]
        results = sorted((t.result() for t in tasks), key=lambda r: r.status_code)
    assert [r.status_code for r in results] == ([200, 200] if race == "same" else [200, 409])
    if race == "same":
        assert results[0].json() == results[1].json()
    executed = results[0].json()["status"] == "executed"
    assert executed or race == "opposed"
    with runtime.connect() as db:
        assert count(db, DisputeRegistration) == int(executed)
        assert count(db, RegisteredPayment) == 2 * int(executed)
    if race == "overlap":
        assert start(client, payload)["action"] is None
        assert {client.get("/investigations/" + v["id"]).json()["action"]["status"]
                for v in (first, second)} == {"invalidated", "executed"}


@pytest.mark.parametrize("development", [("S2", 0)], indirect=True)
@pytest.mark.parametrize("approved", [False, True])
def test_changed_evidence(client, runtime, payload, approved):
    view = start(client, payload)
    if approved:
        business.decide(runtime, UUID(view["action"]["id"]), Decision(**APPROVE))
    row = record(runtime)
    with guarded_connection(MIGRATOR, test=True) as db:
        db.execute(Investigation.__table__.update().where(Investigation.id == row["id"]).values(
            complaint={**row["complaint"], "text": "Different submitted complaint"}))
        db.commit()
    assert decide(client, view).status_code == 409
    assert client.post("/investigations/" + view["id"] + "/run").json()["status"] == "invalidated"
    with runtime.connect() as db:
        assert not count(db, DisputeRegistration)


@pytest.mark.parametrize("development", [(f"S{i}", 0) for i in (1, 3, 4, 5, 6, 7, 8)], indirect=True)
def test_withheld(client, runtime, payload):
    view = start(client, payload)
    assert view["action"] is None and not view["approval_unavailable"]
    assert client.post("/investigations/" + view["id"] + "/run").json() is None
    with runtime.connect() as db:
        assert not count(db, ActionProposal)
        assert not db.scalar(text("select count(*) from checkpoints"))


@pytest.mark.parametrize("development", [("S2", 0)], indirect=True)
@pytest.mark.parametrize("field", ["employee_id", "customer_id"])
def test_ownership_change(client, runtime, payload, field):
    view = start(client, payload)
    case = record(runtime)
    url = "/investigations/" + view["id"]
    other = uuid4()
    update = Investigation.__table__.update().where(Investigation.id == case["id"])
    with guarded_connection(MIGRATOR, test=True) as db:
        if field == "customer_id":
            db.execute(Customer.__table__.insert().values(
                customer_id=other, full_name="Other synthetic customer", created_at=case["effective_at"]))
        db.execute(update.values({field: other}))
        db.commit()
        try:
            assert decide(client, view).status_code == client.post(url + "/run").status_code == 404
            response = client.get(url + "/timeline")
            if field == "employee_id":
                assert response.status_code == client.get(url).status_code == 404
            else:
                assert response.json() == [] and client.get(url).json()["action"] is None
            assert not count(db, DisputeRegistration)
        finally:
            db.execute(update.values({field: case[field]}))
            if field == "customer_id":
                db.execute(Customer.__table__.delete().where(Customer.customer_id == other))
            db.commit()


@pytest.mark.parametrize("development", [("S2", 2)], indirect=True)
def test_claim_verification_rolls_back(client, runtime, payload):
    view = start(client, payload)
    with patch.object(business, "_verify_claims", side_effect=Unavailable):
        assert decide(client, view).status_code == 503
    with runtime.connect() as db:
        assert not count(db, DisputeRegistration) and not count(db, RegisteredPayment)
        assert db.scalar(select(ActionProposal.status)) == "approved"
    assert decide(client, view).json()["status"] == "executed"


def test_adapter_schema_and_downgrade_guard():
    from alembic.util import CommandError
    from langgraph.checkpoint.postgres import PostgresSaver
    from migrations.schema import check_test_schema

    with guarded_connection(MIGRATOR, test=True) as db:
        assert db.exec_driver_sql("SELECT v FROM checkpoint_migrations ORDER BY v").scalars().all() == list(
            range(len(PostgresSaver.MIGRATIONS)))
        db.exec_driver_sql("INSERT INTO checkpoints(thread_id,checkpoint_id,checkpoint) VALUES ('probe','1','{}')")
        with pytest.raises(CommandError, match="stored checkpoints"):
            check_test_schema(db, downgrade=True)


@pytest.mark.parametrize("development", [("S2", 2)], indirect=True)
def test_checkpoint_cannot_authorize(client, runtime, payload, provider, policy_search):
    from langgraph.checkpoint.postgres import PostgresSaver
    from app.db.models import BANKING_TABLES

    def bank(db):
        return {name: set(db.execute(select(table)).all()) for name, table in BANKING_TABLES.items()}

    with runtime.connect() as db:
        before = bank(db)
    view = start(client, payload)
    action = view["action"]
    calls = provider.call_count, policy_search.search.call_count
    thread = f"registration:{action['id']}:1"
    with runtime.connect() as db:
        saver = PostgresSaver(db.connection.driver_connection)
        snapshot = saver.get_tuple({"configurable": {"thread_id": thread}})
        assert snapshot.checkpoint["channel_values"]["proposal"] == action["id"]
        assert snapshot.checkpoint["channel_values"]["version"] == 1
        assert any(channel == "__interrupt__" for _, channel, _ in snapshot.pending_writes)
        assert not any(key in str(snapshot) for key in (
            payload["complaint"]["text"], payload["customer_id"], "private_key", "private_call",
            payload["complaint"]["receipts"][0]["order_reference"],
        ))
    # Even entering the registration node without the interrupt cannot grant permission.
    business.execute(runtime, UUID(action["id"]), 1)
    with runtime.connect() as db:
        assert not count(db, DisputeRegistration)
    assert decide(client, view).json()["status"] == "executed"
    assert (provider.call_count, policy_search.search.call_count) == calls
    with runtime.connect() as db:
        assert bank(db) == before


@pytest.mark.parametrize("development", [("S2", 0)], indirect=True)
def test_inconsistent_approval_fails_closed(client, runtime, payload):
    view = start(client, payload)
    with guarded_connection(MIGRATOR, test=True) as db:
        db.execute(ActionProposal.__table__.update().where(
            ActionProposal.id == UUID(view["action"]["id"])).values(status="approved"))
        db.commit()
    url = "/investigations/" + view["id"]
    assert client.post(url + "/run").json()["status"] == "failed"
    assert decide(client, view).status_code == 409
    assert client.post(url + "/run").json()["status"] == "failed"
    with runtime.connect() as db:
        assert not count(db, DisputeRegistration)


@pytest.mark.parametrize("development", [("F8", 3, True)], indirect=True)
def test_v5_redirected_retry_approval_replay(client, runtime, payload, provider):
    view = start(client, payload)
    assert record(runtime)["outcome"]["version"] == "v5"
    calls = provider.call_count
    provider.side_effect = AssertionError
    first = decide(client, view)
    assert first.status_code == 200 and first.json()["status"] == "executed"
    assert decide(client, view).json() == first.json()
    with runtime.connect() as db:
        assert count(db, DisputeRegistration) == 1 and count(db, RegisteredPayment) == 2
    assert provider.call_count == calls

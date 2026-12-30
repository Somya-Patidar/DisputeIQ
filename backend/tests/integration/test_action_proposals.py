"""Exercise the guarded API fixtures. Proposal and registration probes roll back."""

from dataclasses import replace
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError, OperationalError, ProgrammingError, SQLAlchemyError

from app.actions.proposals import PendingProposal, overlap, propose
from app.db.models import (
    ActionAuditEvent, ActionDecision, ActionProposal, Customer, Dispute, DisputeRegistration,
    Investigation, LedgerEntry, RegisteredPayment,
)
from app.investigations.contracts import EMPLOYEE_ID
from app.rules.registration import Withheld
from migrations.database import MIGRATOR, guarded_connection
from migrations.schema import ACTION_TABLES
from test_investigation_api import (
    client, comparison, development, payload, policy_search, provider, record, runtime, snapshot,
)

pytestmark = [pytest.mark.integration, pytest.mark.banking]
actions = ActionProposal.__table__
cases = Investigation.__table__
decisions = ActionDecision.__table__
registrations = DisputeRegistration.__table__
events = ActionAuditEvent.__table__


def submit(client, payload, recognition="recognized"):
    payload["complaint"]["payment_recognition"] = recognition
    # Exercise the internal M5.1 operation directly, before automatic initialization.
    with patch("app.actions.business.initialize", return_value=None):
        response = client.post("/investigations", json=payload)
    assert response.status_code == 201
    return response.json()


@pytest.mark.parametrize("development", [("S2", 0), ("S2", 2)], indirect=True)
def test_propose_once(client, runtime, payload, provider, policy_search, development):
    view = submit(client, payload)
    row = record(runtime)
    calls = provider.call_count
    policy_search.search.side_effect = AssertionError
    with runtime.connect() as db:
        proposal = propose(db, row["id"])
        assert isinstance(proposal, PendingProposal)
        with runtime.connect() as competitor, pytest.raises(OperationalError) as locked:
            competitor.execute(select(cases.c.id).where(
                cases.c.id == row["id"]).with_for_update(nowait=True))
        assert locked.value.orig.sqlstate == "55P03"
        assert propose(db, row["id"]) == proposal
        assert proposal.version == 1 and proposal.scope.amount == row["outstanding_excess"]
        expected = row["outcome"]["reconciliation"]
        attempts = {expected["transaction_id"], expected.get("related_transaction_id")} - {None}
        assert {str(tx) for tx in proposal.scope.transactions} == attempts
        assert {str(key) for key in proposal.scope.debits} == set(expected["entry_ids"])
        stored = db.execute(select(actions)).mappings().one()
        assert stored["employee_id"] == EMPLOYEE_ID and stored["customer_id"] == row["customer_id"]
        assert stored["status"] == "pending" and stored["currency"] == "INR"
        assert [p["section_id"] for p in stored["policy_refs"]] == [
            p["section_id"] for p in view["policy"]["citations"]]
        assert db.execute(select(events.c.action_id, events.c.event)).one() == (proposal.id, "proposed")
        assert not db.scalar(select(registrations.c.action_id))
        assert db.execute(select(cases)).mappings().one() == row
        for statement in (
            actions.update().values(amount=1), actions.update().values(status="approved"),
            events.update().values(event="executed"), events.delete(), actions.delete(),
            decisions.insert().values(action_id=proposal.id, employee_id=EMPLOYEE_ID, decision="approved"),
            registrations.insert().values(action_id=proposal.id),
            RegisteredPayment.__table__.insert().values(
                action_id=proposal.id, transaction_id=proposal.scope.transactions[0]),
        ):
            with pytest.raises(ProgrammingError) as error, db.begin_nested():
                db.execute(statement)
            assert error.value.orig.sqlstate == "42501"
        for name in ACTION_TABLES:
            assert not db.scalar(text("SELECT has_table_privilege(:name, 'UPDATE,DELETE,TRUNCATE')"), {"name": name})
    assert client.get("/investigations/" + view["id"]).json() == view
    assert provider.call_count == calls


@pytest.mark.parametrize("development", [(f"S{i}", 0) for i in (1, 3, 4, 5, 6, 7, 8)], indirect=True)
def test_other_findings_cannot_propose(client, runtime, payload, development):
    view = submit(client, payload)
    with runtime.connect() as db:
        reason = propose(db, UUID(view["id"]))
        assert isinstance(reason, Withheld)
        if view["routing"]["action"] == "existing_dispute":
            assert reason == Withheld.BANKING_DISPUTE and record(runtime)["outstanding_excess"] > 0
        assert db.scalar(select(actions.c.id)) is None


@pytest.mark.parametrize("development", [("S2", 0)], indirect=True)
@pytest.mark.parametrize("recognition", ["unsure", None, "unrecognized"])
def test_explicit_recognition_required(client, runtime, payload, recognition):
    view = submit(client, payload, recognition)
    assert record(runtime)["outstanding_excess"] > 0
    if recognition == "unrecognized":
        assert view["routing"]["action"] == "urgent_review"
    with runtime.connect() as db:
        assert propose(db, UUID(view["id"])) == Withheld.RECOGNITION
        assert db.scalar(select(events.c.id)) is None


@pytest.mark.parametrize("development", [("S2", 2)], indirect=True)
def test_no_policy_support(client, runtime, payload, policy_search):
    policy_search.search.side_effect = OSError()
    view = submit(client, payload)
    assert view["policy"]["source"] == "fallback"
    with runtime.connect() as db:
        assert propose(db, UUID(view["id"])) == Withheld.POLICY
        assert db.scalar(select(actions.c.id)) is None


@pytest.mark.parametrize("development", [("S2", 0)], indirect=True)
def test_missing_or_corrupted_evidence(client, runtime, payload):
    view = submit(client, payload)
    key = UUID(view["id"])
    with runtime.connect() as db:
        with patch("app.actions.proposals.get_existing_disputes", side_effect=SQLAlchemyError()):
            assert propose(db, key) == Withheld.UNAVAILABLE
        with patch("app.actions.proposals.get_payment_evidence", side_effect=ValueError()):
            assert propose(db, key) == Withheld.EVIDENCE
        row = record(runtime)
        stored = row["outcome"]
        stored["policy"]["recommendation"]["citations"].pop()
        db.execute(cases.update().values(outcome=stored))
        assert propose(db, key) == Withheld.EVIDENCE
        assert db.scalar(select(actions.c.id)) is None


@pytest.mark.parametrize("development", [("S2", 0), ("S2", 2)], indirect=True)
def test_operational_claims_and_constraints(client, runtime, payload, development):
    view = submit(client, payload)
    row = record(runtime)
    key = row["id"]
    context = development[0].context
    # Only direct, rollback-only owner fixtures may create decisions and registrations in M5.1.
    with guarded_connection(MIGRATOR, test=True) as db:
        before = db.scalar(select(func.count()).select_from(Dispute))
        first = propose(db, key)
        assert isinstance(first, PendingProposal)
        assert overlap(db, context, first.scope) is None
        original = dict(db.execute(select(actions)).mappings().one())
        with pytest.raises(IntegrityError) as duplicate, db.begin_nested():
            db.execute(actions.insert(), {**original, "id": uuid4(), "version": 2, "evidence_digest": "0" * 64})
        assert duplicate.value.orig.diag.constraint_name == "ix_action_proposals_current"
        wrong_scope = None if original["related_transaction_id"] else UUID(int=2**128 - 1)
        with pytest.raises(IntegrityError) as unrelated, db.begin_nested():
            db.execute(actions.insert(), {**original, "id": uuid4(), "related_transaction_id": wrong_scope})
        assert unrelated.value.orig.sqlstate == "23514"
        other = uuid4()
        db.execute(Customer.__table__.insert().values(
            customer_id=other, full_name="Other synthetic customer", created_at=context.effective_at))
        foreign = uuid4()
        db.execute(cases.insert(), {**row, "id": foreign, "employee_id": uuid4()})
        assert propose(db, foreign) == Withheld.NOT_VISIBLE
        assert overlap(db, context.model_copy(update={"customer_id": other}), first.scope) == Withheld.UNAVAILABLE
        assert overlap(db, context.model_copy(update={"employee_id": uuid4()}), first.scope) == Withheld.UNAVAILABLE

        for changes in ({}, {"version": 2}, {"employee_id": uuid4()}, {"customer_id": other},
                        {"amount": first.scope.amount + 1}, {"debit_b": original["debit_a"]}):
            with pytest.raises(IntegrityError) as error, db.begin_nested():
                db.execute(actions.insert(), {**original, "id": uuid4(), **changes})
            assert error.value.orig.sqlstate == ("23505" if not changes or "version" in changes else "23514")
        with pytest.raises(IntegrityError), db.begin_nested():
            db.execute(actions.update().values(evidence_digest="0" * 64))
        with pytest.raises(IntegrityError), db.begin_nested():
            db.execute(decisions.insert().values(action_id=first.id, employee_id=uuid4(), decision="approved"))

        second_key = uuid4()
        db.execute(cases.insert(), {**row, "id": second_key})
        second = propose(db, second_key)
        assert isinstance(second, PendingProposal)
        assert first.scope == second.scope and first.id != second.id
        with db.begin_nested() as probe:
            db.execute(decisions.insert().values(action_id=first.id, employee_id=EMPLOYEE_ID, decision="rejected"))
            with pytest.raises(IntegrityError), db.begin_nested():
                db.execute(registrations.insert().values(action_id=first.id))
            probe.rollback()

        for proposal in (first, second):
            db.execute(decisions.insert().values(action_id=proposal.id, employee_id=EMPLOYEE_ID, decision="approved"))
            db.execute(actions.update().where(actions.c.id == proposal.id).values(status="approved"))
        with pytest.raises(IntegrityError), db.begin_nested():
            db.execute(decisions.insert().values(action_id=first.id, employee_id=EMPLOYEE_ID, decision="rejected"))
        db.execute(registrations.insert().values(action_id=first.id))
        assert db.scalar(select(registrations.c.registered_at)) > context.effective_at
        assert set(db.scalars(select(RegisteredPayment.transaction_id))) == set(first.scope.transactions)
        assert overlap(db, context, first.scope) == Withheld.REGISTERED
        for tx in first.scope.transactions:
            assert overlap(db, context, replace(first.scope, transactions=(tx,))) == Withheld.REGISTERED
        assert propose(db, second_key) == Withheld.REGISTERED
        for proposal in (first, second):
            with pytest.raises(IntegrityError) as conflict, db.begin_nested():
                db.execute(registrations.insert().values(action_id=proposal.id))
            assert conflict.value.orig.sqlstate == "23505"
        assert db.execute(select(registrations.c.action_id)).scalar_one() == first.id
        assert db.scalar(select(func.count()).select_from(Dispute)) == before
        assert db.execute(select(cases).where(cases.c.id == key)).mappings().one() == row
    assert client.get("/investigations/" + view["id"]).json() == view


@pytest.mark.parametrize("development", [("S2", 2)], indirect=True)
def test_stale_and_snapshot_conflicts(client, runtime, payload, development):
    submit(client, payload)
    key = record(runtime)["id"]
    with guarded_connection(MIGRATOR, test=True) as db:
        proposal = propose(db, key)
        assert isinstance(proposal, PendingProposal)
        assert len(proposal.scope.transactions) == 2
        context = development[0].context
        with db.begin_nested() as probe:
            db.execute(LedgerEntry.__table__.update().where(
                LedgerEntry.entry_id == proposal.scope.debits[0]).values(amount=1))
            assert propose(db, key) == Withheld.EVIDENCE
            probe.rollback()
        db.execute(Dispute.__table__.insert().values(
            dispute_reference="test-overlap", transaction_id=proposal.scope.transactions[1],
            category="DUPLICATE", status="CLOSED", disputed_amount=1,
            opened_at=context.effective_at, closed_at=context.effective_at,
        ))
        assert propose(db, key) == Withheld.BANKING_DISPUTE
        assert db.scalar(select(func.count()).select_from(actions)) == 1


@pytest.mark.parametrize("development", [("S2", 0)], indirect=True)
def test_changed_evidence_needs_fresh_identity(client, runtime, payload):
    submit(client, payload)
    row = record(runtime)
    key = row["id"]
    with guarded_connection(MIGRATOR, test=True) as db:
        first = propose(db, key)
        assert isinstance(first, PendingProposal)
        receipt, = row["complaint"]["receipts"]
        equivalent = {**receipt, "issued_at": receipt["issued_at"].replace("Z", "+00:00")}
        assert equivalent != receipt
        db.execute(cases.update().values(complaint={**row["complaint"], "receipts": [equivalent]}))
        assert propose(db, key) == first
        outcome = row["outcome"]
        for source in (outcome, outcome["policy"]):
            source["metrics"]["elapsed_seconds"] += 1
        db.execute(cases.update().values(outcome=outcome))
        assert propose(db, key) == first
        for status in ("approved", "rejected", "executed", "failed", "invalidated"):
            with db.begin_nested() as probe:
                db.execute(actions.update().values(status=status))
                assert propose(db, key) == Withheld.STALE
                probe.rollback()
        # Emulate a material source correction with owner-only fixture privileges.
        db.execute(cases.update().values(complaint={**row["complaint"], "text": "Both debits relate to one order."}))
        assert propose(db, key) == Withheld.STALE
        db.execute(actions.update().values(status="invalidated"))
        replacement = propose(db, key)
        assert isinstance(replacement, PendingProposal)
        assert replacement.id != first.id and replacement.version == 2
        assert replacement.evidence_digest != first.evidence_digest
        assert propose(db, key) == replacement
        assert db.scalar(select(func.count()).select_from(events)) == 2
        assert db.scalar(select(decisions.c.action_id)) is None


@pytest.mark.parametrize("development", [("S2", 0), ("S2", 2), ("F8", 0, True)], indirect=True)
def test_enriched_v5_registration(client, runtime, payload, development, provider):
    receipt = payload["complaint"]["receipts"][0]
    payload["complaint"]["clues"] = {"merchant_name": receipt["merchant_name"], "amount": receipt["amount"]}
    payload["complaint"]["payment_recognition"] = "recognized"
    response = client.post("/investigations", json=payload)
    assert response.status_code == 201
    row = record(runtime)
    assert row["outcome"]["version"] == "v5" and row["outcome"]["kind"] == "duplicate"
    assert response.json()["action"]["status"] == "pending"
    calls = provider.call_count
    assert client.get(response.headers["location"]).json() == response.json()
    assert provider.call_count == calls


@pytest.mark.parametrize("development", [("S2", 2)], indirect=True)
def test_paired_duplicate_with_conflicting_observation_cannot_register(client, payload):
    receipt = payload["complaint"]["receipts"][0]
    payload["complaint"].update(payment_recognition="recognized", observations=[{
        "source": "merchant", "kind": "payment_confirmed", "order_reference": "different-order",
        "observed_at": receipt["issued_at"],
    }])
    response = client.post("/investigations", json=payload)
    assert response.status_code == 201 and response.json()["action"] is None


@pytest.mark.parametrize("development", [("S2", 2)], indirect=True)
def test_paired_purchase_date_mismatch_cannot_register(client, payload):
    payload["complaint"].update(payment_recognition="recognized", clues={"purchase_date": "2020-01-01"})
    response = client.post("/investigations", json=payload)
    assert response.status_code == 201
    assert response.json()["action"] is None
    assert response.json()["result"]["outstanding_excess"] is None

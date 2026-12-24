import random
from dataclasses import asdict, fields
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import inspect

from scripts.generation import duplicates, failed_payments, refunds
from scripts.generation.common import BankingRecords, CustomerStatement, Receipt
from scripts.generation.failed_payments import CommunicationFailure, MerchantObservation

CUTOFF = datetime(2026, 1, 10, 12, 30, tzinfo=UTC)
ZERO = Decimal("0.00")


def rows(bank: BankingRecords):
    return (
        bank.customer, bank.card, bank.merchant, *bank.attempts, *bank.authorizations,
        *bank.clearings, *bank.reversals, *bank.refunds, *bank.disputes, *bank.entries,
    )


def snapshot(bank: BankingRecords) -> list[tuple]:
    return [
        (row.__tablename__, *(getattr(row, c.key) for c in inspect(row).mapper.columns))
        for row in rows(bank)
    ]


def test_replay_and_seed_variation() -> None:
    state = random.getstate()
    local = CUTOFF.astimezone(timezone(timedelta(hours=5, minutes=30)))
    first = failed_payments.generate_group(seed=42, reference_time=local)
    repeat = failed_payments.generate_group(seed=42, reference_time=CUTOFF)
    assert list(first.banking) == list(repeat.banking)
    for key, bank in first.banking.items():
        assert snapshot(bank) == snapshot(repeat.banking[key])
    assert first.evidence == repeat.evidence
    assert first.policies == repeat.policies
    assert first.answers == repeat.answers
    other = failed_payments.generate_group(seed=43, reference_time=CUTOFF)
    assert {b.attempts[0].amount for b in first.banking.values()} != {
        b.attempts[0].amount for b in other.banking.values()
    }
    assert random.getstate() == state
    with pytest.raises(ValueError, match="timezone-aware"):
        failed_payments.generate_group(seed=42, reference_time=CUTOFF.replace(tzinfo=None))


def test_independent_identifiers_and_duplicate_compatibility() -> None:
    ids = []
    references = []
    for group in (0, 1):
        for family in (duplicates, failed_payments, refunds):
            data = family.generate_group(seed=42, group=group, reference_time=CUTOFF)
            assert len(data.banking) == (9 if family is refunds else 8)
            ids.extend(data.banking)
            if family is refunds:
                # Include the unmatched external reference, excluding intentional
                # copies of references already present on banking records.
                for key, evidence in data.evidence.items():
                    bank_refs = {r.refund_reference for r in data.banking[key].refunds}
                    references.extend(
                        msg.refund_reference for msg in evidence
                        if isinstance(msg, refunds.MerchantMessage) and msg.refund_reference
                        and msg.refund_reference not in bank_refs
                    )
            for bank in data.banking.values():
                for row in rows(bank):
                    pk, = inspect(row).mapper.primary_key
                    ids.append(getattr(row, pk.key))
                # Multiple attempts may deliberately share an order within a case.
                references.extend({t.merchant_order_reference for t in bank.attempts
                                   if t.merchant_order_reference})
                references.extend(c.network_reference for c in bank.clearings)
                references.extend(r.refund_reference for r in bank.refunds)
                references.extend(d.dispute_reference for d in bank.disputes)
    assert all(isinstance(value, UUID) for value in ids)
    assert len(ids) == len(set(ids))
    assert len(references) == len(set(references))

    # Fixed pre-extraction fixture identities for the original duplicate generator.
    failed = failed_payments.generate_group(seed=42, reference_time=CUTOFF)
    assert {a.scenario: key.hex[:8] for key, a in failed.answers.items()} == {
        "F1": "a77ce123", "F2": "6843c56b", "F3": "d4731a02", "F4": "800befdb",
        "F5": "95fb17ce", "F6": "16dee1cd", "F7": "1e9eda47", "F8": "e42e4a53",
    }
    assert {b.attempts[0].amount for b in failed.banking.values()} == {Decimal("4760.37")}
    original = duplicates.generate_group(seed=42, reference_time=CUTOFF)
    assert {a.scenario: key.hex[:8] for key, a in original.answers.items()} == {
        "S1": "d111491d", "S2": "d7105dc2", "S3": "7ac4de29", "S4": "1e347e66",
        "S5": "8846854f", "S6": "6f89472c", "S7": "1fcc178e", "S8": "a20124e5",
    }
    assert {b.attempts[0].amount for b in original.banking.values()} == {Decimal("244.33")}


@pytest.mark.parametrize("seed", [0, 42, 87])
def test_independent_reconciliation_and_chronology(seed: int) -> None:
    data = failed_payments.generate_group(seed=seed, reference_time=CUTOFF)
    # Attempts, debit units, reversal credit units, net units, open hold units.
    expected = {
        "F1": (1, 0, 0, 0, 1), "F2": (1, 0, 0, 0, 1),
        "F3": (1, 1, 0, 1, 0), "F4": (1, 1, 1, 0, 0),
        "F5": (1, 1, 0, 1, 0), "F6": (1, 1, 0, 1, 0),
        "F7": (1, 1, 0, 1, 0), "F8": (2, 2, 0, 2, 0),
    }
    assert {a.scenario for a in data.answers.values()} == expected.keys()
    for key, bank in data.banking.items():
        answer = data.answers[key]
        scenario = answer.scenario
        attempts, debits, credits, net, holds = expected[scenario]
        unit = bank.attempts[0].amount
        assert isinstance(unit, Decimal) and unit > ZERO and unit.as_tuple().exponent == -2
        assert len(bank.attempts) == len(bank.authorizations) == attempts
        assert not bank.refunds and not bank.disputes
        assert bank.customer.customer_id == bank.card.customer_id
        assert bank.customer.created_at <= bank.card.issued_at
        for row in rows(bank):
            for column in inspect(row).mapper.columns:
                value = getattr(row, column.key)
                if isinstance(value, datetime):
                    assert value.utcoffset() is not None
                    if column.key != "expires_at":
                        assert value <= CUTOFF
                if column.key == "amount":
                    assert isinstance(value, Decimal) and value == unit

        clearings = {c.authorization_id: c for c in bank.clearings}
        assert len(clearings) == len(bank.clearings) == debits
        held = ZERO
        for tx, auth in zip(bank.attempts, bank.authorizations, strict=True):
            assert tx.card_id == bank.card.card_id and tx.merchant_id == bank.merchant.merchant_id
            assert tx.processing_status == ("UNKNOWN" if scenario == "F2" else "APPROVED")
            assert tx.transaction_id == auth.transaction_id
            assert bank.card.issued_at <= tx.initiated_at <= auth.requested_at < auth.authorized_at
            if auth.authorization_id not in clearings:
                assert auth.status == "APPROVED" and auth.released_at is None
                assert auth.expires_at > CUTOFF
                held += auth.amount
            else:
                clearing = clearings[auth.authorization_id]
                assert auth.status == "CAPTURED" and clearing.status == "ACCEPTED"
                assert clearing.transaction_id == tx.transaction_id
                debit, = [e for e in bank.entries if e.clearing_id == clearing.clearing_id]
                assert debit.direction == "DEBIT" and debit.transaction_id == tx.transaction_id
                assert auth.authorized_at <= clearing.received_at <= clearing.processed_at <= debit.posted_at

        assert len(bank.entries) == debits + credits
        gross = sum((e.amount for e in bank.entries if e.direction == "DEBIT"), ZERO)
        restored = sum((e.amount for e in bank.entries if e.direction == "CREDIT"), ZERO)
        assert gross == debits * unit == answer.posted
        assert restored == credits * unit == answer.reversal_credit
        assert gross - restored == net * unit == answer.net
        assert held == holds * unit == answer.held
        assert answer.refund_credit == ZERO
        if scenario != "F8":
            assert answer.obligation is None and answer.excess is None

        if scenario not in ("F4", "F5", "F6"):
            assert not bank.reversals
            continue
        reversal, = bank.reversals
        debit = bank.entries[0]
        assert reversal.clearing_id == debit.clearing_id and reversal.authorization_id is None
        assert reversal.transaction_id == debit.transaction_id
        assert debit.posted_at < reversal.initiated_at <= CUTOFF
        if scenario == "F4":
            credit = bank.entries[1]
            assert reversal.status == "COMPLETED" and credit.reversal_id == reversal.reversal_id
            assert credit.transaction_id == debit.transaction_id and credit.refund_id is None
            assert reversal.initiated_at <= reversal.completed_at <= credit.posted_at
        else:
            assert reversal.status == "PENDING" and reversal.completed_at is None
            assert not any(e.reversal_id for e in bank.entries)


def test_synthetic_window_uses_debit_posting_and_strict_boundary() -> None:
    data = failed_payments.generate_group(seed=42, reference_time=CUTOFF)
    assert {data.answers[k].scenario for k in data.policies} == {"F3", "F4", "F5", "F6"}
    for key, policy in data.policies.items():
        debit = data.banking[key].entries[0]
        deadline = policy.deadline(debit.posted_at)
        assert deadline == debit.posted_at + timedelta(hours=24)
        scenario = data.answers[key].scenario
        if scenario == "F6":
            assert deadline < CUTOFF and "Escalate" in data.answers[key].finding
        elif scenario == "F5":
            assert deadline == CUTOFF and data.answers[key].finding == "Recovery pending"
        else:
            assert deadline > CUTOFF


def test_external_observations_and_retry() -> None:
    data = failed_payments.generate_group(seed=42, reference_time=CUTOFF)
    for key, bank in data.banking.items():
        answer = data.answers[key]
        evidence = data.evidence[key]
        first = bank.attempts[0]
        if answer.scenario == "F1":
            assert not evidence
        elif answer.scenario == "F2":
            timeout, = evidence
            assert isinstance(timeout, CommunicationFailure) and "timed out" in timeout.event
            assert timeout.transaction_id == first.transaction_id
            assert bank.authorizations[0].authorized_at < timeout.observed_at <= CUTOFF
            assert "unknown" in answer.finding
        elif answer.scenario == "F8":
            receipt, retry = evidence
            assert isinstance(receipt, Receipt) and isinstance(retry, CustomerStatement)
            second = bank.attempts[1]
            assert retry.transaction_ids == (first.transaction_id, second.transaction_id)
            assert "again for the same order" in retry.text
            assert first.merchant_order_reference == second.merchant_order_reference == receipt.order_reference
            assert receipt.merchant_name == bank.merchant.merchant_name and receipt.currency == "INR"
            assert first.initiated_at < second.initiated_at < receipt.issued_at < retry.recorded_at <= CUTOFF
            assert receipt.amount == first.amount == answer.obligation
            assert sum(e.amount for e in bank.entries) - receipt.amount == first.amount == answer.excess
            assert "duplicate deduction" in answer.finding
        else:
            observation, = evidence
            assert isinstance(observation, MerchantObservation)
            assert observation.transaction_id == first.transaction_id
            assert bank.entries[0].posted_at < observation.observed_at <= CUTOFF
            if answer.scenario == "F7":
                assert observation.event == "FULFILMENT_FAILED"
                assert observation.order_reference == first.merchant_order_reference is not None
                assert first.processing_status == "APPROVED"
            else:
                assert observation.event == "CONFIRMATION_UNAVAILABLE"


def test_no_answers_or_policy_in_observable_records() -> None:
    data = failed_payments.generate_group(seed=42, reference_time=CUTOFF)
    assert data.banking.keys() == data.evidence.keys() == data.answers.keys()
    evidence_fields = {
        Receipt: {"merchant_name", "order_reference", "issued_at", "amount", "currency"},
        CustomerStatement: {"transaction_ids", "recorded_at", "text"},
        CommunicationFailure: {"transaction_id", "observed_at", "event"},
        MerchantObservation: {"transaction_id", "observed_at", "event", "order_reference"},
    }
    for key, bank in data.banking.items():
        assert {f.name for f in fields(bank)} == {
            "customer", "card", "merchant", "attempts", "authorizations", "clearings",
            "entries", "refunds", "reversals", "disputes",
        }
        visible = []
        for row in rows(bank):
            assert vars(row).keys() <= set(inspect(row).mapper.columns.keys()) | {"_sa_instance_state"}
            visible.extend(vars(row).values())
        for observation in data.evidence[key]:
            values = asdict(observation)
            assert values.keys() == evidence_fields[type(observation)]
            visible.extend(values.values())
        for value in visible:
            if isinstance(value, str):
                assert all(a.scenario not in value and a.finding not in value for a in data.answers.values())
                assert not any(word in value.lower() for word in ("escalate", "overdue", "compensation"))

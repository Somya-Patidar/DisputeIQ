import random
from dataclasses import asdict, fields
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import inspect

from app.db.base import Base
from app.db.models import LedgerEntry, Refund
from scripts.generation.common import BankingRecords, CustomerStatement, Receipt
from scripts.generation.refunds import (
    Dataset, MerchantMessage, distinct_refund_credits, generate_group,
)

CUTOFF = datetime(2026, 1, 10, 12, 30, tzinfo=UTC)
ZERO = Decimal("0.00")


def rows(bank: BankingRecords) -> tuple[Base, ...]:
    return (
        bank.customer, bank.card, bank.merchant, *bank.attempts, *bank.authorizations,
        *bank.clearings, *bank.refunds, *bank.reversals, *bank.entries, *bank.disputes,
    )


def snapshot(data: Dataset) -> dict:
    return {
        key: [(row.__tablename__, *(getattr(row, c.key) for c in inspect(row).mapper.columns))
              for row in rows(bank)]
        for key, bank in data.banking.items()
    }


def test_reproducibility() -> None:
    state = random.getstate()
    first = generate_group(seed=42, reference_time=CUTOFF)
    local = CUTOFF.astimezone(timezone(timedelta(hours=5, minutes=30)))
    again = generate_group(seed=42, reference_time=local)
    assert snapshot(first) == snapshot(again)
    assert first.evidence == again.evidence
    assert first.policies == again.policies
    assert first.answers == again.answers
    other = generate_group(seed=43, reference_time=CUTOFF)
    assert {a.purchase_amount for a in first.answers.values()} != {
        a.purchase_amount for a in other.answers.values()
    }
    assert random.getstate() == state
    with pytest.raises(ValueError, match="timezone-aware"):
        generate_group(seed=42, reference_time=CUTOFF.replace(tzinfo=None))


@pytest.mark.parametrize("seed", [0, 42, 87])
def test_purchase_links_refund_states_and_times(seed: int) -> None:
    data = generate_group(seed=seed, reference_time=CUTOFF)
    states = {
        "R1": [], "R2": ["PROCESSING"], "R3": ["POSTED"],
        "R4": ["POSTED", "POSTED"], "R5": ["FAILED"], "R6": ["ISSUER_RECEIVED"],
        "R7": ["POSTED"], "R8": [], "R9": [],
    }
    assert {a.scenario for a in data.answers.values()} == states.keys()
    for key, bank in data.banking.items():
        scenario = data.answers[key].scenario
        tx, = bank.attempts
        auth, = bank.authorizations
        clearing, = bank.clearings
        debit, = [entry for entry in bank.entries if entry.direction == "DEBIT"]
        assert tx.card_id == bank.card.card_id and bank.card.customer_id == bank.customer.customer_id
        assert tx.merchant_id == bank.merchant.merchant_id and tx.processing_status == "APPROVED"
        assert tx.transaction_id == auth.transaction_id == clearing.transaction_id == debit.transaction_id
        assert auth.authorization_id == clearing.authorization_id and auth.status == "CAPTURED"
        assert clearing.clearing_id == debit.clearing_id and clearing.status == "ACCEPTED"
        assert tx.amount == auth.amount == clearing.amount == debit.amount
        assert tx.initiated_at <= auth.requested_at <= auth.authorized_at <= clearing.received_at
        assert clearing.received_at <= clearing.processed_at <= debit.posted_at
        for row in rows(bank):
            for column in inspect(row).mapper.columns:
                value = getattr(row, column.key)
                if isinstance(value, datetime):
                    assert value.utcoffset() is not None and value <= CUTOFF
                if column.key == "amount":
                    assert isinstance(value, Decimal) and value > ZERO and value.as_tuple().exponent == -2
        assert [r.status for r in bank.refunds] == states[scenario]
        for refund in bank.refunds:
            assert refund.card_id == tx.card_id and refund.currency == tx.currency == "INR"
            assert refund.transaction_id == (None if scenario == "R7" else tx.transaction_id)
            assert debit.posted_at < refund.initiated_at <= refund.observed_at
            if refund.status in ("ISSUER_RECEIVED", "POSTED"):
                assert refund.initiated_at <= refund.issuer_received_at <= refund.observed_at
            else:
                assert refund.issuer_received_at is None
            if refund.status == "FAILED":
                assert refund.initiated_at < refund.failed_at <= refund.observed_at
                assert refund.failure_reason
            else:
                assert refund.failed_at is refund.failure_reason is None
            postings = [e for e in bank.entries if e.refund_id == refund.refund_id]
            if refund.status == "POSTED":
                credit, = postings
                assert credit.direction == "CREDIT" and credit.amount == refund.amount
                assert credit.transaction_id is credit.clearing_id is credit.reversal_id is None
                assert refund.issuer_received_at <= credit.posted_at <= CUTOFF
            else:
                assert not postings


@pytest.mark.parametrize("seed", [0, 42, 87])
def test_reconcile_from_evidence_and_ledger(seed: int) -> None:
    data = generate_group(seed=seed, reference_time=CUTOFF)
    for key, bank in data.banking.items():
        answer = data.answers[key]
        tx, = bank.attempts
        receipt, *messages = data.evidence[key]
        assert isinstance(receipt, Receipt) and receipt.order_reference == tx.merchant_order_reference
        assert receipt.amount == tx.amount == answer.purchase_amount
        assert receipt.merchant_name == bank.merchant.merchant_name
        assert tx.initiated_at < receipt.issued_at < bank.entries[0].posted_at
        approvals = [m.amount for m in messages if isinstance(m, MerchantMessage)
                     and m.event in ("APPROVED", "PROMISED")]
        entitlement = approvals[0] if approvals else None
        assert answer.entitlement == entitlement
        assert (entitlement is None) == (answer.scenario in ("R8", "R9"))
        sources = {r.refund_id: r for r in bank.refunds}
        gross = sum((e.amount for e in bank.entries if e.direction == "DEBIT"), ZERO)
        reversed_amount = sum((e.amount for e in bank.entries if e.reversal_id), ZERO)
        posted = [e for e in bank.entries if e.refund_id]
        linked = sum((e.amount for e in posted if sources[e.refund_id].transaction_id == tx.transaction_id), ZERO)
        unmatched = sum((e.amount for e in posted if sources[e.refund_id].transaction_id is None), ZERO)
        assert gross == tx.amount == answer.posted
        assert reversed_amount == answer.reversal_credit
        assert linked + unmatched == answer.refund_credit
        assert unmatched == answer.unmatched
        assert len(bank.entries) == 1 + len(posted) + int(answer.scenario == "R9")
        assert distinct_refund_credits(
            bank.entries * 2, bank.refunds, card_id=tx.card_id, transaction_id=tx.transaction_id,
        ) == (linked, unmatched)
        if answer.scenario == "R7":
            assert unmatched == tx.amount and linked == ZERO
            assert answer.attributable is answer.net is answer.outstanding is None
            continue
        assert unmatched == ZERO and answer.attributable == linked
        assert answer.net == gross - reversed_amount - linked
        if answer.scenario == "R9":
            reversal, = bank.reversals
            debit, credit = bank.entries
            assert not bank.refunds and linked == ZERO
            assert reversal.status == "COMPLETED" and reversal.clearing_id == debit.clearing_id
            assert reversal.reversal_id == credit.reversal_id and credit.direction == "CREDIT"
            assert debit.posted_at < reversal.initiated_at <= reversal.completed_at <= credit.posted_at
            assert gross == reversed_amount and answer.net == answer.outstanding == ZERO
        elif answer.scenario == "R8":
            assert answer.outstanding is None and "Manual review" in answer.finding
        else:
            assert not bank.reversals
            assert answer.outstanding == entitlement - linked
            if answer.scenario == "R4":
                first, second = posted
                assert first.entry_id != second.entry_id and first.refund_id != second.refund_id
                assert first.amount == second.amount
                assert ZERO < linked < entitlement < tx.amount
                assert answer.outstanding != tx.amount - linked
            elif answer.scenario == "R3":
                assert linked == entitlement and answer.outstanding == ZERO
            else:
                assert linked == ZERO and answer.outstanding == entitlement > ZERO


def test_evidence_and_private_answers() -> None:
    data = generate_group(seed=42, reference_time=CUTOFF)
    assert data.banking.keys() == data.evidence.keys() == data.answers.keys()
    allowed = {
        Receipt: {"merchant_name", "order_reference", "issued_at", "amount", "currency"},
        MerchantMessage: {"order_reference", "recorded_at", "event", "amount", "refund_reference"},
        CustomerStatement: {"transaction_ids", "recorded_at", "text"},
    }
    for key, bank in data.banking.items():
        scenario = data.answers[key].scenario
        tx, = bank.attempts
        assert {f.name for f in fields(bank)} == {
            "customer", "card", "merchant", "attempts", "authorizations", "clearings",
            "entries", "refunds", "reversals", "disputes",
        }
        visible = []
        for row in rows(bank):
            assert vars(row).keys() <= set(inspect(row).mapper.columns.keys()) | {"_sa_instance_state"}
            visible.extend(vars(row).values())
        for item in data.evidence[key]:
            values = asdict(item)
            assert values.keys() == allowed[type(item)]
            visible.extend(values.values())
            if not isinstance(item, Receipt):
                assert bank.entries[0].posted_at < item.recorded_at <= CUTOFF
            if isinstance(item, MerchantMessage):
                assert item.order_reference == tx.merchant_order_reference
        for value in visible:
            if isinstance(value, str):
                assert all(a.scenario not in value and a.finding not in value for a in data.answers.values())
        _, *messages = data.evidence[key]
        if scenario == "R1":
            promise, confirmation = messages
            assert promise.event == "PROMISED" and confirmation.event == "NOT_SUBMITTED"
            assert promise.recorded_at < confirmation.recorded_at
            assert promise.amount == confirmation.amount
        elif scenario == "R8":
            offer, claim = messages
            assert offer.event == "OFFERED" and offer.amount < tx.amount
            assert isinstance(claim, CustomerStatement) and claim.transaction_ids == (tx.transaction_id,)
            assert f"full INR {tx.amount:.2f}" in claim.text
        elif scenario == "R9":
            assert not messages
        else:
            approval, *submitted = messages
            assert approval.event == "APPROVED"
            for advice, refund in zip(submitted, bank.refunds, strict=True):
                assert advice.event == "SUBMITTED" and advice.amount == refund.amount
                assert approval.recorded_at < advice.recorded_at and advice.refund_reference
                if scenario == "R7":
                    assert advice.refund_reference != refund.refund_reference
                else:
                    assert advice.refund_reference == refund.refund_reference
                    assert advice.recorded_at == refund.initiated_at


def test_partial_credits_ignore_replays_and_unrelated_sources() -> None:
    data = generate_group(seed=42, reference_time=CUTOFF)
    cases = {data.answers[k].scenario: b for k, b in data.banking.items()}
    bank = cases["R4"]
    tx, = bank.attempts
    _, first, second = bank.entries
    # Same card, different purchase. This credit cannot settle the current claim.
    other = Refund(refund_id=UUID(int=1), transaction_id=UUID(int=2), card_id=tx.card_id)
    unrelated = LedgerEntry(entry_id=UUID(int=3), refund_id=other.refund_id,
                            amount=tx.amount, direction="CREDIT")
    replay = LedgerEntry(entry_id=first.entry_id, refund_id=first.refund_id,
                         amount=first.amount, direction="CREDIT")
    result = distinct_refund_credits(
        [first, replay, second, unrelated, *cases["R7"].entries, *cases["R9"].entries],
        [*bank.refunds, other, *cases["R7"].refunds],
        card_id=tx.card_id, transaction_id=tx.transaction_id,
    )
    assert result == (first.amount + second.amount, ZERO)


def test_synthetic_processing_window() -> None:
    data = generate_group(seed=42, reference_time=CUTOFF)
    (key, policy), = data.policies.items()
    assert data.answers[key].scenario == "R2"
    refund, = data.banking[key].refunds
    start = refund.initiated_at
    end = start + timedelta(hours=12)
    assert policy.deadline(start) == end
    assert start < CUTOFF < end and policy.within_window(start, CUTOFF)
    tick = timedelta(microseconds=1)
    assert not policy.within_window(start, start - tick)
    assert policy.within_window(start, start) and policy.within_window(start, end)
    assert not policy.within_window(start, end + tick)
    with pytest.raises(ValueError, match="timezone-aware"):
        policy.deadline(start.replace(tzinfo=None))

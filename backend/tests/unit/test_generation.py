import random
from dataclasses import asdict, fields
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import inspect

from app.db.base import Base
from scripts.generation.duplicates import BankingRecords, Dataset, generate_group

CUTOFF = datetime(2026, 1, 10, 18, tzinfo=timezone(timedelta(hours=5, minutes=30)))
ZERO = Decimal("0.00")


def rows(bank: BankingRecords) -> list[Base]:
    return [
        bank.customer, bank.card, bank.merchant, *bank.attempts, *bank.authorizations,
        *bank.clearings, *bank.entries,
    ]


def snapshot(dataset: Dataset) -> dict:
    # Transient ORM instances compare by identity. Compare all mapped fields instead.
    return {
        key: [
            (row.__tablename__, {c.key: getattr(row, c.key) for c in inspect(row).mapper.columns})
            for row in rows(bank)
        ]
        for key, bank in dataset.banking.items()
    }


def test_reproducible_without_global_random_state() -> None:
    state = random.getstate()
    first = generate_group(seed=42, reference_time=CUTOFF)
    again = generate_group(seed=42, reference_time=CUTOFF.astimezone(UTC))
    assert snapshot(first) == snapshot(again)
    assert first.receipts == again.receipts
    assert first.answers == again.answers
    other = generate_group(seed=43, reference_time=CUTOFF)
    assert next(iter(first.receipts.values()))[0].amount != next(iter(other.receipts.values()))[0].amount
    assert random.getstate() == state


def test_reference_time() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        generate_group(seed=42, reference_time=CUTOFF.replace(tzinfo=None))
    first = generate_group(seed=42, reference_time=CUTOFF)
    later = generate_group(seed=42, reference_time=CUTOFF + timedelta(days=1))
    for key, bank in first.banking.items():
        assert later.banking[key].attempts[0].initiated_at == (
            bank.attempts[0].initiated_at + timedelta(days=1)
        )


def test_independent_group_and_record_identifiers() -> None:
    identifiers = []
    references = []
    for group in range(4):
        data = generate_group(seed=42, reference_time=CUTOFF, group=group)
        assert len(data.banking) == 3
        identifiers.extend(data.banking)
        for key, bank in data.banking.items():
            for row in rows(bank):
                pk, = inspect(row).mapper.primary_key
                identifiers.append(getattr(row, pk.key))
            references.extend(r.order_reference for r in data.receipts[key])
            references.extend(c.network_reference for c in bank.clearings)
    assert all(isinstance(value, UUID) for value in identifiers)
    assert len(identifiers) == len(set(identifiers))
    assert len(references) == len(set(references))


def test_separate_evidence_and_private_answers() -> None:
    data = generate_group(seed=42, reference_time=CUTOFF)
    assert data.banking.keys() == data.receipts.keys() == data.answers.keys()
    assert {f.name for f in fields(BankingRecords)} == {
        "customer", "card", "merchant", "attempts", "authorizations", "clearings", "entries",
    }
    patterns = set()
    for key, bank in data.banking.items():
        first = bank.attempts[0]
        patterns.add((bank.merchant.merchant_name, first.amount, first.initiated_at))
        visible = []
        for row in rows(bank):
            assert vars(row).keys() <= set(inspect(row).mapper.columns.keys()) | {"_sa_instance_state"}
            visible.extend(vars(row).values())
        for receipt in data.receipts[key]:
            values = asdict(receipt)
            assert set(values) == {"merchant_name", "order_reference", "issued_at", "amount", "currency"}
            visible.extend(values.values())
        for answer in data.answers.values():
            assert all(
                answer.scenario not in value and answer.finding not in value
                for value in visible if isinstance(value, str)
            )
    assert len(patterns) == 1


@pytest.mark.parametrize("seed", [0, 42, 87])
def test_links_and_chronology(seed: int) -> None:
    data = generate_group(seed=seed, reference_time=CUTOFF)
    for key, bank in data.banking.items():
        for row in rows(bank):
            for column in inspect(row).mapper.columns:
                value = getattr(row, column.key)
                if not column.nullable:
                    assert value is not None
                if isinstance(value, datetime):
                    assert value.utcoffset() is not None and value <= CUTOFF
                if column.key == "amount":
                    assert isinstance(value, Decimal) and value > ZERO and value.as_tuple().exponent == -2
        assert bank.card.customer_id == bank.customer.customer_id
        assert bank.customer.created_at <= bank.card.issued_at
        receipts = {r.order_reference: r for r in data.receipts[key]}
        attempts = {t.transaction_id: t for t in bank.attempts}
        auths = {a.authorization_id: a for a in bank.authorizations}
        clearings = {c.clearing_id: c for c in bank.clearings}
        assert {a.transaction_id for a in auths.values()} == attempts.keys()
        assert {t.merchant_order_reference for t in attempts.values()} == receipts.keys()
        for auth in auths.values():
            tx = attempts[auth.transaction_id]
            receipt = receipts[tx.merchant_order_reference]
            assert tx.card_id == bank.card.card_id and tx.merchant_id == bank.merchant.merchant_id
            assert receipt.merchant_name == bank.merchant.merchant_name
            assert receipt.currency == tx.currency == "INR"
            assert receipt.amount == tx.amount == auth.amount
            assert tx.processing_status == "APPROVED"
            assert bank.card.issued_at <= tx.initiated_at <= auth.requested_at <= auth.authorized_at
            assert receipt.issued_at.utcoffset() is not None and receipt.issued_at <= CUTOFF
        assert {e.clearing_id for e in bank.entries} == clearings.keys()
        for entry in bank.entries:
            clearing = clearings[entry.clearing_id]
            auth = auths[clearing.authorization_id]
            assert clearing.status == "ACCEPTED" and auth.status == "CAPTURED"
            assert entry.transaction_id == clearing.transaction_id == auth.transaction_id
            assert entry.amount == clearing.amount == auth.amount
            assert auth.authorized_at <= clearing.received_at <= clearing.processed_at <= entry.posted_at
            assert entry.direction == "DEBIT" and entry.refund_id is entry.reversal_id is None


@pytest.mark.parametrize("seed", [0, 42, 87])
def test_independent_financial_reconciliation(seed: int) -> None:
    data = generate_group(seed=seed, reference_time=CUTOFF)
    assert {a.scenario for a in data.answers.values()} == {"S1", "S2", "S3"}
    for key, bank in data.banking.items():
        answer = data.answers[key]
        unit = bank.attempts[0].amount
        receipts = data.receipts[key]
        obligation = sum((r.amount for r in receipts), ZERO)
        posted = sum((e.amount for e in bank.entries), ZERO)
        captured = {c.authorization_id for c in bank.clearings if c.status == "ACCEPTED"}
        open_holds = [a for a in bank.authorizations if a.authorization_id not in captured]
        assert all(a.status == "APPROVED" and a.released_at is None and
                   (a.expires_at is None or a.expires_at > CUTOFF) for a in open_holds)
        held = sum((a.amount for a in open_holds), ZERO)
        assert len(bank.authorizations) == len(bank.attempts)
        assert len(bank.entries) == len(bank.clearings)
        if answer.scenario == "S1":
            assert (len(bank.attempts), len(captured), len(open_holds)) == (2, 1, 1)
            assert len(receipts) == len(bank.entries) == 1
            assert (posted, held, obligation) == (unit, unit, unit)
        elif answer.scenario == "S2":
            assert len(bank.attempts) == len(receipts) == len(captured) == 1
            assert len(bank.entries) == 2
            assert (posted, held, obligation) == (2 * unit, ZERO, unit)
        else:
            first, second = bank.attempts
            assert timedelta(0) < second.initiated_at - first.initiated_at < timedelta(minutes=3)
            assert len({r.order_reference for r in receipts}) == len(captured) == 2
            assert len(bank.entries) == 2
            assert (posted, held, obligation) == (2 * unit, ZERO, 2 * unit)
        assert (answer.posted, answer.held, answer.excess) == (posted, held, posted - obligation)

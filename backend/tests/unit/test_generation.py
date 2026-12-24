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
        *bank.clearings, *bank.reversals, *bank.refunds, *bank.disputes, *bank.entries,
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
    assert first.statements == again.statements
    assert first.answers == again.answers
    other = generate_group(seed=43, reference_time=CUTOFF)
    assert {r.amount for rs in first.receipts.values() for r in rs} != {
        r.amount for rs in other.receipts.values() for r in rs
    }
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
        assert len(data.banking) == 8
        identifiers.extend(data.banking)
        for key, bank in data.banking.items():
            for row in rows(bank):
                pk, = inspect(row).mapper.primary_key
                identifiers.append(getattr(row, pk.key))
            references.extend(r.order_reference for r in data.receipts[key])
            references.extend(c.network_reference for c in bank.clearings)
            references.extend(r.refund_reference for r in bank.refunds)
            references.extend(d.dispute_reference for d in bank.disputes)
    assert all(isinstance(value, str) and value.strip() for value in references)
    assert all(isinstance(value, UUID) for value in identifiers)
    assert len(identifiers) == len(set(identifiers))
    assert len(references) == len(set(references))


def test_separate_evidence_and_private_answers() -> None:
    data = generate_group(seed=42, reference_time=CUTOFF)
    assert data.banking.keys() == data.receipts.keys() == data.answers.keys()
    assert data.statements.keys() == data.banking.keys()
    assert {f.name for f in fields(BankingRecords)} == {
        "customer", "card", "merchant", "attempts", "authorizations", "clearings", "entries",
        "reversals", "refunds", "disputes",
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
        for statement in data.statements[key]:
            values = asdict(statement)
            assert set(values) == {"transaction_ids", "recorded_at", "text"}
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
                if column.key in ("amount", "disputed_amount"):
                    assert isinstance(value, Decimal) and value > ZERO and value.as_tuple().exponent == -2
        assert bank.card.customer_id == bank.customer.customer_id
        assert bank.customer.created_at <= bank.card.issued_at
        receipts = {r.order_reference: r for r in data.receipts[key]}
        attempts = {t.transaction_id: t for t in bank.attempts}
        auths = {a.authorization_id: a for a in bank.authorizations}
        clearings = {c.clearing_id: c for c in bank.clearings}
        assert {a.transaction_id for a in auths.values()} == attempts.keys()
        orders = {t.merchant_order_reference for t in attempts.values()}
        assert orders - {None} == receipts.keys()
        if data.answers[key].scenario not in ("S6", "S7"):
            assert None not in orders
        for auth in auths.values():
            tx = attempts[auth.transaction_id]
            assert tx.card_id == bank.card.card_id and tx.merchant_id == bank.merchant.merchant_id
            assert tx.currency == "INR" and tx.amount == auth.amount
            if tx.merchant_order_reference is not None:
                receipt = receipts[tx.merchant_order_reference]
                assert receipt.merchant_name == bank.merchant.merchant_name
                assert receipt.currency == tx.currency and receipt.amount == tx.amount
                assert receipt.issued_at.utcoffset() is not None and receipt.issued_at <= CUTOFF
            assert tx.processing_status == "APPROVED"
            assert bank.card.issued_at <= tx.initiated_at <= auth.requested_at <= auth.authorized_at
        debits = [e for e in bank.entries if e.direction == "DEBIT"]
        assert {e.clearing_id for e in debits} == clearings.keys()
        assert len(debits) == len(clearings)
        for entry in debits:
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
    assert {a.scenario for a in data.answers.values()} == {f"S{i}" for i in range(1, 9)}
    for key, bank in data.banking.items():
        answer = data.answers[key]
        scenario = answer.scenario
        unit = bank.attempts[0].amount
        receipts = data.receipts[key]
        obligation = sum((r.amount for r in receipts), ZERO) if not data.statements[key] else None
        debits = [e for e in bank.entries if e.direction == "DEBIT"]
        credits = [e for e in bank.entries if e.direction == "CREDIT"]
        assert len(debits) + len(credits) == len(bank.entries)
        posted = sum((e.amount for e in debits), ZERO)
        reversed_amount = sum((e.amount for e in credits if e.reversal_id), ZERO)
        refunded = sum((e.amount for e in credits if e.refund_id), ZERO)
        net = posted - reversed_amount - refunded
        excess = None if obligation is None else net - obligation
        captured = {c.authorization_id for c in bank.clearings if c.status == "ACCEPTED"}
        open_holds = [a for a in bank.authorizations if a.authorization_id not in captured]
        assert all(a.status == "APPROVED" and a.released_at is None and
                   (a.expires_at is None or a.expires_at > CUTOFF) for a in open_holds)
        held = sum((a.amount for a in open_holds), ZERO)
        assert len(bank.authorizations) == len(bank.attempts)
        assert len(credits) == int(scenario in ("S4", "S5"))
        assert len(bank.reversals) == int(scenario == "S4")
        assert len(bank.refunds) == int(scenario == "S5")
        assert len(bank.disputes) == int(scenario == "S8")
        assert reversed_amount == (unit if scenario == "S4" else ZERO)
        assert refunded == (unit if scenario == "S5" else ZERO)
        if scenario == "S1":
            assert (len(bank.attempts), len(captured), len(open_holds)) == (2, 1, 1)
            assert len(receipts) == len(bank.entries) == 1
            assert (posted, held, obligation) == (unit, unit, unit)
        elif scenario in ("S2", "S4", "S5", "S8"):
            assert len(bank.attempts) == len(receipts) == len(captured) == 1
            assert len(debits) == 2
            assert (posted, held, obligation) == (2 * unit, ZERO, unit)
            assert excess == (unit if scenario in ("S2", "S8") else ZERO)
        else:
            first, second = bank.attempts
            assert timedelta(0) < second.initiated_at - first.initiated_at < timedelta(minutes=3)
            assert first.amount == second.amount
            assert len(captured) == len(bank.entries) == 2
            assert (posted, held) == (2 * unit, ZERO)
            if scenario == "S3":
                assert len({r.order_reference for r in receipts}) == 2
                assert obligation == 2 * unit
            else:
                assert obligation is excess is None
        assert (answer.posted, answer.held, answer.excess) == (posted, held, excess)
        assert (answer.reversal_credit, answer.refund_credit) == (reversed_amount, refunded)
        assert (answer.net, answer.obligation) == (net, obligation)


def test_corrections_preserve_original_debits_and_link_credit_sources() -> None:
    data = generate_group(seed=42, reference_time=CUTOFF)
    for key, answer in data.answers.items():
        if answer.scenario not in ("S4", "S5"):
            continue
        bank = data.banking[key]
        purchase, = bank.attempts
        first, second, credit = bank.entries
        assert first.direction == second.direction == "DEBIT"
        assert first.entry_id != second.entry_id and first.clearing_id != second.clearing_id
        assert credit.direction == "CREDIT" and credit.clearing_id is None
        assert first.amount == second.amount == credit.amount == purchase.amount
        if answer.scenario == "S4":
            reversal, = bank.reversals
            assert credit.refund_id is None and credit.reversal_id == reversal.reversal_id
            assert reversal.authorization_id is None and reversal.clearing_id == second.clearing_id
            assert reversal.transaction_id == credit.transaction_id == purchase.transaction_id
            assert reversal.status == "COMPLETED" and reversal.amount == credit.amount
            assert second.posted_at <= reversal.initiated_at <= reversal.completed_at <= credit.posted_at
        else:
            refund, = bank.refunds
            assert credit.transaction_id is credit.reversal_id is None
            assert credit.refund_id == refund.refund_id
            assert refund.card_id == purchase.card_id and refund.transaction_id == purchase.transaction_id
            assert refund.status == "POSTED" and refund.currency == "INR" and refund.amount == credit.amount
            assert second.posted_at <= refund.initiated_at <= refund.issuer_received_at
            assert refund.issuer_received_at <= credit.posted_at <= refund.observed_at


def test_customer_evidence_and_unknown_obligations() -> None:
    data = generate_group(seed=42, reference_time=CUTOFF)
    for key, answer in data.answers.items():
        statements = data.statements[key]
        if answer.scenario not in ("S6", "S7"):
            assert not statements
            continue
        bank = data.banking[key]
        assert bank.card.status == "ACTIVE"
        first, second = bank.attempts
        earlier, later = statements
        assert bank.entries[-1].posted_at <= earlier.recorded_at <= later.recorded_at <= CUTOFF
        assert answer.obligation is None and answer.excess is None
        if answer.scenario == "S6":
            receipt, = data.receipts[key]
            assert first.merchant_order_reference == receipt.order_reference
            assert second.merchant_order_reference is None
            assert earlier.transaction_ids == (first.transaction_id,)
            assert later.transaction_ids == (second.transaction_id,)
            assert "I recognize" in earlier.text and "I do not recognize" in later.text
            assert "Potential unauthorized" in answer.finding and "urgently" in answer.finding
            assert "fraud" not in answer.finding.lower()
        else:
            assert not data.receipts[key]
            assert first.merchant_order_reference is second.merchant_order_reference is None
            assert earlier.transaction_ids == later.transaction_ids == (first.transaction_id, second.transaction_id)
            assert "one purchase" in earlier.text and "two purchases" in later.text
            assert "clarification" in answer.finding and "manual review" in answer.finding


def test_existing_dispute_is_active_and_linked() -> None:
    data = generate_group(seed=42, reference_time=CUTOFF)
    key, = [k for k, answer in data.answers.items() if answer.scenario == "S8"]
    bank = data.banking[key]
    dispute, = bank.disputes
    assert dispute.transaction_id == bank.attempts[0].transaction_id
    assert dispute.category == "DUPLICATE" and dispute.disputed_amount == bank.attempts[0].amount
    assert dispute.status in {"OPEN", "UNDER_REVIEW", "AWAITING_INFORMATION"}
    assert dispute.status == data.answers[key].dispute_status
    assert "without registering another" in data.answers[key].finding
    assert bank.entries[-1].posted_at <= dispute.opened_at <= CUTOFF
    assert dispute.closed_at is dispute.due_at is None

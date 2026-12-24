"""In-memory synthetic purchase records, merchant receipts and private answer keys."""

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from random import Random
from uuid import UUID

from app.db.models import Dispute, LedgerEntry, Refund

from .common import (
    MERCHANTS, BankingRecords, CustomerStatement, ExpectedOutcome, Receipt,
    _attempt, _id, _masters, _post, _reverse,
)


@dataclass
class Dataset:
    # Only offline generation and evaluation code should handle the entire dataset.
    banking: dict[UUID, BankingRecords] = field(default_factory=dict)
    receipts: dict[UUID, tuple[Receipt, ...]] = field(default_factory=dict)
    statements: dict[UUID, tuple[CustomerStatement, ...]] = field(default_factory=dict)
    answers: dict[UUID, ExpectedOutcome] = field(default_factory=dict)


def _refund(rng: Random, bank: BankingRecords, at: datetime) -> None:
    purchase = bank.attempts[0]
    refund = Refund(
        refund_id=_id(rng), card_id=purchase.card_id, transaction_id=purchase.transaction_id,
        refund_reference=_id(rng).hex, amount=purchase.amount, currency=purchase.currency,
        status="POSTED", initiated_at=at, issuer_received_at=at + timedelta(minutes=1),
        observed_at=at + timedelta(minutes=2),
    )
    bank.refunds.append(refund)
    bank.entries.append(LedgerEntry(
        entry_id=_id(rng), transaction_id=None, refund_id=refund.refund_id,
        direction="CREDIT", amount=refund.amount, posted_at=refund.observed_at,
    ))


def generate_group(*, seed: int, reference_time: datetime, group: int = 0) -> Dataset:
    """Generate eight independent cases. Increment group to replay a different set."""
    if reference_time.utcoffset() is None:
        raise ValueError("reference_time must be timezone-aware")
    rng = Random(f"{seed}:{group}")
    cutoff = reference_time.astimezone(UTC)
    start = cutoff - timedelta(hours=rng.randint(3, 18), minutes=rng.randrange(60))
    gap = timedelta(seconds=rng.randint(30, 150))
    clearing_time = start + timedelta(hours=2)
    amount = Decimal(rng.randint(10000, 500000)).scaleb(-2)
    zero = Decimal("0.00")
    merchant = rng.choice(MERCHANTS)
    dataset = Dataset()
    scenarios = ["S1", "S2", "S3"]
    rng.shuffle(scenarios)

    # Keep the original three cases on their existing random sequence.
    scenarios.extend(("S4", "S5", "S6", "S7", "S8"))
    follow_up = clearing_time + timedelta(minutes=15)
    for scenario in scenarios:
        key = _id(rng)
        bank = _masters(rng, merchant, start)
        order = None if scenario == "S7" else _id(rng).hex
        issued = start + timedelta(seconds=5)
        receipts = (Receipt(merchant, order, issued, amount),) if order else ()
        statements: tuple[CustomerStatement, ...] = ()
        first = _attempt(rng, bank, amount, order, start, captured=True)
        _post(rng, bank, first, clearing_time)

        if scenario == "S1":
            _attempt(rng, bank, amount, order, start + gap, captured=False)
            answer = ExpectedOutcome("S1", "Posted purchase and open hold", amount, amount, zero, amount)
        elif scenario in ("S3", "S6", "S7"):
            other = _id(rng).hex if scenario == "S3" else None
            second = _attempt(rng, bank, amount, other, start + gap, captured=True)
            _post(rng, bank, second, clearing_time + gap)
            if other:
                receipts += (Receipt(merchant, other, issued + gap, amount),)
                answer = ExpectedOutcome("S3", "Two separate purchases", amount * 2, zero, zero, amount * 2)
            elif scenario == "S6":
                statements = (
                    CustomerStatement((first.transaction_id,), follow_up, "I recognize this purchase."),
                    CustomerStatement((second.transaction_id,), follow_up, "I do not recognize this purchase."),
                )
                answer = ExpectedOutcome(
                    "S6", "Potential unauthorized activity. Escalate urgently for review.",
                    amount * 2, zero, None, None,
                )
            else:
                pair = (first.transaction_id, second.transaction_id)
                statements = (
                    CustomerStatement(pair, follow_up, "I made only one purchase at this shop."),
                    CustomerStatement(pair, follow_up + gap, "I made two purchases at this shop."),
                )
                answer = ExpectedOutcome(
                    "S7", "Request clarification or manual review.", amount * 2, zero, None, None,
                )
        else:
            # A second presentment of the same purchase, with no second order.
            _post(rng, bank, first, clearing_time + gap)
            if scenario == "S2":
                answer = ExpectedOutcome("S2", "Duplicate processing", amount * 2, zero, amount, amount)
            elif scenario == "S4":
                _reverse(rng, bank, follow_up)
                answer = ExpectedOutcome(
                    "S4", "Duplicate already reversed", amount * 2, zero, zero, amount,
                    reversal_credit=amount,
                )
            elif scenario == "S5":
                _refund(rng, bank, follow_up)
                answer = ExpectedOutcome(
                    "S5", "Duplicate already refunded", amount * 2, zero, zero, amount,
                    refund_credit=amount,
                )
            else:
                bank.disputes.append(Dispute(
                    dispute_id=_id(rng), transaction_id=first.transaction_id,
                    dispute_reference=_id(rng).hex, category="DUPLICATE",
                    disputed_amount=amount, status="UNDER_REVIEW", opened_at=follow_up,
                ))
                answer = ExpectedOutcome(
                    "S8", "Locate the existing dispute and return its status without registering another.",
                    amount * 2, zero, amount, amount, dispute_status="UNDER_REVIEW",
                )

        dataset.banking[key] = bank
        dataset.receipts[key] = receipts
        dataset.statements[key] = statements
        dataset.answers[key] = answer

    # Do not expose the scenario construction order through collection iteration.
    keys = sorted(dataset.banking)
    return Dataset(
        banking={key: dataset.banking[key] for key in keys},
        receipts={key: dataset.receipts[key] for key in keys},
        statements={key: dataset.statements[key] for key in keys},
        answers={key: dataset.answers[key] for key in keys},
    )

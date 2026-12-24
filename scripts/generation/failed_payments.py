"""In-memory failed-payment fixtures. No live policies or account operations."""

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from random import Random
from typing import Literal
from uuid import UUID

from .common import (
    MERCHANTS, POSTING_DELAY, BankingRecords, CustomerStatement, ExpectedOutcome, Receipt,
    _attempt, _id, _masters, _post, _reverse,
)


@dataclass(frozen=True)
class CommunicationFailure:
    transaction_id: UUID
    observed_at: datetime
    event: str = "Terminal timed out waiting for the authorization response."


@dataclass(frozen=True)
class MerchantObservation:
    transaction_id: UUID
    observed_at: datetime
    event: Literal["CONFIRMATION_UNAVAILABLE", "FULFILMENT_FAILED"]
    order_reference: str | None = None


@dataclass(frozen=True)
class SyntheticRecoveryPolicy:
    """Test-only elapsed time from the original debit. Equality is within the window."""

    window: timedelta = timedelta(hours=24)

    def deadline(self, posted_at: datetime) -> datetime:
        if posted_at.utcoffset() is None:
            raise ValueError("posted_at must be timezone-aware")
        return posted_at.astimezone(UTC) + self.window


Evidence = CommunicationFailure | MerchantObservation | Receipt | CustomerStatement


@dataclass
class Dataset:
    banking: dict[UUID, BankingRecords] = field(default_factory=dict)
    evidence: dict[UUID, tuple[Evidence, ...]] = field(default_factory=dict)
    policies: dict[UUID, SyntheticRecoveryPolicy] = field(default_factory=dict)
    answers: dict[UUID, ExpectedOutcome] = field(default_factory=dict)


def generate_group(*, seed: int, reference_time: datetime, group: int = 0) -> Dataset:
    """Generate one group with a random stream independent of duplicate fixtures."""
    if reference_time.utcoffset() is None:
        raise ValueError("reference_time must be timezone-aware")
    cutoff = reference_time.astimezone(UTC)
    rng = Random(f"failed-payments:{seed}:{group}")
    amount = Decimal(rng.randint(10000, 500000)).scaleb(-2)
    zero = Decimal("0.00")
    merchant = rng.choice(MERCHANTS)
    age = timedelta(hours=rng.randint(3, 18), minutes=rng.randrange(60))
    gap = timedelta(seconds=rng.randint(30, 150))
    policy = SyntheticRecoveryPolicy()
    data = Dataset()

    # Randomize the case order without embedding scenario names in identifiers.
    scenarios = ["F1", "F2", "F3", "F4", "F5", "F6", "F7", "F8"]
    rng.shuffle(scenarios)
    for scenario in scenarios:
        key = _id(rng)
        debit_age = age
        if scenario == "F5":
            debit_age = policy.window
        elif scenario == "F6":
            debit_age = policy.window + age
        clearing_at = cutoff - debit_age - POSTING_DELAY
        start = clearing_at - timedelta(hours=2)
        bank = _masters(rng, merchant, start)
        order = _id(rng).hex if scenario in ("F7", "F8") else None
        captured = scenario not in ("F1", "F2")
        first = _attempt(
            rng, bank, amount, order, start, captured=captured,
            processing_status="UNKNOWN" if scenario == "F2" else "APPROVED",
        )
        if captured:
            _post(rng, bank, first, clearing_at)
        else:
            first.expires_at = cutoff + timedelta(hours=6)

        follow_up = clearing_at + timedelta(minutes=15)
        evidence: tuple[Evidence, ...] = ()
        if scenario in ("F3", "F4", "F5", "F6"):
            data.policies[key] = policy
            evidence = (MerchantObservation(
                first.transaction_id, follow_up, "CONFIRMATION_UNAVAILABLE",
            ),)
        if scenario in ("F4", "F5", "F6"):
            _reverse(rng, bank, follow_up + gap, completed=scenario == "F4")

        if scenario == "F1":
            answer = ExpectedOutcome("F1", "Capture incomplete", zero, amount, None, None)
        elif scenario == "F2":
            evidence = (CommunicationFailure(first.transaction_id, start + timedelta(seconds=12)),)
            answer = ExpectedOutcome(
                "F2", "Communication lost after approval. Outcome unknown.", zero, amount, None, None,
            )
        elif scenario == "F3":
            answer = ExpectedOutcome(
                "F3", "Check recovery eligibility and timing.", amount, zero, None, None,
            )
        elif scenario == "F4":
            answer = ExpectedOutcome(
                "F4", "Debit restored by posted reversal", amount, zero, None, None,
                reversal_credit=amount,
            )
        elif scenario == "F5":
            answer = ExpectedOutcome("F5", "Recovery pending", amount, zero, None, None)
        elif scenario == "F6":
            answer = ExpectedOutcome(
                "F6", "Escalate under the synthetic recovery policy.", amount, zero, None, None,
            )
        elif scenario == "F7":
            evidence = (MerchantObservation(
                first.transaction_id, follow_up, "FULFILMENT_FAILED", order,
            ),)
            answer = ExpectedOutcome(
                "F7", "Investigate merchant fulfilment after payment success.", amount, zero, None, None,
            )
        else:
            assert order is not None
            second = _attempt(rng, bank, amount, order, start + gap, captured=True)
            _post(rng, bank, second, clearing_at + gap)
            evidence = (
                Receipt(merchant, order, start + gap + timedelta(seconds=5), amount),
                CustomerStatement(
                    (first.transaction_id, second.transaction_id), follow_up,
                    "I tried paying again for the same order. I only bought one item.",
                ),
            )
            answer = ExpectedOutcome(
                "F8", "Route to duplicate deduction investigation.", amount * 2, zero, amount, amount,
            )

        data.banking[key] = bank
        data.evidence[key] = evidence
        data.answers[key] = answer
    return data

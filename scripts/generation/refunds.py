"""In-memory refund fixtures with separate merchant evidence and private expectations."""

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from random import Random
from typing import Literal
from uuid import UUID

from app.db.models import LedgerEntry, Refund

from .common import (
    MERCHANTS, BankingRecords, CustomerStatement, Receipt,
    _attempt, _id, _masters, _post, _refund, _reverse,
)

ZERO = Decimal("0.00")


@dataclass(frozen=True)
class MerchantMessage:
    order_reference: str
    recorded_at: datetime
    event: Literal["PROMISED", "NOT_SUBMITTED", "APPROVED", "SUBMITTED", "OFFERED"]
    amount: Decimal
    refund_reference: str | None = None


@dataclass(frozen=True)
class SyntheticProcessingPolicy:
    """Test fixture only. The processing clock starts at merchant initiation."""

    window: timedelta = timedelta(hours=12)

    def deadline(self, initiated_at: datetime) -> datetime:
        if initiated_at.utcoffset() is None:
            raise ValueError("initiated_at must be timezone-aware")
        return initiated_at.astimezone(UTC) + self.window

    def within_window(self, initiated_at: datetime, as_of: datetime) -> bool:
        return initiated_at <= as_of <= self.deadline(initiated_at)


@dataclass(frozen=True)
class RefundOutcome:
    scenario: str
    finding: str
    purchase_amount: Decimal
    posted: Decimal
    entitlement: Decimal | None
    outstanding: Decimal | None
    attributable: Decimal | None = ZERO
    refund_credit: Decimal = ZERO  # All posted merchant credits on this card.
    unmatched: Decimal = ZERO
    reversal_credit: Decimal = ZERO

    @property
    def net(self) -> Decimal | None:
        """Purchase-level deduction when attribution is established."""
        if self.attributable is None:
            return None
        return self.posted - self.reversal_credit - self.attributable


@dataclass
class Dataset:
    banking: dict[UUID, BankingRecords] = field(default_factory=dict)
    evidence: dict[UUID, tuple[Receipt | MerchantMessage | CustomerStatement, ...]] = field(
        default_factory=dict
    )
    policies: dict[UUID, SyntheticProcessingPolicy] = field(default_factory=dict)
    answers: dict[UUID, RefundOutcome] = field(default_factory=dict)


def distinct_refund_credits(
    observations: Iterable[LedgerEntry], refunds: Iterable[Refund], *,
    card_id: UUID, transaction_id: UUID,
) -> tuple[Decimal, Decimal]:
    """Return confirmed linked and unallocated card totals for offline fixture checks."""
    sources = {r.refund_id: r for r in refunds if r.card_id == card_id}
    linked = unmatched = ZERO
    seen: set[UUID] = set()
    for entry in observations:
        if entry.entry_id in seen or entry.direction != "CREDIT" or entry.refund_id is None:
            continue
        seen.add(entry.entry_id)
        refund = sources.get(entry.refund_id)
        if refund is None:
            continue
        if refund.transaction_id == transaction_id:
            linked += entry.amount
        elif refund.transaction_id is None:
            unmatched += entry.amount
    return linked, unmatched


def generate_group(*, seed: int, reference_time: datetime, group: int = 0) -> Dataset:
    """Generate one independent case for each missing or partial refund scenario."""
    if reference_time.utcoffset() is None:
        raise ValueError("reference_time must be timezone-aware")
    cutoff = reference_time.astimezone(UTC)
    rng = Random(f"refunds:{seed}:{group}")
    # Five equal parts keep all partial amounts exact to the paise.
    part = Decimal(rng.randint(2000, 100000)).scaleb(-2)
    amount = part * 5
    merchant = rng.choice(MERCHANTS)
    initiated = cutoff - timedelta(hours=rng.randint(2, 9))
    approved = initiated - timedelta(hours=1)
    start = approved - timedelta(days=rng.randint(1, 5))
    data = Dataset()
    scenarios = [f"R{i}" for i in range(1, 10)]
    rng.shuffle(scenarios)
    for scenario in scenarios:
        key = _id(rng)
        bank = _masters(rng, merchant, start)
        order = _id(rng).hex
        auth = _attempt(rng, bank, amount, order, start, captured=True)
        _post(rng, bank, auth, start + timedelta(hours=2))
        receipt = Receipt(merchant, order, start + timedelta(seconds=5), amount)
        messages: list[MerchantMessage | CustomerStatement] = []

        if scenario == "R1":
            messages.extend((
                MerchantMessage(order, approved, "PROMISED", amount),
                MerchantMessage(order, cutoff, "NOT_SUBMITTED", amount),
            ))
            answer = RefundOutcome(
                "R1", "Merchant confirmed non-initiation", purchase_amount=amount,
                posted=amount, entitlement=amount, outstanding=amount,
            )
        elif scenario == "R8":
            messages.extend((
                MerchantMessage(order, approved, "OFFERED", part * 3),
                CustomerStatement(
                    (auth.transaction_id,), initiated,
                    f"The shop agreed to refund the full INR {amount:.2f}.",
                ),
            ))
            answer = RefundOutcome(
                "R8", "Manual review of conflicting claims", purchase_amount=amount,
                posted=amount, entitlement=None, outstanding=None,
            )
        elif scenario == "R9":
            _reverse(rng, bank, initiated)
            answer = RefundOutcome(
                "R9", "Original debit restored by reversal. No further recovery.",
                purchase_amount=amount, posted=amount, entitlement=None, outstanding=ZERO,
                reversal_credit=amount,
            )
        else:
            entitlement = part * 3 if scenario == "R4" else amount
            messages.append(MerchantMessage(order, approved, "APPROVED", entitlement))
            if scenario == "R2":
                _refund(rng, bank, initiated, status="PROCESSING")
                data.policies[key] = SyntheticProcessingPolicy()
                answer = RefundOutcome(
                    "R2", "Refund processing", purchase_amount=amount,
                    posted=amount, entitlement=amount, outstanding=amount,
                )
            elif scenario == "R3":
                _refund(rng, bank, initiated)
                answer = RefundOutcome(
                    "R3", "Refund credited", purchase_amount=amount, posted=amount,
                    entitlement=amount, outstanding=ZERO,
                    attributable=amount, refund_credit=amount,
                )
            elif scenario == "R4":
                _refund(rng, bank, initiated, amount=part)
                _refund(rng, bank, initiated + timedelta(minutes=30), amount=part)
                answer = RefundOutcome(
                    "R4", "Partial refund credited", purchase_amount=amount, posted=amount,
                    entitlement=entitlement, outstanding=part,
                    attributable=part * 2, refund_credit=part * 2,
                )
            elif scenario == "R5":
                _refund(rng, bank, initiated, status="FAILED")
                answer = RefundOutcome(
                    "R5", "Refund failed", purchase_amount=amount,
                    posted=amount, entitlement=amount, outstanding=amount,
                )
            elif scenario == "R6":
                _refund(rng, bank, initiated, status="ISSUER_RECEIVED")
                answer = RefundOutcome(
                    "R6", "Issuer receipt awaiting posting", purchase_amount=amount,
                    posted=amount, entitlement=amount, outstanding=amount,
                )
            else:
                # The reference on the merchant advice has no matching bank record.
                messages.append(MerchantMessage(order, initiated, "SUBMITTED", amount, _id(rng).hex))
                _refund(rng, bank, initiated + timedelta(minutes=20), matched=False)
                answer = RefundOutcome(
                    "R7", "Purchase attribution unresolved", purchase_amount=amount, posted=amount,
                    entitlement=amount, outstanding=None,
                    attributable=None, refund_credit=amount, unmatched=amount,
                )
            for refund in bank.refunds:
                if refund.transaction_id is not None:
                    messages.append(MerchantMessage(
                        order, refund.initiated_at, "SUBMITTED", refund.amount, refund.refund_reference,
                    ))

        data.banking[key] = bank
        data.evidence[key] = (receipt, *messages)
        data.answers[key] = answer
    return data

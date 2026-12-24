"""In-memory synthetic purchase records, merchant receipts and private answer keys."""

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from random import Random
from typing import Literal
from uuid import UUID

from app.db.models import (
    Authorization, Card, ClearingRecord, Customer, Dispute, LedgerEntry, Merchant,
    Refund, Reversal, Transaction,
)


@dataclass
class BankingRecords:
    customer: Customer
    card: Card
    merchant: Merchant
    attempts: list[Transaction] = field(default_factory=list)
    authorizations: list[Authorization] = field(default_factory=list)
    clearings: list[ClearingRecord] = field(default_factory=list)
    reversals: list[Reversal] = field(default_factory=list)
    refunds: list[Refund] = field(default_factory=list)
    disputes: list[Dispute] = field(default_factory=list)
    entries: list[LedgerEntry] = field(default_factory=list)


@dataclass(frozen=True)
class Receipt:
    merchant_name: str
    order_reference: str
    issued_at: datetime
    amount: Decimal
    currency: str = "INR"


@dataclass(frozen=True)
class CustomerStatement:
    transaction_ids: tuple[UUID, ...]
    recorded_at: datetime
    text: str


@dataclass(frozen=True)
class ExpectedOutcome:
    scenario: Literal["S1", "S2", "S3", "S4", "S5", "S6", "S7", "S8"]
    finding: str
    posted: Decimal  # Gross debits before any credits.
    held: Decimal
    excess: Decimal | None
    obligation: Decimal | None
    reversal_credit: Decimal = Decimal("0.00")
    refund_credit: Decimal = Decimal("0.00")
    dispute_status: str | None = None

    @property
    def net(self) -> Decimal:
        return self.posted - self.reversal_credit - self.refund_credit


@dataclass
class Dataset:
    # Only offline generation and evaluation code should handle the entire dataset.
    banking: dict[UUID, BankingRecords] = field(default_factory=dict)
    receipts: dict[UUID, tuple[Receipt, ...]] = field(default_factory=dict)
    statements: dict[UUID, tuple[CustomerStatement, ...]] = field(default_factory=dict)
    answers: dict[UUID, ExpectedOutcome] = field(default_factory=dict)


def _id(rng: Random) -> UUID:
    return UUID(int=rng.getrandbits(128), version=4)


def _masters(rng: Random, merchant_name: str, start: datetime) -> BankingRecords:
    first = rng.choice(("Ira", "Nikhil", "Dev", "Asha", "Meera", "Kiran"))
    last = rng.choice(("Rao", "Das", "Joshi", "Shah", "Nair", "Sen"))
    customer = Customer(
        customer_id=_id(rng), full_name=f"{first} {last}",
        created_at=start - timedelta(days=365),
    )
    card = Card(
        card_id=_id(rng), customer_id=customer.customer_id,
        last_four=f"{rng.randrange(10000):04d}", network="VISA", card_type="DEBIT",
        status="ACTIVE", issued_at=start - timedelta(days=180),
    )
    merchant = Merchant(merchant_id=_id(rng), merchant_name=merchant_name, country_code="IN")
    return BankingRecords(customer, card, merchant)


def _attempt(
    rng: Random, bank: BankingRecords, amount: Decimal, order: str | None,
    at: datetime, *, captured: bool
) -> Authorization:
    attempt = Transaction(
        transaction_id=_id(rng), card_id=bank.card.card_id, merchant_id=bank.merchant.merchant_id,
        merchant_order_reference=order, amount=amount,
        currency="INR", channel="POS", processing_status="APPROVED", initiated_at=at,
    )
    auth = Authorization(
        authorization_id=_id(rng), transaction_id=attempt.transaction_id,
        amount=attempt.amount, status="CAPTURED" if captured else "APPROVED",
        requested_at=at + timedelta(seconds=1), authorized_at=at + timedelta(seconds=2),
    )
    bank.attempts.append(attempt)
    bank.authorizations.append(auth)
    return auth


def _post(rng: Random, bank: BankingRecords, auth: Authorization, at: datetime) -> None:
    processed = at + timedelta(seconds=5)
    clearing = ClearingRecord(
        clearing_id=_id(rng), transaction_id=auth.transaction_id,
        authorization_id=auth.authorization_id, network_reference=_id(rng).hex,
        amount=auth.amount, status="ACCEPTED", received_at=at, processed_at=processed,
    )
    bank.clearings.append(clearing)
    bank.entries.append(LedgerEntry(
        entry_id=_id(rng), transaction_id=clearing.transaction_id,
        clearing_id=clearing.clearing_id, direction="DEBIT", amount=clearing.amount,
        posted_at=processed + timedelta(seconds=5),
    ))


def _reverse(rng: Random, bank: BankingRecords, at: datetime) -> None:
    clearing = bank.clearings[-1]
    reversal = Reversal(
        reversal_id=_id(rng), transaction_id=clearing.transaction_id,
        clearing_id=clearing.clearing_id, amount=clearing.amount, status="COMPLETED",
        initiated_at=at, completed_at=at + timedelta(minutes=1),
    )
    bank.reversals.append(reversal)
    bank.entries.append(LedgerEntry(
        entry_id=_id(rng), transaction_id=reversal.transaction_id,
        reversal_id=reversal.reversal_id, direction="CREDIT", amount=reversal.amount,
        posted_at=at + timedelta(minutes=2),
    ))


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
    merchant = rng.choice(("Amber Leaf Market", "Pebble Lane Stores", "Copper Kite Cafe"))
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

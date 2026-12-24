"""In-memory synthetic purchase records, merchant receipts and private answer keys."""

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from random import Random
from typing import Literal
from uuid import UUID

from app.db.models import (
    Authorization, Card, ClearingRecord, Customer, LedgerEntry, Merchant, Transaction,
)


@dataclass
class BankingRecords:
    customer: Customer
    card: Card
    merchant: Merchant
    attempts: list[Transaction] = field(default_factory=list)
    authorizations: list[Authorization] = field(default_factory=list)
    clearings: list[ClearingRecord] = field(default_factory=list)
    entries: list[LedgerEntry] = field(default_factory=list)


@dataclass(frozen=True)
class Receipt:
    merchant_name: str
    order_reference: str
    issued_at: datetime
    amount: Decimal
    currency: str = "INR"


@dataclass(frozen=True)
class ExpectedOutcome:
    scenario: Literal["S1", "S2", "S3"]
    finding: str
    posted: Decimal
    held: Decimal
    excess: Decimal


@dataclass
class Dataset:
    # Only offline generation and evaluation code should handle the entire dataset.
    banking: dict[UUID, BankingRecords] = field(default_factory=dict)
    receipts: dict[UUID, tuple[Receipt, ...]] = field(default_factory=dict)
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
    rng: Random, bank: BankingRecords, receipt: Receipt, at: datetime, *, captured: bool
) -> Authorization:
    attempt = Transaction(
        transaction_id=_id(rng), card_id=bank.card.card_id, merchant_id=bank.merchant.merchant_id,
        merchant_order_reference=receipt.order_reference, amount=receipt.amount,
        currency=receipt.currency, channel="POS", processing_status="APPROVED", initiated_at=at,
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


def generate_group(*, seed: int, reference_time: datetime, group: int = 0) -> Dataset:
    """Generate one independent trio. Change group for another trio with the same seed."""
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

    for scenario in scenarios:
        key = _id(rng)
        bank = _masters(rng, merchant, start)
        receipt = Receipt(merchant, _id(rng).hex, start + timedelta(seconds=5), amount)
        receipts = (receipt,)
        first = _attempt(rng, bank, receipt, start, captured=True)
        _post(rng, bank, first, clearing_time)

        if scenario == "S1":
            _attempt(rng, bank, receipt, start + gap, captured=False)
            answer = ExpectedOutcome("S1", "Posted purchase and open hold", amount, amount, zero)
        elif scenario == "S2":
            # A second presentment of the same purchase, with no second order.
            _post(rng, bank, first, clearing_time + gap)
            answer = ExpectedOutcome("S2", "Duplicate processing", amount * 2, zero, amount)
        else:
            other = Receipt(merchant, _id(rng).hex, receipt.issued_at + gap, amount)
            receipts = (receipt, other)
            second = _attempt(rng, bank, other, start + gap, captured=True)
            _post(rng, bank, second, clearing_time + gap)
            answer = ExpectedOutcome("S3", "Two separate purchases", amount * 2, zero, zero)

        dataset.banking[key] = bank
        dataset.receipts[key] = receipts
        dataset.answers[key] = answer
    return dataset

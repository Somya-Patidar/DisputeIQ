"""Shared in-memory banking fixtures and offline evaluation types."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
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
    scenario: Literal[
        "S1", "S2", "S3", "S4", "S5", "S6", "S7", "S8",
        "F1", "F2", "F3", "F4", "F5", "F6", "F7", "F8",
    ]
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


MERCHANTS = ("Amber Leaf Market", "Pebble Lane Stores", "Copper Kite Cafe")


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
    at: datetime, *, captured: bool, processing_status: Literal["APPROVED", "UNKNOWN"] = "APPROVED",
) -> Authorization:
    attempt = Transaction(
        transaction_id=_id(rng), card_id=bank.card.card_id, merchant_id=bank.merchant.merchant_id,
        merchant_order_reference=order, amount=amount,
        currency="INR", channel="POS", processing_status=processing_status, initiated_at=at,
    )
    auth = Authorization(
        authorization_id=_id(rng), transaction_id=attempt.transaction_id,
        amount=attempt.amount, status="CAPTURED" if captured else "APPROVED",
        requested_at=at + timedelta(seconds=1), authorized_at=at + timedelta(seconds=2),
    )
    bank.attempts.append(attempt)
    bank.authorizations.append(auth)
    return auth


POSTING_DELAY = timedelta(seconds=10)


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
        posted_at=at + POSTING_DELAY,
    ))


def _reverse(
    rng: Random, bank: BankingRecords, at: datetime, *, completed: bool = True
) -> None:
    clearing = bank.clearings[-1]
    reversal = Reversal(
        reversal_id=_id(rng), transaction_id=clearing.transaction_id,
        clearing_id=clearing.clearing_id, amount=clearing.amount,
        status="COMPLETED" if completed else "PENDING",
        initiated_at=at, completed_at=at + timedelta(minutes=1) if completed else None,
    )
    bank.reversals.append(reversal)
    if not completed:
        return
    bank.entries.append(LedgerEntry(
        entry_id=_id(rng), transaction_id=reversal.transaction_id,
        reversal_id=reversal.reversal_id, direction="CREDIT", amount=reversal.amount,
        posted_at=at + timedelta(minutes=2),
    ))


def _refund(
    rng: Random, bank: BankingRecords, at: datetime, *,
    amount: Decimal | None = None,
    status: Literal["PROCESSING", "POSTED", "FAILED", "ISSUER_RECEIVED"] = "POSTED",
    matched: bool = True,
) -> Refund:
    """Record one refund observation. Only a posting creates a ledger credit."""
    purchase = bank.attempts[0]
    received = at + timedelta(minutes=1) if status in ("ISSUER_RECEIVED", "POSTED") else None
    observed = at + timedelta(minutes=2)
    refund = Refund(
        refund_id=_id(rng), card_id=purchase.card_id,
        transaction_id=purchase.transaction_id if matched else None,
        refund_reference=_id(rng).hex, amount=purchase.amount if amount is None else amount,
        currency=purchase.currency, status=status, initiated_at=at,
        issuer_received_at=received, observed_at=observed,
        failed_at=observed if status == "FAILED" else None,
        failure_reason="Invalid routing reference" if status == "FAILED" else None,
    )
    bank.refunds.append(refund)
    if status == "POSTED":
        bank.entries.append(LedgerEntry(
            entry_id=_id(rng), transaction_id=None, refund_id=refund.refund_id,
            direction="CREDIT", amount=refund.amount, posted_at=observed,
        ))
    return refund

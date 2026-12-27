"""Offline orchestration. Only the evaluator may consume the complete dataset."""

from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from random import Random
from typing import Literal
from uuid import UUID

from app.db.base import Base
from app.db.models import BANKING_TABLES, Merchant

from . import duplicates, failed_payments, refunds
from .common import (
    BankingRecords, CustomerStatement, ExpectedOutcome, Receipt,
    _attempt, _id, _post, _refund,
)

CATALOG = (
    ("Pebble Lane Stores", "5399"), ("Amber Leaf Market", "5411"),
    ("Copper Kite Cafe", "5812"), ("Banyan Page Books", "5942"),
    ("Indigo Trail Sports", "5941"), ("Saffron Mill Foods", "5411"),
    ("Riverbend Kitchen", "5812"), ("Monsoon Thread", "5651"),
    ("Lotus Lane Apparel", "5651"), ("Cloud Bridge Electronics", "5732"),
    ("Silver Fern Books", "5942"), ("Tamarind Corner", "5399"),
)
FAMILIES = {"S": duplicates, "F": failed_payments, "R": refunds}
SCENARIOS = tuple(f"{family}{i}" for family in FAMILIES
                  for i in range(1, 10 if family == "R" else 9))
CHANNELS = ("POS", "ECOMMERCE")
Partition = Literal["development", "held_out"]
Evidence = failed_payments.Evidence | refunds.MerchantMessage
Policy = failed_payments.SyntheticRecoveryPolicy | refunds.SyntheticProcessingPolicy
Answer = ExpectedOutcome | refunds.RefundOutcome


@dataclass(frozen=True)
class Observation:
    source: Literal["customer", "merchant", "payment log"]
    recorded_at: datetime
    text: str


@dataclass(frozen=True)
class Complaint:
    customer_id: UUID
    text: str
    evidence: tuple[Receipt | refunds.MerchantMessage | Observation, ...]


@dataclass(frozen=True)
class Evaluation:
    group_id: UUID
    partition: Partition
    targets: tuple[UUID, ...]
    answer: Answer


@dataclass
class Dataset:
    banking: dict[str, list[Base]] = field(
        default_factory=lambda: {name: [] for name in BANKING_TABLES}
    )
    complaints: dict[UUID, Complaint] = field(default_factory=dict)
    policies: dict[UUID, Policy] = field(default_factory=dict)
    private: dict[UUID, Evaluation] = field(default_factory=dict, repr=False)


def _plan(seed: int, count: int, *, development_only: bool = False) -> list[tuple[str, UUID, Partition, int]]:
    """Assign whole groups before any wording or financial variation."""
    plan = []
    held = round(count / 5)
    for scenario in SCENARIOS:
        # Independent streams keep existing groups in the same split on resize.
        for partition, size in (("development", count - held), ("held_out", held)):
            if development_only and partition != "development":
                continue
            stream = Random(f"{seed}:{scenario}:{partition}")
            for i in range(size):
                plan.append((scenario, _id(stream), partition, i))
    Random(f"order:{seed}").shuffle(plan)
    return plan


def _canonical(
    scenario: str, rng: Random, cutoff: datetime,
) -> tuple[BankingRecords, list[Evidence], Policy | None, Answer]:
    # Use a separate canonical draw per case. Siblings from one draw otherwise
    # repeat amounts and timestamps across scenarios.
    offset = timedelta(seconds=rng.randrange(1, 6600))
    if scenario == "F5":
        # Move the canonical boundary case earlier in the processing window.
        offset = -timedelta(seconds=rng.randrange(0, 20 * 3600))
    source = FAMILIES[scenario[0]].generate_group(
        seed=rng.getrandbits(128), reference_time=cutoff - offset,
    )
    key = next(k for k, answer in source.answers.items() if answer.scenario == scenario)
    bank = source.banking[key]
    if isinstance(source, duplicates.Dataset):
        evidence = (*source.receipts[key], *source.statements[key])
        policy = None
    else:
        evidence = source.evidence[key]
        policy = source.policies.get(key)
    return bank, list(evidence), policy, source.answers[key]


def _second_attempt(bank: BankingRecords, rng: Random) -> None:
    """Keep the original order and receipt. Present the second debit via another attempt."""
    first = bank.attempts[0]
    at = bank.clearings.pop().received_at
    bank.entries.pop()
    retry = first.initiated_at + timedelta(seconds=rng.randint(25, 240))
    auth = _attempt(rng, bank, first.amount, first.merchant_order_reference, retry, captured=True)
    _post(rng, bank, auth, at)


def _partial(bank: BankingRecords, evidence: list[Evidence], answer: refunds.RefundOutcome,
             rng: Random, count: int) -> refunds.RefundOutcome:
    receipt, approval = evidence[:2]
    assert isinstance(receipt, Receipt) and isinstance(approval, refunds.MerchantMessage)
    at = bank.refunds[0].initiated_at
    bank.refunds.clear()
    bank.entries[:] = [e for e in bank.entries if e.refund_id is None]
    paise = int(receipt.amount * 100)
    due = rng.randint(paise // 3, paise - 1)
    paid = rng.randint(due // 4, due - 1)
    entitlement = Decimal(due).scaleb(-2)
    credited = Decimal(paid).scaleb(-2)
    evidence[:] = [receipt, replace(approval, amount=entitlement)]
    # Divide integer paise without rounding away a residual.
    each, remainder = divmod(paid, count)
    for i in range(count):
        part = Decimal(each + int(i < remainder)).scaleb(-2)
        refund = _refund(rng, bank, at, amount=part)
        evidence.append(refunds.MerchantMessage(
            receipt.order_reference, at, "SUBMITTED", part, refund.refund_reference,
        ))
        at += timedelta(minutes=rng.randint(5, 25))
    return replace(answer, entitlement=entitlement, attributable=credited,
                   refund_credit=credited, outstanding=entitlement - credited)


def _vary_times(bank: BankingRecords, evidence: list[Evidence], rng: Random) -> None:
    # Move the checkout and its immediate observations together. Keep posting
    # timestamps intact because they anchor the recovery windows.
    shift = timedelta(hours=2) - timedelta(seconds=rng.randint(900, 21600))
    for tx in bank.attempts:
        tx.initiated_at += shift
    for auth in bank.authorizations:
        auth.requested_at += shift
        auth.authorized_at += shift
    for i, item in enumerate(evidence):
        if isinstance(item, Receipt):
            evidence[i] = replace(item, issued_at=item.issued_at + shift)
        elif isinstance(item, failed_payments.CommunicationFailure):
            evidence[i] = replace(item, observed_at=item.observed_at + shift)


def _complaint(bank: BankingRecords, evidence: list[Evidence], family: str, rng: Random) -> Complaint:
    first = bank.attempts[0]
    detail = f"INR {first.amount:.2f} at {bank.merchant.merchant_name} on {first.initiated_at:%Y-%m-%d}"
    wording = {
        "S": ("My balance seems to have gone down twice.", "I see two deductions for this purchase.",
              "Could you check why I was charged twice?"),
        "F": ("Checkout seemed to fail but my balance went down.",
              "I saw a payment error and a deduction.", "The payment didn't go through as expected. Was I charged?"),
        "R": ("I am waiting for my money back.", "Can you check how much has been returned?",
              "I can't account for the refund on this purchase."),
    }
    text = rng.choice(wording[family]) + " " + detail
    items = []
    for item in evidence:
        if isinstance(item, Receipt):
            items.append(replace(item, merchant_name=bank.merchant.merchant_name))
        elif isinstance(item, CustomerStatement):
            # Replace internal joins with the customer's description of the payment.
            words = item.text
            if len(item.transaction_ids) == 1 and len(bank.attempts) == 2:
                tx = next(t for t in bank.attempts if t.transaction_id == item.transaction_ids[0])
                words = f"{tx.initiated_at:%H:%M:%S} UTC. {words}"
            if rng.getrandbits(1):
                words = words.replace("I recognize", "I remember making").replace(
                    "I do not recognize", "I don't remember making"
                ).replace("I tried paying again", "I retried the payment").replace(
                    "I made", "I remember making"
                ).replace("The shop agreed to refund", "I was promised a refund of")
            items.append(Observation("customer", item.recorded_at, words))
        elif isinstance(item, failed_payments.CommunicationFailure):
            words = rng.choice(("Authorization response timed out.", "Response timeout at checkout."))
            items.append(Observation("payment log", item.observed_at, words))
        elif isinstance(item, failed_payments.MerchantObservation):
            if item.event == "FULFILMENT_FAILED":
                words = rng.choice(("Order could not be fulfilled.", "Order fulfilment failed."))
                words += f" Order {item.order_reference}."
            else:
                words = rng.choice(("No confirmation available.", "Payment confirmation unavailable."))
            items.append(Observation("merchant", item.observed_at, words))
        else:
            items.append(item)
    return Complaint(bank.customer.customer_id, text, tuple(items))


def _history(bank: BankingRecords, catalog: list[Merchant], rng: Random,
             cutoff: datetime, count: int) -> None:
    first = bank.attempts[0]
    # Some pairs repeat a merchant and amount but have distinct orders on different days.
    repeat = rng.choice(catalog)
    repeat_amount = Decimal(rng.randint(10000, 500000)).scaleb(-2)
    recent = rng.random() < 0.5
    repeat_visits = rng.random() < 0.6
    days = rng.sample(range(1, max(60, count + 1)), count)
    for i, day in enumerate(days):
        paired = i < 2 and repeat_visits
        merchant = repeat if paired else rng.choice(catalog)
        amount = repeat_amount if paired else Decimal(rng.randint(10000, 500000)).scaleb(-2)
        if i == 2 and rng.random() < 0.65:
            merchant = bank.merchant
            amount = first.amount + Decimal(rng.choice((-1, 1)) * rng.randint(1, 499)).scaleb(-2)
        start = cutoff - timedelta(days=day, seconds=rng.randrange(86400))
        delay = timedelta(seconds=rng.randint(900, 21600))
        if recent and i == 0:
            start = cutoff - timedelta(minutes=rng.randint(18, 50))
            delay = timedelta(seconds=rng.randint(900, 1000))
        elif abs(start - first.initiated_at) < timedelta(hours=6):
            start -= timedelta(days=60)
        order = _id(rng).hex if paired or rng.getrandbits(1) else None
        auth = _attempt(rng, bank, amount, order, start, captured=True)
        tx = bank.attempts[-1]
        tx.merchant_id = merchant.merchant_id
        tx.channel = rng.choice(CHANNELS)
        _post(rng, bank, auth, start + delay)


def generate_dataset(*, seed: int, reference_time: datetime, cases_per_scenario: int = 20,
                     history_min: int = 3, history_max: int = 10,
                     development_only: bool = False) -> Dataset:
    """Build an in-memory, partitioned evaluation set without opening a database."""
    if reference_time.utcoffset() is None:
        raise ValueError("reference_time must be timezone-aware")
    if cases_per_scenario < 1 or not 0 <= history_min <= history_max:
        raise ValueError("Expected positive case count and ordered, nonnegative history bounds")
    cutoff = reference_time.astimezone(UTC)
    plan = _plan(seed, cases_per_scenario, development_only=development_only)
    result = Dataset()
    rng = Random(f"catalog:{seed}")
    catalog = [Merchant(merchant_id=_id(rng), merchant_name=name, merchant_category_code=code,
                        country_code="IN") for name, code in CATALOG]
    result.banking["merchants"].extend(catalog)
    for scenario, group, partition, index in plan:
        rng = Random(group.int)
        key = _id(rng)
        bank, evidence, policy, answer = _canonical(scenario, rng, cutoff)
        if scenario == "S2" and index % 2:
            _second_attempt(bank, rng)
        if scenario == "R4":
            assert isinstance(answer, refunds.RefundOutcome)
            answer = _partial(bank, evidence, answer, rng, 2 + index % 3)
        _vary_times(bank, evidence, rng)
        bank.merchant = rng.choice(catalog)
        first = rng.choice(("Ira", "Nikhil", "Dev", "Asha", "Meera", "Kiran", "Riya", "Ravi",
                            "Aditi", "Sana", "Anil", "Vikram", "Maya", "Tara", "Priya", "Samir"))
        last = rng.choice(("Rao", "Sen", "Nair", "Shah", "Das", "Singh", "Joshi", "Bose",
                           "Verma", "Kapoor", "Jain", "Gupta", "Patil", "Reddy", "Kumar", "Sharma"))
        bank.customer.full_name = f"{first} {last}"
        channel = rng.choice(CHANNELS)
        for tx in bank.attempts:
            tx.channel = channel
            tx.merchant_id = bank.merchant.merchant_id
            # Preserve shared purchase references. A matched bank refund can
            # also link the merchant advice through its refund reference.
            if scenario in ("R2", "R3", "R4", "R5", "R6") and rng.getrandbits(1):
                tx.merchant_order_reference = None
                continue
            if tx.merchant_order_reference is None and scenario not in ("S6", "S7") and rng.getrandbits(1):
                tx.merchant_order_reference = _id(rng).hex
        targets = tuple(t.transaction_id for t in bank.attempts)
        result.private[key] = Evaluation(group, partition, targets, answer)
        result.complaints[key] = _complaint(bank, evidence, scenario[0], rng)
        if policy is not None:
            result.policies[key] = policy
        bank.card.issued_at = cutoff - timedelta(days=history_max + rng.randint(140, 800))
        bank.customer.created_at = bank.card.issued_at - timedelta(days=rng.randint(1, 365))
        _history(bank, catalog, rng, cutoff, rng.randint(history_min, history_max))
        for row in (bank.customer, bank.card, *bank.attempts, *bank.authorizations,
                    *bank.clearings, *bank.entries, *bank.refunds, *bank.reversals, *bank.disputes):
            result.banking[row.__tablename__].append(row)

    shuffle = Random(f"rows:{seed}")
    for table in result.banking.values():
        shuffle.shuffle(table)
    return result

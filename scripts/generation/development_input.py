"""Emit one development input as JSON for a trusted offline consumer."""

import argparse
from decimal import Decimal
from uuid import UUID

from app.investigations.contracts import (
    Complaint, InvestigationContext, InvestigationInput, Receipt,
)

from .common import Receipt as GeneratedReceipt
from .dataset import Dataset, generate_dataset
from .load import CUTOFF, OPTIONS, approved_dataset
from .validate import fingerprint

# Development streams from the approved snapshot, shuffled without evaluation groups.
DEVELOPMENT_BASELINE = "3c1851fa9024e974500dd6f00aa8c11d212344b9839da8ce8c02bc577ffc00b8"

# Simulated employee for local development only. This is not authentication.
EMPLOYEE_ID = UUID("436b20fe-9121-4d81-9878-a148655060fc")


def _project(data: Dataset, key: UUID) -> InvestigationInput:
    if data.private[key].partition != "development":
        raise ValueError("Expected development membership")
    source = data.complaints[key]
    if len(source.evidence) != 1 or not isinstance(source.evidence[0], GeneratedReceipt):
        raise ValueError("Expected a single receipt")
    evidence = source.evidence[0]
    cards = {c.card_id for c in data.banking["cards"] if c.customer_id == source.customer_id}
    merchants = {m.merchant_id for m in data.banking["merchants"]
                 if m.merchant_name == evidence.merchant_name}
    matches = sum(
        t.card_id in cards and t.merchant_id in merchants
        and t.merchant_order_reference == evidence.order_reference
        and t.amount == evidence.amount and t.currency == evidence.currency
        and t.initiated_at <= evidence.issued_at
        for t in data.banking["transactions"]
    )
    if matches != 1:
        raise ValueError("Cannot verify a unique customer and receipt association")

    receipt = Receipt(
        merchant_name=evidence.merchant_name, order_reference=evidence.order_reference,
        issued_at=evidence.issued_at, amount=evidence.amount, currency=evidence.currency,
    )
    return InvestigationInput(
        context=InvestigationContext(
            customer_id=source.customer_id, employee_id=EMPLOYEE_ID, effective_at=CUTOFF,
        ),
        complaint=Complaint(text=source.text, receipts=(receipt,)),
    )


def development_input(*, development_only: bool = False) -> InvestigationInput:
    if development_only:
        data = generate_dataset(seed=42, development_only=True, **OPTIONS)
        if fingerprint(data) != DEVELOPMENT_BASELINE:
            raise ValueError("Development baseline mismatch")
    else:
        data = approved_dataset()
    # Locate the reviewed fixture by observable receipt details alone.
    keys = [
        key for key, case in data.private.items()
        if case.partition == "development" and any(
            isinstance(item, GeneratedReceipt) and item.merchant_name == "Copper Kite Cafe"
            and item.amount == Decimal("672.63") for item in data.complaints[key].evidence
        )
    ]
    if len(keys) != 1:
        raise ValueError("Expected exactly one matching development complaint")
    return _project(data, keys[0])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--development-only", action="store_true")
    args = parser.parse_args()
    print(development_input(development_only=args.development_only).model_dump_json())

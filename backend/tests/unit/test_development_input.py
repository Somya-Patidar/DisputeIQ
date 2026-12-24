from dataclasses import replace
from decimal import Decimal
from uuid import UUID

import pytest

from app.db.models import Transaction
from app.investigations.contracts import InvestigationInput
from scripts.generation import development_input as adapter, load
from scripts.generation.dataset import Dataset


@pytest.fixture(scope="module")
def baseline() -> Dataset:
    return load.approved_dataset()


@pytest.fixture
def selection(baseline: Dataset, monkeypatch: pytest.MonkeyPatch) -> tuple[Dataset, UUID]:
    """Give each selection test its own mappings. Shared rows remain read-only."""
    data = replace(baseline, complaints=baseline.complaints.copy(), banking=baseline.banking.copy())
    monkeypatch.setattr(adapter, "approved_dataset", lambda: data)
    customer = adapter.development_input().context.customer_id
    key, = [k for k, c in data.complaints.items() if c.customer_id == customer]
    return data, key


def test_no_matching_development_complaint(selection: tuple[Dataset, UUID]) -> None:
    data, key = selection
    data.complaints[key] = replace(data.complaints[key], evidence=())
    with pytest.raises(ValueError, match="exactly one matching development complaint"):
        adapter.development_input()


def test_multiple_matching_development_complaints(selection: tuple[Dataset, UUID]) -> None:
    data, key = selection
    other = next(k for k, v in data.private.items() if k != key and v.partition == "development")
    data.complaints[other] = replace(data.complaints[other], evidence=data.complaints[key].evidence)
    with pytest.raises(ValueError, match="exactly one matching development complaint"):
        adapter.development_input()


def test_competing_held_out_receipt_is_ignored(selection: tuple[Dataset, UUID]) -> None:
    data, key = selection
    other = next(k for k, v in data.private.items() if v.partition == "held_out")
    data.complaints[other] = replace(data.complaints[other], evidence=data.complaints[key].evidence)
    item = adapter.development_input()
    assert item.context.customer_id == data.complaints[key].customer_id
    assert item.complaint.text == data.complaints[key].text


def test_multiple_matching_banking_associations(selection: tuple[Dataset, UUID]) -> None:
    data, key = selection
    receipt, = data.complaints[key].evidence
    transactions = data.banking["transactions"]
    original, = [t for t in transactions if t.merchant_order_reference == receipt.order_reference]
    values = {c.key: getattr(original, c.key) for c in Transaction.__table__.columns}
    duplicate = Transaction(**{**values, "transaction_id": UUID(int=1)})
    data.banking["transactions"] = [*transactions, duplicate]
    with pytest.raises(ValueError, match="unique customer and receipt association"):
        adapter.development_input()


def test_development_projection(baseline: Dataset, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(adapter, "approved_dataset", lambda: baseline)
    item = adapter.development_input()
    serialized = item.model_dump_json()
    assert adapter.development_input().model_dump_json() == serialized
    assert InvestigationInput.model_validate_json(serialized) == item
    key, = [k for k, c in baseline.complaints.items() if c.customer_id == item.context.customer_id]
    assert baseline.private[key].partition == "development"
    assert item.context.effective_at == load.CUTOFF
    assert item.complaint.text == baseline.complaints[key].text
    receipt, = item.complaint.receipts
    original, = baseline.complaints[key].evidence
    assert receipt.merchant_name == "Copper Kite Cafe"
    assert receipt.amount == Decimal("672.63")
    assert receipt.order_reference == original.order_reference
    assert receipt.issued_at == original.issued_at
    payload = item.model_dump(mode="json")
    assert set(payload) == {"context", "complaint"}
    assert set(payload["context"]) == {"customer_id", "employee_id", "effective_at"}
    assert set(payload["complaint"]) == {"text", "receipts"}
    assert set(payload["complaint"]["receipts"][0]) == {
        "merchant_name", "order_reference", "amount", "issued_at", "currency",
    }
    case = baseline.private[key]
    for identifier in (key, case.group_id, *case.targets):
        assert str(identifier) not in serialized and identifier.hex not in serialized
    assert case.answer.scenario not in serialized and case.answer.finding not in serialized


def test_reject_held_out_before_reading_complaint(baseline: Dataset) -> None:
    key = next(k for k, v in baseline.private.items() if v.partition == "held_out")
    with pytest.raises(ValueError, match="development membership"):
        adapter._project(replace(baseline, complaints={}), key)


def test_wrong_customer(baseline: Dataset, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(adapter, "approved_dataset", lambda: baseline)
    item = adapter.development_input()
    key = next(k for k, c in baseline.complaints.items() if c.customer_id == item.context.customer_id)
    other = next(c.customer_id for k, c in baseline.complaints.items()
                 if k != key and baseline.private[k].partition == "development")
    changed = replace(baseline.complaints[key], customer_id=other)
    corrupted = replace(baseline, complaints={key: changed})
    with pytest.raises(ValueError, match="customer and receipt"):
        adapter._project(corrupted, key)


def test_fingerprint_mismatch(baseline: Dataset, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(load, "generate_dataset", lambda **kwargs: baseline)
    monkeypatch.setattr(load, "BASELINE", "different")
    with pytest.raises(load.DatabaseGuardError, match="reviewed baseline"):
        adapter.development_input()

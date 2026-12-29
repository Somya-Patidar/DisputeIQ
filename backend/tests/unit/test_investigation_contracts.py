from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

import pytest
from pydantic import ValidationError

from app.investigations.contracts import (
    Complaint, InvestigationContext, InvestigationInput, InvestigationResult, Receipt,
)
from app.investigations.projection import ComplaintContext

LOCAL = datetime(2026, 2, 1, 9, tzinfo=timezone(timedelta(hours=5, minutes=30)))
CONTEXT = dict(customer_id=UUID(int=1), employee_id=UUID(int=2), effective_at=LOCAL)
RECEIPT = dict(merchant_name="Example Shop", order_reference="order-1",
               issued_at=LOCAL, amount="123.40", currency="INR")


def test_valid_input_normalizes_times_and_preserves_money() -> None:
    item = InvestigationInput(
        context=InvestigationContext(**CONTEXT),
        complaint=Complaint(text="  Charged twice. ", receipts=(Receipt(**RECEIPT),)),
    )
    assert item.complaint.text == "Charged twice."
    receipt, = item.complaint.receipts
    assert receipt.issued_at == item.context.effective_at == datetime(2026, 2, 1, 3, 30, tzinfo=UTC)
    assert receipt.issued_at.tzinfo is item.context.effective_at.tzinfo is UTC
    assert isinstance(receipt.amount, Decimal) and receipt.amount == Decimal("123.40")
    assert receipt.model_dump(mode="json")["amount"] == "123.40"
    assert InvestigationInput.model_validate_json(item.model_dump_json()) == item
    assert Complaint(text="No receipt available").receipts == ()


def test_nested_receipt_and_collection_are_immutable() -> None:
    receipts = [Receipt(**RECEIPT)]
    complaint = Complaint.model_validate({"text": "Charged twice", "receipts": receipts})
    receipts.clear()
    assert isinstance(complaint.receipts, tuple)
    receipt, = complaint.receipts
    with pytest.raises(ValidationError) as error:
        receipt.amount = Decimal("1.00")
    assert error.value.errors()[0]["type"] == "frozen_instance"
    with pytest.raises(ValidationError) as error:
        complaint.receipts = ()
    assert error.value.errors()[0]["type"] == "frozen_instance"
    assert complaint.receipts[0].amount == Decimal("123.40")


@pytest.mark.parametrize("text", ["", " \n\t "])
def test_blank_complaint(text: str) -> None:
    with pytest.raises(ValidationError):
        Complaint(text=text)


@pytest.mark.parametrize("key,value", [
    ("customer_id", UUID(int=3)), ("employee_id", UUID(int=4)),
    ("effective_at", LOCAL + timedelta(days=1)), ("context", CONTEXT),
    ("transaction_id", UUID(int=5)), ("expected_action", "approve"), ("extra", True),
])
def test_complaint_cannot_set_scope_or_private_fields(key: str, value: object) -> None:
    with pytest.raises(ValidationError) as error:
        InvestigationInput.model_validate({
            "context": CONTEXT, "complaint": {"text": "Charged twice", key: value},
        })
    assert error.value.errors()[0]["loc"] == ("complaint", key)
    assert error.value.errors()[0]["type"] == "extra_forbidden"


@pytest.mark.parametrize("amount", [
    0, "-0.01", "0.001", "123.450", "1000000000000.00", 0.1, True,
    "NaN", "Infinity", "-Infinity", "invalid",
])
def test_reject_invalid_amount(amount: object) -> None:
    with pytest.raises(ValidationError):
        Receipt.model_validate({**RECEIPT, "amount": amount})


@pytest.mark.parametrize("amount", ["1__2", "1.2_3", "_12", "12_", "1_000.00"])
def test_reject_underscores_in_amounts(amount: str) -> None:
    with pytest.raises(ValidationError, match="underscores"):
        Receipt.model_validate({**RECEIPT, "amount": amount})
    with pytest.raises(ValidationError, match="underscores"):
        InvestigationResult(status="unresolved", net_deduction=amount)


@pytest.mark.parametrize("changes", [
    {"merchant_name": "  "}, {"order_reference": ""}, {"currency": "USD"},
    {"scenario": "private"}, {"issued_at": LOCAL.replace(tzinfo=None)},
])
def test_receipt_validation(changes: dict) -> None:
    with pytest.raises(ValidationError):
        Receipt.model_validate({**RECEIPT, **changes})


def test_naive_context_and_future_evidence() -> None:
    with pytest.raises(ValidationError, match="timezone"):
        InvestigationContext.model_validate({**CONTEXT, "effective_at": LOCAL.replace(tzinfo=None)})
    future = {**RECEIPT, "issued_at": LOCAL.astimezone(UTC) + timedelta(microseconds=1)}
    with pytest.raises(ValidationError, match="after the effective"):
        InvestigationInput.model_validate({
            "context": CONTEXT, "complaint": {"text": "Charged twice", "receipts": [future]},
        })


def test_unknown_and_zero_are_distinct() -> None:
    result = InvestigationResult(status="unresolved", net_deduction=Decimal("0.00"))
    assert result.model_dump(mode="json") == {
        "status": "unresolved", "outstanding_excess": None, "net_deduction": "0.00",
    }
    with pytest.raises(ValidationError):
        InvestigationResult(status="resolved", outstanding_excess="-0.01")


def test_display_preserves_amount_time_and_ordinary_order_reference() -> None:
    text = "OTP not received. INR 672.63 2026-01-10 12:45 IST. Total INR 123456789012.34"
    receipt = Receipt(**{**RECEIPT, "merchant_name": "Pin Plaza", "order_reference": "ORD-123456789012"})
    complaint = Complaint(text=text, receipts=(receipt,))
    view = ComplaintContext.submitted(UUID(int=1), complaint)
    assert view.complaint_text == text
    assert view.receipts[0].model_dump(mode="json") == receipt.model_dump(mode="json")


def test_display_masks_split_credentials_across_submitted_fields_without_mutation() -> None:
    receipt = Receipt(**{**RECEIPT, "merchant_name": "Shop PIN: 0 0 0 0", "order_reference": "OTP 00-00-00"})
    complaint = Complaint(text="token: Bearer example and " + " ".join(["0000"] * 4), receipts=(receipt,))
    original = complaint.model_dump(mode="json")
    view = ComplaintContext.submitted(UUID(int=1), complaint)
    assert view.complaint_text == "[redacted] and [redacted]"
    assert view.receipts[0].merchant_name == "Shop [redacted]"
    assert view.receipts[0].order_reference == "[redacted]"
    assert complaint.model_dump(mode="json") == original


@pytest.mark.parametrize("fields", [
    {"clues": {"amount": 3.1}}, {"clues": {"promised_amount": "3.123"}},
    {"clues": {"purchase_date": 0}}, {"clues": {"purchase_date": "2026-02-02"}},
    {"clues": {"card_id": str(UUID(int=7))}}, {"clues": {"refund_reference": " "}},
    {"observations": [{"kind": "timeout", "source": "bank", "observed_at": LOCAL}]},
    {"observations": [{"kind": "timeout", "source": "merchant", "observed_at": LOCAL + timedelta(seconds=1)}]},
    {"observations": [{"kind": "cancelled", "source": "customer", "observed_at": "2026-01-01T12:00:00"}]},
])
def test_invalid_discovery_inputs(fields):
    with pytest.raises(ValidationError):
        InvestigationInput(context=InvestigationContext(**CONTEXT), complaint=Complaint(text="Help", **fields))


def test_submitted_evidence_preserves_origin_and_money():
    case = InvestigationInput(context=InvestigationContext(**CONTEXT), complaint=Complaint(
        text="Waiting", clues={"promised_amount": "12.30", "purchase_date": "2026-02-01"},
        observations=[{"kind": kind, "source": "merchant", "observed_at": LOCAL}
                      for kind in ("returned", "refund_promised", "refund_initiated")],
    ))
    data = case.model_dump(mode="json")
    assert data["complaint"]["clues"]["promised_amount"] == "12.30"
    assert InvestigationInput.model_validate(data) == case

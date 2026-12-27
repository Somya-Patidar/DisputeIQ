from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

import pytest
from pydantic import ValidationError

from app.banking.search import TransactionSearch


@pytest.mark.parametrize("clues", [
    {}, {"amount": None, "merchant_name": None},
    {"merchant_name": " \t"}, {"merchant_order_reference": "", "amount": "1.00"},
    {"start_at": "2026-01-05T12:00:00"}, {"end_at": datetime(2026, 1, 5)},
    {"start_at": "2026-01-05T07:00:00Z", "end_at": "2026-01-05T12:00:00+05:30"},
])
def test_invalid_search_clues(clues: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        TransactionSearch.model_validate(clues)


@pytest.mark.parametrize("amount", [0, "-1", 1.25, True, "0.001", "1_2", "NaN", "1e12"])
def test_invalid_search_amount(amount: object) -> None:
    with pytest.raises(ValidationError):
        TransactionSearch.model_validate({"amount": amount})


@pytest.mark.parametrize("key,value", [
    ("customer_id", UUID(int=1)), ("employee_id", UUID(int=2)),
    ("effective_at", "2026-01-01T00:00:00Z"), ("sql", "SELECT 1"), ("limit", 100),
])
def test_forbidden_search_arguments(key: str, value: object) -> None:
    with pytest.raises(ValidationError) as error:
        TransactionSearch.model_validate({"merchant_name": "Market", key: value})
    assert error.value.errors()[0]["type"] == "extra_forbidden"


def test_exact_amount_and_aware_boundaries() -> None:
    clues = TransactionSearch.model_validate({
        "amount": "123.40", "start_at": "2026-01-05T12:00:00+05:30",
        "end_at": "2026-01-05T06:30:00Z",
    })
    assert isinstance(clues.amount, Decimal) and clues.amount == Decimal("123.40")
    assert clues.start_at == clues.end_at == datetime(2026, 1, 5, 6, 30, tzinfo=UTC)
    assert clues.start_at.tzinfo is UTC

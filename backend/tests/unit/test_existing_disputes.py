from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import Mock
from uuid import UUID

import pytest
from pydantic import ValidationError
from sqlalchemy import Connection

from app.banking.disputes import DisputeEvidence, get_existing_disputes
from app.investigations.contracts import InvestigationContext

NOW = datetime(2026, 3, 1, tzinfo=UTC)


@pytest.mark.parametrize("invalid", [None, "invalid", str(UUID(int=3)), 1])
def test_invalid_transaction_before_sql(invalid: object) -> None:
    db = Mock(spec=Connection)
    context = InvestigationContext(customer_id=UUID(int=1), employee_id=UUID(int=2), effective_at=NOW)
    with pytest.raises(ValueError, match="UUID"):
        get_existing_disputes(db, context, invalid)
    db.execute.assert_not_called()


def test_dispute_contract() -> None:
    values = dict(
        dispute_id=UUID(int=1), transaction_id=UUID(int=2), dispute_reference="TEST-1",
        category="DUPLICATE", disputed_amount="123.40", status="OPEN",
        opened_at="2026-03-01T05:30:00+05:30", due_at=None, closed_at=None,
    )
    dispute = DisputeEvidence.model_validate(values)
    assert dispute.opened_at == NOW and dispute.opened_at.tzinfo is UTC
    assert dispute.disputed_amount == Decimal("123.40")
    assert dispute.model_dump(mode="json")["disputed_amount"] == "123.40"
    assert set(dispute.model_dump()) == set(values)
    assert DisputeEvidence.model_validate_json(dispute.model_dump_json()) == dispute
    with pytest.raises(ValidationError, match="frozen"):
        dispute.status = "CLOSED"
    for invalid in (
        {"customer_id": UUID(int=3)}, {"card_id": UUID(int=4)}, {"disputed_amount": 1.25},
        {"disputed_amount": "0"}, {"category": "OTHER"}, {"status": "PENDING"},
        {"closed_at": datetime(2026, 3, 2)},
    ):
        with pytest.raises(ValidationError):
            DisputeEvidence.model_validate({**values, **invalid})

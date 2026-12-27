from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import Mock
from uuid import UUID

import pytest
from pydantic import ValidationError
from sqlalchemy import Connection

from app.banking.evidence import Posting, get_payment_evidence
from app.investigations.contracts import InvestigationContext

NOW = datetime(2026, 3, 1, tzinfo=UTC)


@pytest.mark.parametrize("invalid", [None, "invalid", {"customer_id": 1}, 1])
def test_invalid_identifier_before_sql(invalid: object) -> None:
    db = Mock(spec=Connection)
    context = InvestigationContext(customer_id=UUID(int=1), employee_id=UUID(int=2), effective_at=NOW)
    with pytest.raises(ValueError, match="UUID"):
        get_payment_evidence(db, context, invalid)
    db.execute.assert_not_called()


def test_posting_contract() -> None:
    values = dict(
        entry_id=UUID(int=1), transaction_id=None, refund_id=UUID(int=2),
        reversal_id=None, clearing_id=None, direction="CREDIT",
        amount="123.40", posted_at="2026-03-01T05:30:00+05:30",
    )
    entry = Posting.model_validate(values)
    assert entry.posted_at == NOW and entry.posted_at.tzinfo is UTC
    assert entry.amount == Decimal("123.40") and entry.model_dump(mode="json")["amount"] == "123.40"
    with pytest.raises(ValidationError, match="frozen"):
        entry.amount = Decimal("1.00")
    for invalid in ({"customer_id": UUID(int=3)}, {"amount": 1.25}, {"posted_at": NOW.replace(tzinfo=None)}):
        with pytest.raises(ValidationError):
            Posting.model_validate({**values, **invalid})

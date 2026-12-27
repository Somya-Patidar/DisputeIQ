"""Customer submissions and server-assembled investigation inputs."""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import (
    AfterValidator, AwareDatetime, BaseModel, BeforeValidator, ConfigDict, Field,
    model_validator,
)

# Simulated employee for local development only. This is not authentication.
EMPLOYEE_ID = UUID("436b20fe-9121-4d81-9878-a148655060fc")


def _exact_amount(value: object) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (Decimal, str, int)):
        raise ValueError("Use a decimal string or exact number")
    if isinstance(value, str) and "_" in value:
        raise ValueError("Amounts cannot contain underscores")
    try:
        amount = Decimal(value)
    except ArithmeticError:
        raise ValueError("Invalid amount") from None
    if not amount.is_finite() or amount.as_tuple().exponent < -2:
        raise ValueError("Expected a finite amount with at most two decimal places")
    return amount


Money = Annotated[Decimal, Field(max_digits=14, decimal_places=2), BeforeValidator(_exact_amount)]
AggregateMoney = Annotated[Decimal, BeforeValidator(_exact_amount)]
Instant = Annotated[AwareDatetime, AfterValidator(lambda t: t.astimezone(UTC))]
NonBlank = Annotated[str, Field(min_length=1)]


class _Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)


class Receipt(_Contract):
    merchant_name: NonBlank = Field(max_length=150)
    order_reference: NonBlank = Field(max_length=100)
    issued_at: Instant
    amount: Money = Field(gt=0)
    currency: Literal["INR"]


class Complaint(_Contract):
    """Only this part of the input can come from the customer."""

    text: NonBlank
    receipts: tuple[Receipt, ...] = ()
    payment_recognition: Literal["recognized", "unrecognized", "unsure"] | None = None


class InvestigationContext(_Contract):
    """Server-assigned scope and evidence cutoff, independent of execution time."""

    customer_id: UUID
    employee_id: UUID
    effective_at: Instant


class InvestigationInput(_Contract):
    """Internal envelope. Never bind this directly to a public request body."""

    context: InvestigationContext
    complaint: Complaint

    @model_validator(mode="after")
    def check_receipt_times(self) -> Self:
        if any(r.issued_at > self.context.effective_at for r in self.complaint.receipts):
            raise ValueError("Receipt issued after the effective investigation time")
        return self


class InvestigationResult(_Contract):
    status: Literal["unresolved", "resolved"]
    net_deduction: AggregateMoney | None = None
    outstanding_excess: AggregateMoney | None = Field(default=None, ge=0)

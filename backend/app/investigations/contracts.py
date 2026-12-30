"""Customer submissions and server-assembled investigation inputs."""

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Annotated, Literal, Self
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import (
    AfterValidator, AwareDatetime, BaseModel, BeforeValidator, ConfigDict, Field,
    field_validator, model_validator,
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


class ReviewedPDF(_Contract):
    """Employee-declared provenance, never proof of authenticity."""
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    page: int = Field(strict=True, ge=1, le=5)


class Receipt(_Contract):
    pdf: ReviewedPDF | None = Field(default=None, exclude_if=lambda v: v is None)
    merchant_name: NonBlank = Field(max_length=150)
    order_reference: NonBlank = Field(max_length=100)
    issued_at: Instant
    amount: Money = Field(gt=0)
    currency: Literal["INR"]


INDIA = ZoneInfo("Asia/Kolkata")


class Clues(_Contract):
    """Submitted search constraints, never a verified banking association."""

    merchant_name: NonBlank | None = Field(default=None, max_length=150)
    amount: Money | None = Field(default=None, gt=0)
    # Leave room for conversion of local midnight to UTC.
    purchase_date: date | None = Field(default=None, ge=date(1, 1, 2))
    order_reference: NonBlank | None = Field(default=None, max_length=100)
    refund_reference: NonBlank | None = Field(default=None, max_length=100)
    promised_amount: Money | None = Field(default=None, gt=0)

    @field_validator("purchase_date", mode="before")
    @classmethod
    def calendar_day(cls, value: object) -> date | None:
        if value is None or type(value) is date:
            return value
        if not isinstance(value, str) or len(value) != 10:
            raise ValueError("Expected a local YYYY-MM-DD date")
        day = date.fromisoformat(value)
        if day.isoformat() != value:
            raise ValueError("Expected a local YYYY-MM-DD date")
        return day


Interpretation = Literal["duplicate", "failed_payment", "refund", "mixed", "unclear"]


class Observation(_Contract):
    """Reported evidence. Source describes the submission, not authentication."""

    pdf: ReviewedPDF | None = Field(default=None, exclude_if=lambda v: v is None)
    source: Literal["customer", "merchant", "processor"]
    observed_at: Instant
    order_reference: NonBlank | None = Field(default=None, max_length=100)
    currency: Literal["INR"] | None = None
    kind: Literal[
        "payment_confirmed", "confirmation_not_received", "confirmation_unknown",
        "payment_failed", "timeout", "fulfilment_failed", "refund_promised",
        "refund_initiated", "refund_not_submitted", "cancelled", "returned",
        "refund_approved", "refund_contested", "non_customer_failure", "no_charge_slip",
    ]
    amount: Money | None = Field(default=None, gt=0)


class Complaint(_Contract):
    """Only this part of the input can come from the customer."""

    parent_id: UUID | None = Field(default=None, exclude_if=lambda v: v is None)
    text: NonBlank
    receipts: tuple[Receipt, ...] = ()
    clues: Clues | None = None
    observations: tuple[Observation, ...] = Field(default=(), max_length=16)
    payment_recognition: Literal["recognized", "unrecognized", "unsure"] | None = None

    def review_clues(self, order: str | None, initiated_at: datetime) -> Clues | None:
        """Reuse a submitted order only after an independently scoped single match."""
        clues = self.clues
        if (not order or self.receipts or not clues or clues.order_reference
                or not clues.merchant_name or not clues.amount):
            return clues
        cited = [o for o in self.observations if o.order_reference]
        if (any(o.source in ("merchant", "processor") for o in cited)
                and all(o.order_reference == order and o.observed_at >= initiated_at for o in cited)):
            return clues.model_copy(update={"order_reference": order})
        return clues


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
    def check_submission_times(self) -> Self:
        if any(r.issued_at > self.context.effective_at for r in self.complaint.receipts):
            raise ValueError("Receipt issued after the effective investigation time")
        if any(item.observed_at > self.context.effective_at for item in self.complaint.observations):
            raise ValueError("Observation after cutoff")
        clues = self.complaint.clues
        if clues and clues.purchase_date and clues.purchase_date > self.context.effective_at.astimezone(INDIA).date():
            raise ValueError("Purchase date after cutoff")
        return self


class InvestigationResult(_Contract):
    status: Literal["unresolved", "resolved"]
    net_deduction: AggregateMoney | None = None
    outstanding_excess: AggregateMoney | None = Field(default=None, ge=0)

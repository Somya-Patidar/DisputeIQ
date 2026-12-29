"""Employee-facing approval inputs and read-only operational projections."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

from app.investigations.contracts import Instant, Money

Status = Literal["pending", "approved", "rejected", "invalidated", "executed", "failed"]


class Decision(BaseModel, extra="forbid"):
    version: int = Field(strict=True, ge=1, le=2147483647)
    decision: Literal["approved", "rejected"]


class Receipt(BaseModel):
    reference: UUID
    registered_at: Instant


class Action(BaseModel):
    id: UUID
    investigation_id: UUID
    version: int
    kind: Literal["register_duplicate"]
    status: Status
    amount: Money
    currency: Literal["INR"]
    created_at: Instant
    decision: Literal["approved", "rejected"] | None
    receipt: Receipt | None


class Event(BaseModel):
    action_id: UUID
    version: int
    event: Literal["recovered", "proposed", "approved", "rejected", "executed", "invalidated", "failed"]
    created_at: Instant


class Conflict(Exception):
    """Stale or conflicting decision."""


class Unavailable(Exception):
    """Recover via a scoped read and explicit run."""

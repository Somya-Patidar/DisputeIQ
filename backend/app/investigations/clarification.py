"""Clarification is an additive submission against a saved snapshot."""

from typing import Literal
from uuid import UUID, uuid5

from pydantic import BaseModel, Field

from app.actions.contracts import Conflict
from app.agent.discovery import conflicting
from app.agent.graph import InvestigationOutcome
from app.investigations.contracts import Clues, Complaint, Observation, Receipt


def child_id(parent: UUID) -> UUID:
    # A single immutable successor per step. The existing primary key arbitrates races.
    return uuid5(parent, "disputeiq/clarification/v1")


class Question(BaseModel, frozen=True):
    source: Literal["customer", "merchant", "processor", "operations", "refund_trace"]
    request: str


def questions(out: InvestigationOutcome, complaint: Complaint) -> tuple[Question, ...]:
    if not out.routing or out.routing.action != "clarify":
        return ()
    if out.assertion == "uncertain":
        return (Question(source="customer", request="Confirm whether the customer recognizes this payment."),)
    f = out.financial
    if f and out.sources:
        tx = out.sources.payment.transaction
        if f.association == "candidate":
            if not tx.merchant_order_reference:
                return (Question(source="operations", request=(
                    "Operations must trace the attempt. There is no bank order to match. "
                    "Another order number or amount alone cannot confirm this purchase.")),)
            return (Question(source="customer", request=(
                "Obtain the exact merchant order reference from the purchase record or a dated merchant message.")),)
        if f.movement == "unmatched_reference":
            if complaint.parent_id:
                return (Question(source="operations", request=(
                    "The credit remains unallocated after clarification. Operations must reconcile the issuer trace.")),)
            return (Question(source="refund_trace", request=(
                "Obtain a corrected merchant refund reference linked by the issuer to this order. "
                "Leave unmatched credits unallocated. If no link exists, refer to operations.")),)
        if f.clock == "restored_receipt_unknown":
            return (Question(source="operations", request="Operations must verify the issuer receipt date."),)
        if f.issue == "refund":
            return (Question(source="merchant", request="Request a dated refund decision for the order, approved INR amount and submission reference."),)
        if not f.gross_posted_debits:
            return (Question(source="processor", request="Request a dated checkout trace for the order showing the authorization and timeout sequence."),)
        channel = "whether a charge slip printed" if tx.channel == "POS" else "whether payment confirmation reached the merchant"
        return (Question(source="merchant", request=f"Confirm {channel} for the order. Record unavailable information separately."),
                Question(source="processor", request="Obtain the dated processor failure record and verify the cause before assessing delay."))
    if out.discovery and "refund_trace" in out.discovery.missing:
        return (Question(source="refund_trace", request="Confirm the refund reference and original purchase details."),)
    if not complaint.receipts:
        return (Question(source="customer", request=(
            "Provide a merchant and exact amount, a purchase order, a receipt or a refund reference. "
            "Confirm the India purchase date if several attempts are possible.")),)
    return (Question(source="customer", request=out.routing.instruction),)


class Addition(BaseModel, extra="forbid"):
    clues: Clues | None = None
    observations: tuple[Observation, ...] = Field(default=(), max_length=16)
    receipts: tuple[Receipt, ...] = Field(default=(), max_length=2)
    payment_recognition: Literal["recognized", "unrecognized"] | None = None


def merge(parent: UUID, original: Complaint, extra: Addition, pending: tuple[Question, ...]) -> Complaint:
    if not pending or any(q.source == "operations" for q in pending):
        raise Conflict
    values = (original.clues or Clues()).model_dump(exclude_none=True)
    for key, value in (extra.clues or Clues()).model_dump(exclude_none=True).items():
        if key in values and values[key] != value:
            if key != "refund_reference" or pending[0].source != "refund_trace":
                raise Conflict
        values[key] = value
    if extra.payment_recognition and original.payment_recognition not in (None, "unsure", extra.payment_recognition):
        raise Conflict
    if pending[0].source == "refund_trace" and original.clues and original.clues.refund_reference:
        if values.get("refund_reference") == original.clues.refund_reference and not extra.payment_recognition:
            raise Conflict
    observations = original.observations + tuple(
        item for item in dict.fromkeys(extra.observations) if item not in original.observations
    )
    receipts = original.receipts + tuple(r for r in dict.fromkeys(extra.receipts) if r not in original.receipts)
    if len(receipts) > 2 or len(observations) > 16:
        raise Conflict
    combined = original.model_copy(update=dict(
        observations=observations, receipts=receipts, clues=Clues(**values) if values else original.clues,
        payment_recognition=extra.payment_recognition or original.payment_recognition,
    ))
    if combined == original or conflicting(combined):
        raise Conflict
    orders = {r.order_reference for r in receipts}
    if values.get("order_reference"):
        orders.add(values["order_reference"])
    if not orders and len({o.order_reference for o in observations if o.order_reference}) > 1:
        raise Conflict
    if any(o.order_reference and orders and o.order_reference not in orders for o in observations):
        raise Conflict
    return combined.model_copy(update={"parent_id": parent})

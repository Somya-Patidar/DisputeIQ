"""Operational guidance at the investigation snapshot, independent of posted totals."""

import re
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel

from app.banking.disputes import DisputeEvidence
from app.investigations.contracts import Complaint, Instant, Money


class DisputeSource(BaseModel, extra="forbid", frozen=True):
    dispute_id: UUID
    transaction_id: UUID
    category: Literal["DUPLICATE", "FAILED_PAYMENT", "MISSING_REFUND"]
    disputed_amount: Money
    status: Literal["OPEN", "UNDER_REVIEW", "AWAITING_INFORMATION", "RESOLVED", "REJECTED", "CLOSED"] | None
    opened_at: Instant
    due_at: Instant | None
    closed_at: Instant | None

    @classmethod
    def from_record(cls, record: DisputeEvidence) -> Self:
        return cls.model_validate(record.model_dump(include=set(cls.model_fields)))


Assertion = Literal["denied", "uncertain", "conflicting_counts", "ordinary"]


def recognition(complaint: Complaint) -> Assertion:
    if complaint.payment_recognition == "unrecognized":
        return "denied"
    words = complaint.text.lower().replace("’", "'").replace("recognise", "recognize").replace("authorise", "authorize")
    clauses = re.split(r"[.!?;\n]|\b(?:but|however)\b", words)
    uncertain = complaint.payment_recognition == "unsure"
    for clause in clauses:
        if re.search(r"\b(?:suppose|never said|didn't say|did not say|not saying)\b", clause):
            continue
        if clause.strip().startswith(("if ", "what if ")):
            continue
        if re.search(r"(?:unsure|not sure|uncertain|can't tell|cannot tell).*?(?:mine|recognize|made|authorized)", clause):
            uncertain = True
        elif re.search(r"\b(?:twice|two (?:purchases|payments|charges)|a second time)\b", clause) and re.search(
            r"\b(?:not|never|didn't|don't)\b.*\b(?:authorize|make|making|made)\b", clause,
        ):
            # Denying a second purchase can be an ordinary duplicate-processing complaint.
            uncertain = True
        elif re.search(r"\bi (?:do not|don't|did not|didn't|never) (?:recognize(?! (?:why|how))|authorize|make (?:this|that|either)|made (?:this|that|either)|remember making)\b|\b(?:charge|transaction|purchase|payment) (?:isn't|wasn't|is not|was not) mine\b", clause):
            return "denied"
        elif re.search(r"\b(?:unauthorized|unauthorised|unrecognized|unrecognised|unfamiliar) (?:payment|charge|transaction)\b", clause):
            if not re.search(r"\b(?:no|not|isn't|wasn't)\b", clause):
                uncertain = True
    if uncertain:
        return "uncertain"
    if (re.search(r"\b(?:made|making) (?:only )?one purchase", words)
            and re.search(r"\b(?:made|making) two purchases", words)):
        return "conflicting_counts"
    return "ordinary"


class Route(BaseModel, extra="forbid", frozen=True):
    action: Literal["urgent_review", "clarify", "manual_review", "existing_dispute", "financial_review"]
    instruction: str
    dispute_statuses: tuple[str | None, ...]


def decide(assertion: Assertion, reason: str | None, determination: str,
           records: tuple[DisputeSource, ...], amount: Money | None) -> Route:
    related = [d for d in records if d.category == "DUPLICATE"]
    statuses = tuple(d.status for d in related)
    active = any(d.status in ("OPEN", "UNDER_REVIEW", "AWAITING_INFORMATION")
                 and d.disputed_amount == amount for d in related)
    if assertion == "denied":
        action, message = "urgent_review", "Escalate the reported unrecognized payment urgently for unauthorized-activity review."
    elif determination == "indeterminate" and active:
        action, message = "manual_review", "Review conflicting banking evidence within the active dispute. Avoid a second filing."
    elif active:
        action, message = "existing_dispute", "Follow up on the active duplicate dispute. Avoid a second filing."
    elif related and all(d.status in ("RESOLVED", "REJECTED", "CLOSED") for d in related):
        action, message = "manual_review", "Review the terminal dispute and its prior decision before considering any further filing."
    elif (determination == "indeterminate" or related
          or reason in ("contradictory_evidence", "inconsistent_evidence", "inconsistent_discovery")):
        action, message = "manual_review", "Review the banking evidence and any prior dispute before deciding next steps."
    elif assertion == "conflicting_counts":
        action, message = "clarify", "You described both one and two purchases. Confirm which you made and provide each order receipt."
    elif assertion == "uncertain":
        action, message = "clarify", "Which payments do you recognize making or authorizing?"
    elif reason == "discovery_clarify":
        action, message = "clarify", "Request the missing purchase, merchant or refund evidence before proceeding."
    elif reason == "clarification_required":
        action, message = "clarify", "Which entries refer to the same purchase? Supply the order reference for each."
    elif reason == "unsupported_receipts":
        action, message = "clarify", "Select one purchase or two matching merchant and amount receipts for review."
    elif reason == "unsupported_attempts":
        action, message = "manual_review", "More than two payments match. Review their order references and posting histories."
    elif reason in ("receipt_scope_required", "receipt_mismatch", "no_match"):
        action, message = "clarify", "Identify each purchase you made and provide its merchant, amount and order receipt."
    elif reason:
        action, message = "manual_review", "Refer the incomplete investigation for manual review."
    else:
        action, message = "financial_review", "Review the verified financial findings."
    if active and assertion == "denied":
        message += " Coordinate with the active duplicate dispute and avoid a second filing."
    elif related and not active:
        message += " Verify the prior case scope and status before assessing eligibility."
    return Route(action=action, instruction=message, dispute_statuses=statuses)

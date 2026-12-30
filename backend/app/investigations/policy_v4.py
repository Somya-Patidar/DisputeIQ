"""Frozen V4 storage contract. New selection rules or source revisions need a new version.

Replay derives every required provision and rendered field from validated financial
and routing evidence. Never consult the current corpus or execution selector here.
"""

from datetime import UTC, datetime
from hashlib import sha256
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.agent.budget import Metrics
from app.investigations.contracts import Instant
from app.retrieval.search import Applicability, Query
from app.rules.reconciliation import PairedResult

if TYPE_CHECKING:
    from app.agent.graph import InvestigationOutcome


class Contract(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)


class Event(Contract):
    channel: Literal["POS", "ECOMMERCE"]
    initiated_at: Instant


class Provision(Contract):
    code: str
    source_id: str
    version: str
    authority: str
    section_id: str
    locator: str
    sha256: str
    guidance: str


# V4 citation dictionary. Keep these identities and renderings stable for historical GET.
def _provisions() -> dict[str, Provision]:
    entries = {
        "1.1": ("Intake and control of the case", "Protect the customer",
                "Refer a denial immediately to the authorized fraud team without waiting for records. "
                "A denial alone establishes neither fraud nor liability."),
        "1.2": ("Intake and control of the case", "Establish the review boundary",
                "Confirm the purchase scope using authorized records. Never request card security details."),
        "2.1": ("Evidence standards", "Match evidence to the question",
                "Match orders and receipts to the posting history before counting separate purchases."),
        "2.2": ("Evidence standards", "Establish obligations separately from cash movements",
                "Request only missing customer evidence. Operations must trace missing bank records."),
        "3.1": ("Accounting and allocation", "Classify the movement",
                "Keep reservations separate from posted debits. Confirm restoration from linked ledger credits."),
        "3.2": ("Accounting and allocation", "Allocate recovery once",
                "Count each credit once and limit recovery review to verified excess."),
        "4.1": ("Time and authority", "Select the governing provision",
                "Distinguish refunds from reversals. Refer network eligibility and deadlines to a specialist."),
        "5.1": ("Employee decision and handoff", "Prevent overlapping recovery",
                "Check overlap before registration. Use an active case for follow-up and review uncertain overlap."),
        "5.2": ("Employee decision and handoff", "Document the decision",
                "Record findings and unresolved evidence. Sensitive actions require authorized approval."),
    }
    result = {}
    for code, (group, title, summary) in entries.items():
        path = ("DisputeIQ | Evidence and decision standards for purchase investigations"
                f" / {code[0]}. {group} / {code} {title}")
        result[code] = _citation(code, path, path, summary)
    result["66"] = _citation("66", "Chapter IV D.2 ¶66", "pp.27–28 ¶66",
                             "Commercial banks must provide channels to report unauthorized transactions.")
    return result


def _citation(code: str, heading: str, locator: str, summary: str) -> Provision:
    if code == "66":
        source_id, version = "RBI/DOR/2025-26/170", "2025-11-28-historical-64-66"
        authority = "Reserve Bank of India"
        digest = "99329c22156d713dc258683a656843e543c53638593f7658cf9f0e2b52230336"
    else:
        source_id, version = "DIQ-SOP-01", "1.1"
        authority = "DisputeIQ simulated issuer procedure (fictional)"
        digest = "747dd37e898296de54e3cd6b6de47e3c844577ba406a7a3803c93da920e63b64"
    key = sha256(f"{source_id}@{version}/{heading}".encode()).hexdigest()
    return Provision(code=code, source_id=source_id, version=version,
                     authority=authority, section_id=key, locator=locator,
                     sha256=digest, guidance=summary)


PROVISIONS = MappingProxyType(_provisions())
SNAPSHOT = datetime(2026, 1, 10, 12, 30, tzinfo=UTC)
# 2025-11-28 at midnight India time, commercial issuer in the approved simulator.
CONDUCT_START = datetime(2025, 11, 27, 18, 30, tzinfo=UTC)


class Requirements(Contract):
    query: Query
    mandatory: tuple[str, ...]
    missing: tuple[str, ...]
    finding: str
    next_step: str


class Selection(Contract):
    """Model chooses the emphasis and order of supported reasons, never free text."""
    action: Literal["financial_review", "existing_dispute"]
    finding: Literal["F1"]
    citations: tuple[str, ...] = Field(min_length=1, max_length=8)


Failure = Literal["outside_scope", "missing_provision", "retrieval_failed", "provider_failed",
                  "invalid_recommendation", "incomplete_evidence", "assessment_failed"]


class Recommendation(Contract):
    action: str
    finding: str
    next_step: str
    missing: tuple[str, ...]
    limitations: tuple[str, ...]
    citations: tuple[Provision, ...]
    source: Literal["validated_selection", "protective", "fallback"]
    failure: Failure | None


class PolicyRecord(Contract):
    events: tuple[Event, ...]
    requirements: Requirements
    ranked: tuple[str, ...]
    supplied: tuple[Provision, ...]
    selection: Selection | None
    recommendation: Recommendation
    metrics: Metrics


def requirements_v4(out: "InvestigationOutcome", events: tuple[Event, ...]) -> Requirements:
    route = out.routing
    if not route:
        raise ValueError("Expected verified routing")
    r = out.reconciliation
    # The simulator is a commercial issuer. Its schema and approved dataset restrict
    # cards, currency and geography. Both attempts must be in scope for event guidance.
    event = min(events, key=lambda e: e.initiated_at) if events else None
    scope = Applicability(review_at=SNAPSHOT, event_at=event.initiated_at if event else None,
                          channel=event.channel if event else None, domestic=True, network="VISA",
                          card_type="DEBIT", currency="INR", purchase=True, commercial_bank=True)
    codes = []
    missing = []
    terms = ["duplicate card deduction purchase identity"]
    step = route.instruction
    if out.assertion in ("denied", "uncertain"):
        codes.append("1.1")
        terms.append("customer recognition urgent reporting")
        if out.assertion == "denied" and event and CONDUCT_START <= event.initiated_at <= SNAPSHOT:
            codes.append("66")
        if out.assertion == "uncertain":
            missing.append("Customer confirmation of which payments they recognize.")
            step += " Offer urgent reporting if unauthorized use is suspected."
    if route.dispute_statuses:
        codes.append("5.1")
        terms.append("existing dispute overlap prior case status")
    if r is None:
        finding = "Payment association and posted amounts remain unverified."
        codes.extend(("1.2", "2.1", "2.2"))
        missing.append("Purchase identity and linked banking evidence.")
        terms.append("missing receipts evidence clarification")
    else:
        codes.extend(("2.1", "3.1", "3.2"))
        terms.append("posted deductions ledger credits recovery allocation")
        if r.determination == "indeterminate":
            finding = "The reconciliation is provisional. Withhold a recovery conclusion."
            missing.append("Operations must reconcile the incomplete or conflicting payment records.")
            codes.append("2.2")
        else:
            reason, = r.reasons
            finding = {
                "independent_purchases": "Two separately receipted purchases support the posted debits.",
                "posted_and_held": "The additional reservation is separate from the posted deduction.",
                "single_debit": "One posted debit was verified.",
                "duplicate_debit": "Two posted debits were linked to one purchase.",
                "duplicate_reversed": "A posted reversal restored the duplicate deduction.",
                "duplicate_refunded": "A posted refund restored the duplicate deduction.",
                "duplicate_corrected": "Posted reversal and refund credits restored the duplicate deduction.",
                "partial_reversal": "A posted reversal partially restored the duplicate deduction.",
                "partial_refund": "A posted refund partially restored the duplicate deduction.",
                "partial_combined_correction": "Combined credits partially restored the duplicate deduction.",
            }[reason]
            terms.append(reason.replace("_", " "))
            finding += f" Net deduction INR {r.net_deduction:.2f}. Outstanding excess INR {r.outstanding_excess:.2f}."
            if isinstance(r, PairedResult) and r.outstanding_hold:
                finding += f" Separate authorization hold INR {r.outstanding_hold:.2f}."
                terms.append("authorization reservation release")
            if route.action == "financial_review":
                if r.outstanding_excess:
                    codes.append("5.1")
                    step = ("Verify case overlap and refer only the remaining excess for employee review "
                            "of internal registration.")
                elif reason == "posted_and_held":
                    step = "Explain the separate hold and check its release with operations. Promise no release date."
                else:
                    step = "Explain the verified postings. No additional excess recovery is supported."
        if r.posted_refund_credits:
            codes.append("4.1")
    if route.action == "manual_review":
        missing.append("Employee verification of the disputed scope and record consistency.")
    codes.append("5.2")
    return Requirements(query=Query(question=". ".join(terms), context=scope),
                        mandatory=tuple(codes), missing=tuple(missing), finding=finding, next_step=step)


def aliases(supplied: tuple[Provision, ...]) -> dict[str, Provision]:
    return {f"P{i}": item for i, item in enumerate(supplied, 1)}


class Rejection(ValueError):
    """Only application-defined categories cross the validation boundary."""

    def __init__(self, category: Literal[
        "invalid_action_alias", "invalid_finding_alias", "inapplicable_evidence",
        "unknown_citation_alias", "duplicate_citation", "missing_mandatory_citation",
    ]) -> None:
        super().__init__(category)
        self.category = category


def render(out: "InvestigationOutcome", req: Requirements, supplied: tuple[Provision, ...],
           selection: Selection | None, failure: Failure | None) -> Recommendation:
    if not out.routing:
        raise ValueError("No routing decision")
    action = out.routing.action
    catalog = PROVISIONS
    if out.financial:
        from app.investigations.policy_v5 import PROVISIONS as catalog
    required = tuple(catalog[k] for k in req.mandatory)
    citations = required if supplied else ()
    if selection:
        mapping = aliases(supplied)
        refs = selection.citations
        if failure or action not in ("financial_review", "existing_dispute"):
            raise Rejection("inapplicable_evidence")
        if selection.action != action:
            raise Rejection("invalid_action_alias")
        if selection.finding != "F1":
            raise Rejection("invalid_finding_alias")
        if len(set(refs)) != len(refs):
            raise Rejection("duplicate_citation")
        if not set(refs) <= mapping.keys():
            raise Rejection("unknown_citation_alias")
        citations = tuple(mapping[key] for key in refs)
        if not set(required) <= set(citations):
            raise Rejection("missing_mandatory_citation")
    limits = ["Fictional issuer guidance cannot establish regulatory entitlement or network eligibility."]
    if not req.query.context.event_at:
        limits.append("No verified event date or channel. Intake safeguards only.")
    if failure in ("outside_scope", "retrieval_failed", "missing_provision"):
        limits.append("Policy support unavailable. Verify the applicable procedure with a specialist.")
    step = req.next_step if supplied else out.routing.instruction
    if out.financial and not supplied:
        step = "Refer to operations for policy verification. Withhold deadlines and eligibility."
    if out.financial and out.financial.expected_refund is not None:
        limits.append("The submitted merchant decision supports a comparison, not an independent legal entitlement.")
    return Recommendation(action=action, finding=req.finding, next_step=step, missing=req.missing,
                          limitations=tuple(limits), citations=citations, failure=failure,
                          source="validated_selection" if selection else "fallback" if failure else "protective")


def validate_policy(out: "InvestigationOutcome", record: PolicyRecord) -> None:
    """V4 reconstruction is local and deterministic, with no search or generation."""
    from app.agent.graph import PairedEvidence

    events = record.events
    p = out.provenance
    if out.financial:
        tx = out.sources.payment.transaction
        if events != (Event(channel=tx.channel, initiated_at=tx.initiated_at),):
            raise ValueError("Incorrect payment scope")
    elif isinstance(p, PairedEvidence):
        if events != tuple(Event(channel=t.transaction.channel, initiated_at=t.transaction.initiated_at)
                           for t in p.payments):
            raise ValueError("Incorrect paired event scope")
    elif (len(events) != int(p is not None)
          or p and events[0].initiated_at > p.receipt_issued_at):
        raise ValueError("Incorrect payment scope")
    catalog = PROVISIONS
    if out.financial:
        from app.investigations.policy_v5 import PROVISIONS as catalog, requirements_v5
        req = requirements_v5(out, events)
    else:
        req = requirements_v4(out, events)
    supplied = record.supplied
    result = record.recommendation
    failed = result.failure
    unavailable = failed in ("outside_scope", "retrieval_failed", "missing_provision")
    expected = tuple(catalog[k] for k in req.mandatory)
    ranked = record.ranked
    ordered = tuple(dict.fromkeys((*ranked, *(p.section_id for p in expected))))
    if (req != record.requirements or bool(supplied) == unavailable
            or len(ranked) > 5 or len(set(ranked)) != len(ranked)
            or ranked and (unavailable or not events or result.action == "urgent_review")
            or supplied and tuple(p.section_id for p in supplied) != ordered
            or len(set(supplied)) != len(supplied)
            or any(item != catalog.get(item.code) or item.code not in (*req.mandatory, "1.2", "4.1")
                   for item in supplied)):
        raise ValueError("Invalid policy evidence")
    urgent = out.routing and out.routing.action == "urgent_review"
    m = record.metrics
    blocked = bool(out.explanation.failure or out.metrics.api_attempts >= 5 or out.metrics.logical_calls >= 4)
    if (m.logical_calls > 1 or m.api_attempts > m.logical_calls or m.refinements or m.tool_executions
            or (urgent and (failed or record.selection or supplied != expected or m.logical_calls))
            or (not urgent and not failed and not record.selection)
            or (record.selection and (blocked or m.logical_calls != 1 or m.api_attempts != 1))
            or (failed and failed not in ("provider_failed", "invalid_recommendation") and m.logical_calls)
            or (failed == "invalid_recommendation" and m.api_attempts != 1)
            or (not urgent and not unavailable and (
                (failed == "incomplete_evidence") != bool(req.missing or out.termination_reason != "determined")
                or not req.missing and (failed == "assessment_failed") != blocked))
            or (failed == "outside_scope" and (not events or events[0].initiated_at <= SNAPSHOT))
            or (not events and not urgent and (failed != "incomplete_evidence" or supplied != expected))
            or (failed == "incomplete_evidence" and not req.missing)
            or render(out, req, supplied, record.selection, failed) != result):
        raise ValueError("Invalid policy recommendation")

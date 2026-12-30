"""Single-purchase accounting and evidence requirements for failed payments and merchant credits."""

from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel

from app.banking.evidence import PaymentEvidence
from app.banking.refunds import RefundTrace
from app.banking.search import MAX_CANDIDATES
from app.investigations.contracts import INDIA, AggregateMoney, Clues, Interpretation, Money, Observation, Receipt
from app.rules.reconciliation import (
    ZERO, _attributable, _check_debits, _check_refunds, _check_reversals, _check_snapshot,
    _unique, matches_receipt, outstanding_hold,
)
from app.rules.routing import Assertion, DisputeSource, Route


class Sources(BaseModel, frozen=True, extra="forbid"):
    payment: PaymentEvidence
    receipt: Receipt | None = None
    clues: Clues | None = None
    observations: tuple[Observation, ...] = ()
    trace: RefundTrace | None = None
    interpretation: Interpretation | None = None


class Financial(BaseModel, frozen=True, extra="forbid"):
    association: Literal["candidate", "linked"]
    issue: Literal["payment", "refund"]
    movement: str
    gross_posted_debits: AggregateMoney
    outstanding_hold: AggregateMoney | None
    posted_reversal_credits: AggregateMoney
    posted_refund_credits: AggregateMoney
    net_deduction: AggregateMoney | None
    purchase_obligation: Money | None
    outstanding_excess: None = None
    expected_refund: Money | None
    allocated_refund: AggregateMoney | None
    refund_balance: AggregateMoney | None
    recoverable: AggregateMoney | None
    unallocated_credits: AggregateMoney
    clock: Literal["unverified", "open", "overdue", "restored_receipt_unknown", "not_applicable"]
    deadline: date | None
    late_posting: bool
    missing: tuple[str, ...]
    review_required: bool
    next_step: str


def _association(s: Sources, cutoff: datetime) -> tuple[bool, Decimal]:
    p, trace, clues = s.payment, s.trace, s.clues or Clues()
    tx = p.transaction
    receipt = s.receipt
    if (receipt and (receipt.issued_at > cutoff or receipt.amount != tx.amount
                     or receipt.merchant_name != tx.merchant_name or receipt.issued_at < tx.initiated_at
                     or tx.merchant_order_reference not in (None, receipt.order_reference))
            or clues.amount not in (None, tx.amount)
            or clues.merchant_name and clues.merchant_name.casefold() != tx.merchant_name.casefold()
            or clues.purchase_date not in (None, tx.initiated_at.astimezone(INDIA).date())
            or clues.order_reference and tx.merchant_order_reference not in (None, clues.order_reference)
            or any(o.observed_at > cutoff for o in s.observations)):
        raise ValueError("Unverified submission scope")
    anchored = (receipt and matches_receipt(tx, receipt) or
                clues.order_reference and clues.order_reference == tx.merchant_order_reference)
    if not anchored and not (trace and trace.linked == tx.transaction_id or clues.merchant_name and clues.amount):
        raise ValueError("Purchase identity unresolved")
    if bool(trace) != bool(clues.refund_reference):
        raise ValueError("Missing reference search")
    if not trace:
        return bool(anchored), ZERO
    if (trace.exact and not trace.candidates or len(trace.candidates) > MAX_CANDIDATES
            or trace.has_more and len(trace.candidates) != MAX_CANDIDATES):
        raise ValueError("Invalid reference page")
    rows = _unique(trace.candidates, lambda r: r.refund_id)
    entries = _unique(trace.credits, lambda e: e.entry_id)
    for r in rows.values():
        if (r.amount <= ZERO or any(t and t > cutoff for t in (r.initiated_at, r.failed_at, r.issuer_received_at, r.observed_at))
                or not trace.exact and (r.transaction_id or r.amount != clues.promised_amount)):
            raise ValueError("Invalid refund search scope")
    if trace.linked:
        linked = trace.candidates[0]
        if (trace.linked != tx.transaction_id
                or not any(r.refund_reference == clues.refund_reference
                           and r.model_dump(include=set(type(linked).model_fields)) == linked.model_dump()
                           for r in p.refunds)
                or set(entries.values()) != {e for e in p.ledger_entries if e.refund_id == linked.refund_id}):
            raise ValueError("Inconsistent linked refund")
    unallocated = ZERO
    for e in entries.values():
        if (e.refund_id not in rows or e.posted_at > cutoff or e.direction != "CREDIT"
                or e.transaction_id or e.clearing_id or e.reversal_id or e.amount <= ZERO):
            raise ValueError("Invalid refund trace posting")
        if rows[e.refund_id].transaction_id is None:
            if any(entry.entry_id == e.entry_id for entry in p.ledger_entries):
                raise ValueError("Overlapping posting")
            unallocated += e.amount
    return bool(anchored or trace.linked), unallocated


def review(s: Sources, cutoff: datetime) -> Financial:
    p = s.payment
    tx = p.transaction
    _check_snapshot(p, cutoff)
    linked, unallocated = _association(s, cutoff)
    entries = _unique(p.ledger_entries, lambda e: e.entry_id)
    clearings = _unique(p.clearings, lambda c: c.clearing_id)
    refunds = _unique(p.refunds, lambda r: r.refund_id)
    reversals = _unique(p.reversals, lambda r: r.reversal_id)
    if tx.amount <= ZERO or any(row.amount <= ZERO or row.transaction_id != tx.transaction_id for group in (
        p.authorizations, p.clearings, p.refunds, p.reversals,
    ) for row in group):
        raise ValueError("Foreign evidence")
    debits, credits = {}, {}
    gross = reversed_total = refunded = ZERO
    for entry in entries.values():
        if not _attributable(entry, tx.transaction_id, clearings, reversals, refunds):
            raise ValueError("Unattributable posting")
        if entry.clearing_id:
            debits.setdefault(entry.clearing_id, []).append(entry)
            gross += entry.amount
        elif entry.reversal_id:
            credits.setdefault(entry.reversal_id, []).append(entry)
            reversed_total += entry.amount
        else:
            refunded += entry.amount
    net = gross - reversed_total - refunded
    issues: set[str] = set()
    if gross:
        _check_debits(p, clearings, debits, issues)
    elif any(c.status == "ACCEPTED" for c in clearings.values()):
        issues.add("capture_without_posting")
    posted = {e.refund_id for e in entries.values() if e.refund_id}
    _check_refunds(p, {k: r for k, r in refunds.items() if k in posted}, entries, issues)
    completed = {}
    for key, r in reversals.items():
        if r.authorization_id:
            continue
        if r.status == "COMPLETED" or key in credits:
            completed[key] = r
        elif (r.clearing_id not in debits or r.completed_at or r.status not in ("FAILED", "PENDING")
              or any(e.posted_at > r.initiated_at for e in debits[r.clearing_id])):
            issues.add("reversal_trace")
    _check_reversals(completed, debits, credits, issues)
    for key, r in refunds.items():
        if (key not in posted and r.status not in ("INITIATED", "PROCESSING", "FAILED", "ISSUER_RECEIVED")
                or r.failed_at and r.status != "FAILED" or r.status == "FAILED" and not r.failed_at
                or r.initiated_at and r.initiated_at < tx.initiated_at):
            issues.add("refund_trace")
    # An unknown checkout response does not erase an independently dated approval.
    hold = outstanding_hold(p, cutoff, allow_unknown_response=True)
    if hold is None or net < ZERO or gross > tx.amount or (refunds and not gross):
        issues.add("accounting_review")

    clues = s.clues or Clues()
    order = tx.merchant_order_reference or (s.receipt.order_reference if s.receipt else clues.order_reference)
    reports = {o.kind for o in s.observations}
    tied = [o for o in s.observations if o.source != "customer" and order and o.order_reference == order
            and o.observed_at >= tx.initiated_at]
    facts = {o.kind for o in tied}
    if any(o.order_reference and (o.order_reference != order or o.observed_at < tx.initiated_at)
           for o in s.observations):
        issues.add("conflicting_order")
    missing = []
    if s.trace and s.trace.has_more:
        issues.add("incomplete_trace")
    if not linked:
        missing.append("Confirm the purchase order or a linked payment reference. Candidate movements only.")
        facts.clear()
    pending = any(r.status == "PENDING" and r.clearing_id for r in reversals.values())
    refund_issue = bool(refunds or s.trace or clues.promised_amount or any(
        k.startswith("refund_") or k in ("cancelled", "returned") for k in reports))
    expected = allocated = balance = recoverable = deadline = None
    late_posting = False
    clock = "not_applicable"
    movement = "posted_debit"
    step = "Verify merchant acceptance and check the posting history."
    if (not refund_issue and s.interpretation in ("refund", "mixed") and gross and not reversed_total
            and not pending and not facts.intersection({"non_customer_failure", "fulfilment_failed"})):
        missing.append("Merchant refund decision and submission reference if a refund was expected.")
    if refund_issue:
        decisions = {o.amount for o in tied if o.source == "merchant" and o.currency == "INR"
                     and o.kind in ("refund_approved", "refund_promised") and o.amount}
        claims = {o.amount for o in s.observations if o.kind in ("refund_approved", "refund_promised") and o.amount}
        if clues.promised_amount:
            claims.add(clues.promised_amount)
        if len(claims) > 1 or "refund_contested" in reports:
            issues.add("contested_terms")
            missing.append("Merchant decision, return or cancellation terms and supporting records.")
        elif len(decisions) == 1:
            expected = next(iter(decisions))
        elif not (reversed_total and not net and not refunds):
            missing.append("Dated merchant decision with purchase reference and approved INR amount.")
        if s.trace and not s.trace.linked:
            missing.append("Merchant trace or corrected reference to allocate the credit.")
        if (expected and expected > tx.amount or expected and refunded > expected
                or (reversed_total or pending) and (expected or refunds)
                or "refund_not_submitted" in facts and refunds
                or facts.intersection({"confirmation_not_received", "no_charge_slip", "non_customer_failure"})):
            issues.add("competing_recovery")
        if expected and not refunds and "refund_not_submitted" not in facts:
            missing.append("Confirm submission and trace any unlinked credit before allocating recovery.")
        if expected and not missing and not issues:
            allocated = refunded
            balance = expected - allocated
        states = {r.status for r in refunds.values() if r.refund_id not in posted}
        if s.trace and not s.trace.linked:
            movement, step = "unmatched_reference", "Request the merchant trace. Leave unmatched credits unallocated."
        elif reversed_total and not net and not refunded:
            movement, step = "payment_reversed", "Explain the reversal. Exclude overlapping recovery."
        elif "ISSUER_RECEIVED" in states:
            movement, step = "issuer_received", "Request an issuer posting trace."
        elif states.intersection({"PROCESSING", "INITIATED"}):
            movement, step = "refund_processing", "Trace processing and check for replacement credits."
        elif balance == ZERO:
            movement, step = "refund_credited", "Explain the linked posted credits."
        elif "FAILED" in states:
            movement, step = "refund_failed", "Request the originating party’s replacement trace."
        elif refunded:
            movement, step = "partial_refund" if balance else "credit_observed", "Verify allocation and any remaining amount."
        elif "refund_not_submitted" in facts:
            movement, step = "reported_not_submitted", "Ask the merchant to confirm submission and supply a trace."
        else:
            movement, step = "submission_unverified", "Obtain the merchant submission record and refund reference."
            if not s.trace:
                missing.append("Merchant submission status or reference.")
        if states and balance == ZERO and states != {"FAILED"}:
            issues.add("potential_overpayment")
    elif not gross:
        timeout = any(o.kind == "timeout" and o.source == "processor"
                      and any(a.authorized_at and a.authorized_at <= o.observed_at for a in p.authorizations)
                      for o in tied)
        movement = "timeout_after_approval" if timeout else "authorization_hold" if hold else "no_posted_debit"
        step = "Check capture and release with operations. Do not promise a release time."
        if tx.processing_status == "UNKNOWN" and not timeout:
            missing.append("Processor trace establishing the checkout sequence.")
    else:
        absent = ("no_charge_slip" if tx.channel == "POS" else "confirmation_not_received") in facts
        processor_failure = any(o.kind == "non_customer_failure" and o.source == "processor" for o in tied)
        if "payment_confirmed" in facts and facts.intersection({"no_charge_slip", "confirmation_not_received",
                                                                 "payment_failed"}):
            issues.add("conflicting_acceptance")
        if reversed_total and not net:
            movement, step = "payment_reversed", "Explain restoration by the posted reversal."
        elif pending:
            movement, step = "reversal_pending", "Trace the pending reversal and check for the actual credit."
        elif "fulfilment_failed" in facts:
            movement, step = "fulfilment_failed", "Check merchant fulfilment and any separate refund decision."
        elif reversed_total:
            movement, step = "partial_reversal", "Trace the remaining debit with operations."
        if "fulfilment_failed" in facts and absent:
            issues.add("conflicting_acceptance")
        if absent and processor_failure and not issues:
            recoverable = net
            day = tx.initiated_at.astimezone(INDIA).date()
            if day >= date(2019, 10, 15):
                deadline = day + timedelta(days=5)
                clock = ("restored_receipt_unknown" if not net else
                         "overdue" if cutoff.astimezone(INDIA).date() > deadline else "open")
                if clock == "open":
                    step = f"Check reversal by {deadline.isoformat()} India time and review any residual afterwards."
                elif clock == "overdue":
                    step = "Refer outstanding recovery for overdue remedy assessment. Verify issuer receipt."
                else:
                    missing.append("Issuer receipt date to establish reversal timeliness.")
                    if any(e.reversal_id and e.posted_at.astimezone(INDIA).date() > deadline
                           for e in entries.values()):
                        late_posting = True
                        missing.append("Operations must review the late customer posting separately.")
            else:
                clock = "unverified"
                missing.append("Applicable historical failed-payment rule.")
        elif net and "payment_confirmed" not in facts and "fulfilment_failed" not in facts:
            clock = "unverified"
            missing.append("Merchant confirmation history and processor record of a non-customer failure.")
    if not linked:
        expected = allocated = balance = recoverable = deadline = None
    if issues:
        allocated = balance = recoverable = deadline = None
        if clock != "not_applicable":
            clock = "unverified"
        missing.append("Operations review of conflicting records, entitlement or overlapping recovery.")
        step = "Reconcile conflicting evidence before considering further recovery."
    return Financial(
        association="linked" if linked else "candidate", issue="refund" if refund_issue else "payment",
        movement=movement, gross_posted_debits=gross,
        outstanding_hold=hold, posted_reversal_credits=reversed_total, posted_refund_credits=refunded,
        net_deduction=net if linked and not unallocated else None,
        purchase_obligation=s.receipt.amount if s.receipt and matches_receipt(tx, s.receipt) else None,
        expected_refund=expected, allocated_refund=allocated, refund_balance=balance, recoverable=recoverable,
        unallocated_credits=unallocated, clock=clock, deadline=deadline, late_posting=late_posting, missing=tuple(missing),
        review_required=bool(issues), next_step=step,
    )


def route(f: Financial, assertion: Assertion, disputes: tuple[DisputeSource, ...], cutoff: datetime) -> Route:
    statuses = tuple(d.status for d in disputes)
    action, step = "financial_review", f.next_step
    if assertion == "denied":
        action, step = "urgent_review", "Escalate unrecognized activity immediately. Avoid duplicate filing."
    elif f.review_required:
        action = "manual_review"
        if disputes:
            step += " Review prior cases and avoid duplicate filing."
    elif disputes and f.association == "linked":
        category = "MISSING_REFUND" if f.issue == "refund" else "FAILED_PAYMENT"
        amount = f.refund_balance if f.issue == "refund" else f.net_deduction
        if all(d.category == category and d.disputed_amount == amount and
               d.status in ("OPEN", "UNDER_REVIEW", "AWAITING_INFORMATION") for d in disputes):
            action, step = "existing_dispute", "Follow up through the existing case. Avoid a second filing."
            if f.clock == "overdue":
                step += " Refer the passed recovery deadline for review within that case."
            if any(d.due_at and cutoff > d.due_at for d in disputes):
                step += " Review the passed case due date."
        else:
            action, step = "manual_review", "Check prior scope, status and recovery overlap before any new case."
    elif f.late_posting:
        action, step = "manual_review", "Trace issuer receipt and review the late posting."
    elif assertion != "ordinary" or f.missing:
        action = "clarify"
        step = "Confirm which payment was authorized." if assertion != "ordinary" else " ".join(f.missing)
    elif f.clock == "overdue":
        action = "manual_review"
    return Route(action=action, instruction=step, dispute_statuses=statuses)


def describe(f: Financial) -> str:
    parts = [f.movement.replace("_", " ").capitalize(),
             f"Posted debits INR {f.gross_posted_debits:.2f}",
             f"Reversal credits INR {f.posted_reversal_credits:.2f}",
             f"Refund credits INR {f.posted_refund_credits:.2f}",
             f"Net deduction INR {f.net_deduction:.2f}" if f.net_deduction is not None else "Purchase net unknown"]
    if f.association == "candidate":
        parts.insert(0, "Unconfirmed candidate only")
    if f.outstanding_hold is not None:
        parts.append(f"Separate hold INR {f.outstanding_hold:.2f}")
    if f.recoverable is not None:
        parts.append(f"Unrestored debit INR {f.recoverable:.2f}")
    if f.expected_refund is not None:
        parts.append(f"Submitted merchant decision INR {f.expected_refund:.2f}")
    if f.refund_balance is not None:
        parts.append(f"Remaining against that decision INR {f.refund_balance:.2f}")
    if f.unallocated_credits:
        parts.append(f"Unallocated credits INR {f.unallocated_credits:.2f} excluded")
    return ". ".join(parts) + "."

"""Hand-calculated examples independent of generated banking cases."""

from datetime import date
from decimal import Decimal

import pytest

from app.agent.graph import M2_SNAPSHOT
from app.investigations.contracts import Observation
from app.rules.financial import Sources, review
from test_reconciliation import (
    SINGLE, CREDIT, DEBIT, FIRST, RECEIPT, REFUND, REFUND_CREDIT, REVERSAL, at, uid,
)


def merchant(kind, amount=None, source="merchant"):
    return Observation(source=source, kind=kind, order_reference="ORDER-1", observed_at=at(8),
                       amount=amount, currency="INR")


def posting(n, value):
    refund = REFUND.model_copy(update={"refund_id": uid(n), "amount": Decimal(value)})
    entry = REFUND_CREDIT.model_copy(update={"refund_id": uid(n), "entry_id": uid(n+100),
                                            "amount": Decimal(value)})
    return refund, entry


def compute(payment, *items, cutoff=M2_SNAPSHOT):
    return review(Sources(payment=payment, observations=items, receipt=RECEIPT), cutoff)


def test_partial_replacement_and_duplicate_observation():
    a, x = posting(21, "20.00")
    b, y = posting(22, "15.00")
    failed = REFUND.model_copy(update={"status": "FAILED", "failed_at": at(13)})
    p = SINGLE.model_copy(update={"refunds": (a, b, failed), "ledger_entries": (DEBIT, x, x, y)})
    result = compute(p, merchant("refund_approved", "60.00"))
    assert result.net_deduction == Decimal("65.13")
    assert result.allocated_refund == Decimal("35.00")
    assert result.refund_balance == Decimal("25.00")
    assert result.outstanding_excess is None
    assert compute(p, merchant("refund_approved", "35.00")).refund_balance == 0
    assert compute(p, merchant("refund_approved", "35.00", "customer")).expected_refund is None
    assert compute(p).refund_balance is None
    assert compute(p, merchant("refund_approved", "20.00")).review_required


def test_overlapping_restoration():
    r = REVERSAL.model_copy(update={"clearing_id": FIRST.clearing_id})
    restored = SINGLE.model_copy(update={"reversals": (r,), "ledger_entries": (DEBIT, CREDIT)})
    result = compute(restored, merchant("refund_approved", "100.13"))
    assert result.net_deduction == result.posted_refund_credits == 0
    assert result.refund_balance is None and result.review_required
    both = restored.model_copy(update={"refunds": (REFUND,), "ledger_entries": (DEBIT, CREDIT, REFUND_CREDIT)})
    result = compute(both, merchant("refund_approved", "100.13"))
    assert result.net_deduction == Decimal("-100.13") and result.review_required
    assert result.refund_balance is None
    assert compute(restored.model_copy(update={"ledger_entries": (DEBIT,)})).review_required


@pytest.mark.parametrize("channel,condition", [("POS", "no_charge_slip"), ("ECOMMERCE", "confirmation_not_received")])
def test_calendar_and_qualification(channel, condition):
    p = SINGLE.model_copy(update={"transaction": SINGLE.transaction.model_copy(update={"channel": channel})})
    failure = merchant("non_customer_failure", source="processor")
    qualified = (merchant(condition), failure)
    # India midnight at the end of 6 January is 18:30 UTC.
    last = compute(p, *qualified, cutoff=at(5*1440+1109))
    assert last.deadline == date(2026, 1, 6) and last.clock == "open"
    late = compute(p, *qualified, cutoff=at(5*1440+1110))
    assert late.clock == "overdue" and late.recoverable == Decimal("100.13")
    assert compute(p, merchant("confirmation_unknown"), failure).deadline is None
    assert compute(p, merchant(condition)).deadline is None
    assert compute(p, merchant(condition, source="customer"), failure).deadline is None
    assert compute(p, merchant("fulfilment_failed"), failure).deadline is None


@pytest.mark.parametrize("status,expected", [
    ("PROCESSING", "refund_processing"), ("ISSUER_RECEIVED", "issuer_received"),
    ("FAILED", "refund_failed"), ("INITIATED", "refund_processing"),
])
def test_status_is_not_money(status, expected):
    row = REFUND.model_copy(update={"status": status, "failed_at": at(13) if status == "FAILED" else None,
                                    "issuer_received_at": at(12) if status == "ISSUER_RECEIVED" else None})
    f = compute(SINGLE.model_copy(update={"refunds": (row,)}), merchant("refund_approved", "55.00"))
    assert f.movement == expected and f.posted_refund_credits == 0
    assert f.refund_balance == Decimal("55.00") and f.deadline is None
    assert f.net_deduction == Decimal("100.13")


def test_customer_claim_and_merchant_offer_disagree():
    f = compute(SINGLE, merchant("refund_promised", "42"), merchant("refund_promised", "75", "customer"),
                merchant("returned"))
    assert f.review_required and f.expected_refund is f.refund_balance is None
    assert f.net_deduction == Decimal("100.13")


def test_timeout_and_authorization_are_separate():
    tx = SINGLE.transaction.model_copy(update={"processing_status": "UNKNOWN"})
    auth = SINGLE.authorizations[0].model_copy(update={"status": "APPROVED"})
    p = SINGLE.model_copy(update={"transaction": tx, "authorizations": (auth,), "ledger_entries": (), "clearings": ()})
    f = compute(p, merchant("timeout", source="processor"))
    assert f.outstanding_hold == Decimal("100.13") and f.net_deduction == 0
    assert f.movement == "timeout_after_approval" and f.deadline is None
    assert compute(p).movement == "authorization_hold"
    assert compute(p, merchant("timeout", source="customer")).missing


def test_uncertain_merchant_evidence_does_not_start_clock():
    for kind in ("confirmation_unknown", "payment_failed", "cancelled", "returned"):
        f = compute(SINGLE, merchant(kind))
        assert f.net_deduction == Decimal("100.13") and f.deadline is f.recoverable is None
        assert f.missing
    assert compute(SINGLE, merchant("payment_confirmed"), merchant("no_charge_slip")).review_required
    pending = REVERSAL.model_copy(update={"clearing_id": FIRST.clearing_id, "status": "PENDING", "completed_at": None})
    f = compute(SINGLE.model_copy(update={"reversals": (pending,)}), merchant("confirmation_unknown"))
    assert f.movement == "reversal_pending" and f.net_deduction == Decimal("100.13")
    assert f.deadline is None


def test_qualified_timing_and_overlapping_disputes():
    from app.rules.financial import route
    from app.rules.routing import DisputeSource

    f = compute(SINGLE, merchant("no_charge_slip"), merchant("non_customer_failure", source="processor"))
    record = DisputeSource(dispute_id=uid(901), transaction_id=uid(1), status="OPEN", category="FAILED_PAYMENT",
                           disputed_amount="100.13", opened_at=at(12), due_at=at(100), closed_at=None)
    def action(*records):
        return route(f, "ordinary", records, M2_SNAPSHOT)

    assert action().action == "manual_review"
    assert action(record).action == "existing_dispute" and "passed" in action(record).instruction
    assert route(f, "denied", (record,), M2_SNAPSHOT).action == "urgent_review"
    assert action(record.model_copy(update={"category": "MISSING_REFUND"})).action == "manual_review"
    assert action(record.model_copy(update={"status": "CLOSED", "closed_at": at(120)})).action == "manual_review"
    assert action(record.model_copy(update={"disputed_amount": Decimal("50")})).action == "manual_review"


def test_time_scoped_reversal_evidence():
    restored = REVERSAL.model_copy(update={"clearing_id": FIRST.clearing_id})
    payment = SINGLE.model_copy(update={"reversals": (restored,), "ledger_entries": (DEBIT, CREDIT)})
    f = compute(payment, merchant("no_charge_slip"), merchant("non_customer_failure", source="processor"))
    assert f.clock == "restored_receipt_unknown" and f.recoverable == 0
    assert f.posted_reversal_credits == Decimal("100.13") and f.posted_refund_credits == 0
    with pytest.raises(ValueError):
        compute(payment, cutoff=at(10))


def test_validated_policy_and_stored_time_boundary(monkeypatch):
    from unittest.mock import Mock
    from app.agent.budget import InvestigationBudget
    from app.agent.finalization import Explanation
    from app.agent.graph import InvestigationOutcome
    from app.investigations.contracts import InvestigationResult
    from app.investigations.persistence import deserialize_outcome, serialize_outcome
    from app.investigations.policy_v4 import Event
    from app.retrieval import recommend
    from app.retrieval.corpus import SOURCES
    from app.retrieval.search import Parent, Retrieval
    from app.rules.financial import describe, route

    inputs = Sources(payment=SINGLE, receipt=RECEIPT, observations=(
        merchant("no_charge_slip"), merchant("non_customer_failure", source="processor")))
    f = review(inputs, M2_SNAPSHOT)
    out = InvestigationOutcome(
        InvestigationResult(status="unresolved", net_deduction=Decimal("100.13")), None, "determined", None,
        InvestigationBudget().metrics(0.1), Explanation(describe(f), "deterministic"), assertion="ordinary",
        routing=route(f, "ordinary", (), M2_SNAPSHOT), events=(Event(channel="POS", initiated_at=at(0)),),
        sources=inputs, financial=f,
    )
    parents = tuple(Parent(p.section_id, source, p.locator, "Synthetic", p.locator, p.authority, ())
                    for p in recommend.PROVISIONS.values() for source in SOURCES if source.source_id == p.source_id)
    retrieval = Mock()
    monkeypatch.setattr(recommend, "retriever", lambda engine: retrieval)
    monkeypatch.setattr(recommend, "Gemini", Mock(side_effect=AssertionError))
    retrieval.search.return_value = Retrieval("rrf", (), parents, len(parents), "no_matches")
    result = recommend.recommend(out, Mock())
    assert result.policy.metrics.logical_calls == 0
    citations = {p.locator for p in result.policy.recommendation.citations}
    assert "p.4 rows 2(b)–2(c), shared cells" in citations
    assert {"p.3 Annex General Instructions ¶4", "p.3 Annex General Instructions ¶5"} <= citations
    raw = serialize_outcome(result)
    assert deserialize_outcome(raw) == result
    for key, bad in [("deadline", "2026-01-02"), ("recoverable", "200"), ("movement", "resolved")]:
        with pytest.raises(ValueError):
            deserialize_outcome({**raw, "financial": {**raw["financial"], key: bad}})
    retrieval.search.side_effect = RuntimeError
    fallback = recommend.recommend(out, Mock())
    assert fallback.policy.recommendation.failure == "retrieval_failed"
    assert fallback.policy.recommendation.citations == ()
    assert deserialize_outcome(serialize_outcome(fallback)) == fallback


def test_delayed_posting_does_not_prove_issuer_receipt():
    from app.rules.financial import route
    restored = REVERSAL.model_copy(update={"clearing_id": FIRST.clearing_id})
    late = CREDIT.model_copy(update={"posted_at": at(7*1440)})
    payment = SINGLE.model_copy(update={"reversals": (restored,), "ledger_entries": (DEBIT, late)})
    f = compute(payment, merchant("no_charge_slip"), merchant("non_customer_failure", source="processor"))
    assert f.net_deduction == 0 and f.late_posting and f.clock == "restored_receipt_unknown"
    assert route(f, "ordinary", (), M2_SNAPSHOT).action == "manual_review"


def test_partial_reversal_plus_refund_is_not_a_full_reversal():
    partial = Decimal("40.00")
    reversal = REVERSAL.model_copy(update={"clearing_id": FIRST.clearing_id, "amount": partial})
    credit = CREDIT.model_copy(update={"amount": partial})
    refund, other = posting(222, "60.13")
    payment = SINGLE.model_copy(update={"refunds": (refund,), "reversals": (reversal,),
                                         "ledger_entries": (DEBIT, credit, other)})
    result = compute(payment, merchant("refund_approved", "60.13"))
    assert result.net_deduction == 0 and result.refund_balance is None
    assert result.review_required and result.movement == "credit_observed"


def test_original_mixed_credit_v5_remains_readable_only_with_matching_postings():
    from app.agent.budget import InvestigationBudget
    from app.investigations.contracts import InvestigationResult
    from app.investigations.persistence import OutcomeV5, deserialize_outcome
    from app.rules.financial import describe, route

    amount = Decimal("40.00")
    rev = REVERSAL.model_copy(update={"clearing_id": FIRST.clearing_id, "amount": amount})
    refund, other = posting(222, "60.13")
    p = SINGLE.model_copy(update={"refunds": (refund,), "reversals": (rev,),
                                  "ledger_entries": (DEBIT, CREDIT.model_copy(update={"amount": amount}), other)})
    sources = Sources(payment=p, receipt=RECEIPT)
    old = review(sources, M2_SNAPSHOT).model_copy(update={"movement": "payment_reversed"})
    raw = OutcomeV5(
        version="v5", kind="payment_review", sources=sources, financial=old, discovery=None,
        assertion="ordinary", routing=route(old, "ordinary", (), M2_SNAPSHOT), dispute_sources=(),
        result=InvestigationResult(status="unresolved", net_deduction="0.00"),
        termination_reason="indeterminate", explanation=describe(old),
        metrics=InvestigationBudget().metrics(0.1), policy=None,
    ).model_dump(mode="json")
    restored = deserialize_outcome(raw)
    assert restored.routing.action == "manual_review" and restored.financial == old
    raw["sources"]["payment"]["ledger_entries"][1]["amount"] = "39.00"
    with pytest.raises(ValueError):
        deserialize_outcome(raw)

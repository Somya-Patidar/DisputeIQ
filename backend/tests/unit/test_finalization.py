"""Check application grounding independently of Gemini's interpretation quality."""

from decimal import Decimal
from uuid import UUID

import pytest
from pydantic import ValidationError

from app.agent.finalization import Assessment, Claim, Fact, grounded
from app.rules.reconciliation import ReconciliationResult

FACTS = tuple(
    Fact(f"fact_{i}_000000000001", kind, basis, text)
    for i, (kind, basis, text) in enumerate((
        ("receipt", "observed", "Receipt INR 20.00"),
        ("debits", "observed", "Two debits totaling INR 40.00"),
        ("reversal", "observed", "Reversal credit INR 20.00"),
        ("refund", "not_verified", "No refund posting verified"),
        ("balance", "calculated", "Net INR 20.00, excess INR 0.00"),
        ("dispute", "not_verified", "No visible dispute"),
    ), 1)
)
RECEIPT, DEBITS, REVERSAL, REFUND, BALANCE, DISPUTE = (f.ref for f in FACTS)
RESULT = ReconciliationResult(
    determination="determined", transaction_id=UUID(int=1), receipt_reference="order",
    purchase_obligation="20.00", gross_posted_debits="40.00", posted_reversal_credits="20.00",
    posted_refund_credits="0.00", net_deduction="20.00", outstanding_excess="0.00",
    entry_ids=(), authorization_ids=(), clearing_ids=(), reversal_ids=(), refund_ids=(),
    reasons=("duplicate_reversed",),
)
TWICE = Claim(topic="charged_twice", verdict="supported", evidence=(DEBITS, RECEIPT))
CORRECTED = Claim(topic="excess_remains", verdict="contradicted", evidence=(BALANCE, REVERSAL))
UNKNOWN = Claim(topic="refund_posted", verdict="insufficient_evidence", evidence=(REFUND,))


def test_mixed_claims() -> None:
    answer = Assessment(claims=(TWICE, CORRECTED, UNKNOWN), findings=(DEBITS, REVERSAL, REFUND),
                        concerns=("refund_posted",))
    assert grounded(answer, FACTS, RESULT)
    with pytest.raises(ValidationError):
        answer.claims[0].verdict = "contradicted"
    assert not grounded(answer, FACTS, RESULT.model_copy(update={"determination": "indeterminate"}))


@pytest.mark.parametrize("topic,verdict,ref", [
    ("charged_twice", "supported", "fact_2_000000000002"),
    ("charged_twice", "supported", DISPUTE),
    ("charged_twice", "supported", RECEIPT),
    ("charged_twice", "contradicted", DEBITS),
    ("excess_remains", "supported", BALANCE),
    ("excess_remains", "contradicted", REVERSAL),
    ("refund_posted", "supported", REVERSAL),
    ("refund_posted", "supported", REFUND),
    ("dispute_recorded", "supported", DISPUTE),
    ("dispute_recorded", "contradicted", DISPUTE),
    ("reversal_posted", "supported", REFUND),
    ("reversal_posted", "insufficient_evidence", REVERSAL),
    ("unclear", "supported", DEBITS),
])
def test_wrong_proof(topic: str, verdict: str, ref: str) -> None:
    claim = Claim(topic=topic, verdict=verdict, evidence=(ref,))
    answer = Assessment(claims=(claim,), findings=(ref,),
                        concerns=(topic,) if verdict == "insufficient_evidence" else ())
    assert not grounded(answer, FACTS, RESULT)


@pytest.mark.parametrize("claims,findings,concerns", [
    ((TWICE,), (REFUND,), ()), ((TWICE,), (DEBITS, DEBITS), ()),
    ((TWICE, TWICE), (DEBITS,), ()), ((TWICE,), (DEBITS,), ("unclear",)),
    ((UNKNOWN,), (REFUND,), ()), ((UNKNOWN,), (REFUND,), ("dispute_recorded",)),
    ((TWICE, TWICE.model_copy(update={"verdict": "contradicted"})), (DEBITS,), ()),
    ((TWICE.model_copy(update={"evidence": (DEBITS, DISPUTE)}),), (DEBITS,), ()),
])
def test_inconsistent_assessment(claims: tuple, findings: tuple, concerns: tuple) -> None:
    assert not grounded(Assessment(claims=claims, findings=findings, concerns=concerns), FACTS, RESULT)


def test_reversal_requires_credit() -> None:
    answer = Assessment(claims=(Claim(topic="reversal_posted", verdict="supported",
                                      evidence=(REVERSAL,)),), findings=(REVERSAL,), concerns=())
    assert grounded(answer, FACTS, RESULT)
    no_credit = RESULT.model_copy(update={"posted_reversal_credits": Decimal("0.00"),
                                          "reasons": ("duplicate_debit",)})
    assert not grounded(answer, FACTS, no_credit)


@pytest.mark.parametrize("topic,ref", [("refund_posted", REFUND), ("dispute_recorded", DISPUTE)])
def test_unverified_event_requires_its_own_reference(topic: str, ref: str) -> None:
    claim = Claim(topic=topic, verdict="insufficient_evidence", evidence=())
    answer = Assessment(claims=(claim,), findings=(), concerns=(topic,))
    assert not grounded(answer, FACTS, RESULT)
    cited = claim.model_copy(update={"evidence": (ref,)})
    assert grounded(Assessment(claims=(cited,), findings=(ref,), concerns=(topic,)), FACTS, RESULT)


@pytest.mark.parametrize("key,value", [
    ("amount", "9000.00"), ("status", "resolved"), ("policy", "eligible"),
    ("transaction_id", "forged"), ("date", "tomorrow"), ("action", "refund"),
])
def test_no_authoritative_fields(key: str, value: str) -> None:
    with pytest.raises(ValidationError):
        Claim.model_validate({**TWICE.model_dump(), key: value})
    with pytest.raises(ValidationError):
        Assessment.model_validate({"claims": [TWICE], "findings": [DEBITS], "concerns": [],
                                   key: value})

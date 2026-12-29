"""Use the offline financial graph and validated V4 storage, without any API or DB."""

from dataclasses import replace
from decimal import Decimal

import pytest

from app.agent.budget import InvestigationBudget
from app.agent.graph import run_investigation
from app.investigations.persistence import deserialize_outcome, serialize_outcome
from app.investigations.policy_v4 import (
    PROVISIONS, PolicyRecord, Selection, aliases, render, requirements_v4,
)
from app.rules.registration import DuplicateScope, Withheld, candidate
from test_investigation_graph import CASE, OTHER, TX, attempt, page, reversed_payment, script


def verified(script):
    case = CASE.model_copy(update={
        "complaint": CASE.complaint.model_copy(update={"payment_recognition": "recognized"})})
    out = run_investigation(case, script.engine)
    req = requirements_v4(out, out.events)
    supplied = tuple(PROVISIONS[k] for k in req.mandatory)
    selection = Selection(action="financial_review", finding="F1", citations=tuple(aliases(supplied)))
    budget = InvestigationBudget()
    budget.request(final=True)
    budget.attempt()
    policy = PolicyRecord(events=out.events, requirements=req, ranked=(), supplied=supplied,
                          selection=selection, recommendation=render(out, req, supplied, selection, None),
                          metrics=budget.metrics(0))
    return case.complaint, deserialize_outcome(serialize_outcome(replace(out, policy=policy)))


@pytest.mark.parametrize("paired", [False, True])
def test_validated_order_scope(script, paired):
    if paired:
        retry = OTHER.model_copy(update={"merchant_order_reference": "order"})
        script.search.return_value = page(TX, retry)
        script.payment.side_effect = [attempt(TX, 20), attempt(retry, 30)]
    complaint, out = verified(script)
    result = candidate(complaint, out)
    assert isinstance(result, DuplicateScope)
    assert result.amount == Decimal("19.55")
    assert result.transactions == ((TX.transaction_id, OTHER.transaction_id) if paired else (TX.transaction_id,))
    assert len(set(result.debits)) == 2
    assert candidate(complaint, replace(out, provenance=None)) == Withheld.EVIDENCE
    assert candidate(complaint, replace(out, policy=None)) == Withheld.POLICY
    for action in ("urgent_review", "manual_review", "clarify", "existing_dispute"):
        route = out.routing.model_copy(update={"action": action})
        assert candidate(complaint, replace(out, routing=route)) == Withheld.ROUTING


def test_partial_correction_with_residual_is_not_a_proposal(script):
    script.payment.return_value = reversed_payment("4.55")
    complaint, out = verified(script)
    assert out.result.outstanding_excess == Decimal("15.00")
    assert candidate(complaint, out) == Withheld.FINDING

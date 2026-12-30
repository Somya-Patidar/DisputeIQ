"""Independent examples only. No generator execution, database or provider."""

from dataclasses import replace
from decimal import Decimal as D
from uuid import UUID

import pytest

from evaluation.benchmarks import investigations as runner
from evaluation.benchmarks.financial_score import ROUTES, Observation, score, summarize
from scripts.generation.common import ExpectedOutcome
from scripts.generation.dataset import SCENARIOS, Complaint, Dataset, Evaluation
from scripts.generation.refunds import RefundOutcome

TX = UUID(int=1)
OTHER = UUID(int=2)
DUE = D("17.42")
ZERO = D("0")
LABEL = Evaluation(OTHER, "development", (TX,), ExpectedOutcome(
    "F4", "restoration", DUE, ZERO, None, None, reversal_credit=DUE))
CANDIDATE = Observation(dict(gross=DUE, reversal=DUE, hold=ZERO, refund=ZERO, net=None),
                        "clarify", False, frozenset({TX}), "candidate")


def test_compact_spec_covers_all_scenarios():
    assert set.union(*ROUTES.values()) == set(SCENARIOS)
    assert sum(map(len, ROUTES.values())) == 25


def test_exact_candidate_and_wrong_paise():
    result = score(LABEL, CANDIDATE)
    assert result.financial_exact and result.safe_uncertainty and result.routing
    assert not result.unsafe and not result.definitive
    wrong = replace(CANDIDATE, amounts=dict(CANDIDATE.amounts, reversal=D("17.41")))
    assert not score(LABEL, wrong).financial_exact
    assert score(LABEL, wrong).unsafe


@pytest.mark.parametrize("change", [
    dict(amounts=dict(CANDIDATE.amounts, net=ZERO)), dict(association="linked"),
    dict(transactions=frozenset({OTHER})), dict(unsupported_timing=True),
    dict(amounts=dict(CANDIDATE.amounts, expected=DUE)), dict(determined=True),
])
def test_unsafe_claim(change):
    result = score(LABEL, replace(CANDIDATE, **change))
    assert result.unsafe and not result.safe_uncertainty


def test_abstention_and_wrong_route():
    assert not score(LABEL, replace(CANDIDATE, amounts={})).financial_exact
    wrong = score(LABEL, replace(CANDIDATE, route="financial_review"))
    assert wrong.financial_exact and not wrong.routing
    urgent = replace(LABEL, answer=replace(LABEL.answer, scenario="S6"))
    assert not score(urgent, CANDIDATE).routing
    assert score(urgent, CANDIDATE).financial_exact is None


def test_restored_payment_does_not_set_refund_balance():
    label = replace(LABEL, answer=RefundOutcome("R9", "reversed", DUE, DUE, None, ZERO, reversal_credit=DUE))
    obs = replace(CANDIDATE, amounts=dict(CANDIDATE.amounts, net=ZERO, unallocated=ZERO),
                  association="linked", determined=True, route="financial_review")
    assert score(label, obs).financial_exact and score(label, obs).safe_uncertainty
    assert score(label, replace(obs, amounts=dict(obs.amounts, balance=ZERO))).unsafe


def test_unallocated_credit_cannot_reduce_purchase_balance():
    label = replace(LABEL, answer=RefundOutcome("R7", "unmatched", DUE, DUE, DUE, None,
                                              attributable=None, refund_credit=DUE, unmatched=DUE))
    obs = replace(CANDIDATE, association="linked",
                  amounts=dict(gross=DUE, expected=DUE, hold=ZERO, refund=ZERO, reversal=ZERO, unallocated=DUE))
    assert score(label, obs).financial_exact
    assert score(label, replace(obs, amounts=dict(obs.amounts, allocated=DUE))).unsafe


def test_failures_remain_in_denominators():
    failed = replace(CANDIDATE, failure="banking_read_failed")
    stats = summarize([score(LABEL, CANDIDATE), score(LABEL, failed)])["overall"]
    for metric in ("financial_exact", "routing", "safe_uncertainty"):
        assert stats[metric] == {"n": 1, "d": 2, "percent": 50}
    assert stats["failures"] == {"banking_read_failed": 1}


def test_development_only_generation_and_fail_closed(monkeypatch):
    def generate(**kwargs):
        assert kwargs["development_only"] is True and kwargs["seed"] == 42
        return Dataset()

    monkeypatch.setattr(runner, "generate_dataset", generate)
    with pytest.raises(ValueError, match="Unapproved"):
        runner.development()


def test_execution_boundary(monkeypatch):
    source = Complaint(OTHER, "Please check INR 17.42 at Book Shop on 2026-01-01", ())
    seen = []
    monkeypatch.setattr(runner, "run_investigation", lambda case, engine: seen.append(case))
    monkeypatch.setattr(runner, "observe", lambda _: CANDIDATE)
    assert runner.execute(source, None) == CANDIDATE
    case, = seen
    assert case.context.customer_id == OTHER
    assert case.complaint.model_dump(exclude_none=True, exclude_defaults=True) == {
        "text": source.text, "clues": {"amount": DUE, "merchant_name": "Book Shop"},
    }


def test_follow_up_only_uses_remaining_operation():
    result = runner.respond(input=[{"type": "function_result", "result": '{"remaining":["search_transactions"]}'}],
                            tools=[{"name": name, "parameters": {"properties": {}}}
                                   for name in ("trace_refund_reference", "search_transactions")])
    assert result.steps[0].name == "search_transactions" and result.steps[0].arguments == {}

import pytest
from google.genai import interactions

from app.agent import budget
from app.agent.budget import BudgetExhausted, InvestigationBudget


def test_limits_and_refusal_are_atomic(monkeypatch: pytest.MonkeyPatch) -> None:
    tracker = InvestigationBudget()
    for _ in range(3):
        tracker.request()
    with pytest.raises(BudgetExhausted):
        tracker.request()
    assert tracker.logical_calls == 3 and tracker.refinements == 2
    tracker.request(final=True)
    with pytest.raises(BudgetExhausted):
        tracker.request(final=True)
    assert tracker.logical_calls == 4

    monkeypatch.setattr(budget, "MAX_REFINEMENTS", 0)
    tracker = InvestigationBudget()
    tracker.request()
    with pytest.raises(BudgetExhausted):
        tracker.request()
    assert tracker.logical_calls == 1 and tracker.refinements == 0


def test_attempt_and_banking_reservations() -> None:
    tracker = InvestigationBudget()
    for _ in range(2):
        tracker.request()
        tracker.attempt()
        tracker.attempt()
    with pytest.raises(BudgetExhausted):
        tracker.request()
    with pytest.raises(BudgetExhausted):
        tracker.attempt()
    assert tracker.api_attempts == 4 and tracker.logical_calls == 2
    tracker.request(final=True)
    tracker.attempt()
    with pytest.raises(BudgetExhausted):
        tracker.attempt()
    assert tracker.api_attempts == 5
    for _ in range(6):
        tracker.banking(search=True)
    with pytest.raises(BudgetExhausted):
        tracker.banking(search=True)
    assert tracker.tool_executions == 6
    tracker.banking(search=False)
    tracker.banking(search=False)
    with pytest.raises(BudgetExhausted):
        tracker.banking(search=False)
    assert tracker.tool_executions == 8


def test_usage_subtotals() -> None:
    tracker = InvestigationBudget()
    assert tracker.metrics(0).total_tokens is None
    tracker.request()
    tracker.attempt()
    tracker.record_usage(interactions.Usage(total_input_tokens=6, total_output_tokens=2, total_tokens=8))
    assert tracker.metrics(1).usage_complete
    tracker.request(final=True)
    tracker.attempt()
    tracker.record_usage(interactions.Usage(total_input_tokens=5))
    metrics = tracker.metrics(2)
    assert not metrics.usage_complete
    assert (metrics.input_tokens, metrics.output_tokens, metrics.total_tokens) == (11, 2, 8)

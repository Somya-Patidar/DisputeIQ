"""Exercise the installed Interactions SDK against an in-memory HTTP transport."""

import json
import os
from unittest.mock import Mock, patch

import httpx2
import pytest
from google import genai
from google.genai import interactions, types

from app.agent.budget import BudgetExhausted, InvestigationBudget
from app.banking.search import TransactionSearch
from app.config import LLMSettings
from app.llm.gemini import Gemini, GeminiError
from scripts import gemini_smoke as smoke


def output(text: str) -> dict:
    return {"status": "completed", "steps": [
        {"type": "model_output", "content": [{"type": "text", "text": text}]}
    ]}


def call(name: str, **args: object) -> dict:
    return {"status": "requires_action", "steps": [
        {"type": "thought", "signature": "YWJj"},
        {"type": "function_call", "id": "call-1", "name": name, "arguments": args},
    ]}


@pytest.fixture(autouse=True)
def transport(monkeypatch: pytest.MonkeyPatch) -> Mock:
    monkeypatch.setattr(os, "environ", {})
    monkeypatch.setitem(LLMSettings.model_config, "env_file", None)
    monkeypatch.setattr("socket.socket.connect", Mock(side_effect=AssertionError("network")))
    monkeypatch.setattr("app.llm.gemini.sleep", Mock())
    handler = Mock()
    client = genai.Client

    def offline(*, http_options: types.HttpOptions, **kwargs: object) -> genai.Client:
        http_options.client_args = {**(http_options.client_args or {}), "transport": httpx2.MockTransport(handler)}
        return client(http_options=http_options, **kwargs)

    monkeypatch.setattr(genai, "Client", Mock(side_effect=offline))
    return handler


@pytest.fixture
def settings() -> LLMSettings:
    return LLMSettings(_env_file=None, gemini_api_key=" dummy_marker ")


def test_lazy_missing_credentials(transport: Mock) -> None:
    with Gemini() as gemini:
        genai.Client.assert_not_called()
        with pytest.raises(GeminiError, match="missing Gemini credential"):
            gemini.send("hello")
    genai.Client.assert_not_called()
    transport.assert_not_called()


def test_text_history_and_close(settings: LLMSettings, transport: Mock) -> None:
    transport.side_effect = [httpx2.Response(200, json=output("one")),
                             httpx2.Response(200, json=output("two"))]
    with Gemini(settings) as gemini:
        genai.Client.assert_not_called()
        assert gemini.send("hello") == "one"
        assert gemini.send("more") == "two"
        genai.Client.assert_called_once()
        assert genai.Client.call_args.kwargs["api_key"] == "dummy_marker"
        assert "dummy_marker" not in repr(gemini)
        body = json.loads(transport.call_args.args[0].content)
        assert body["store"] is False
        assert body["model"] == "gemini-3.5-flash-lite"
        assert [s["type"] for s in body["input"]] == ["user_input", "model_output", "user_input"]
        assert body["input"][1]["content"][0]["text"] == "one"
        client = gemini._client
        assert client is not None
        close = Mock(wraps=client.close)
        client.close = close
    gemini.close()
    close.assert_called_once()


def test_smoke_flow(settings: LLMSettings, transport: Mock, capsys: pytest.CaptureFixture[str]) -> None:
    search = call("search_transactions", merchant_name=smoke.MERCHANT, amount="672.63")
    evidence = call("get_payment_evidence", transaction_id=str(smoke.TRANSACTION))
    details = output(json.dumps({
        "merchant_name": smoke.MERCHANT, "amount": "672.63", "category": "duplicate_deduction",
    }))
    details["usage"] = {"total_input_tokens": 10, "total_output_tokens": 5, "total_tokens": 15}
    transport.side_effect = [httpx2.Response(200, json=data) for data in (search, evidence, details)]
    assert smoke.run(settings) == 0
    first, second, third = [json.loads(c.args[0].content) for c in transport.call_args_list]
    assert first["input"][0]["content"][0]["text"] == smoke.COMPLAINT
    assert str(smoke.TRANSACTION) not in json.dumps(first)
    assert first["tools"] == second["tools"] == smoke.TOOLS
    assert second["input"][:-1] == first["input"] + search["steps"]
    assert second["input"][-1] == {
        "type": "function_result", "call_id": "call-1", "name": "search_transactions",
        "result": smoke.synthetic_result(),
    }
    assert "tools" not in third and isinstance(third["input"], str)
    assert third["response_format"]["schema"] == smoke.Details.model_json_schema()
    report = capsys.readouterr().out
    assert "Matched supplied transaction" in report and "(10, 5, 15)" in report
    assert "YWJj" not in report and "dummy_marker" not in report


def test_manual_result_ids(settings: LLMSettings, transport: Mock) -> None:
    transport.return_value = httpx2.Response(200, json=call("search_transactions", amount="1.00"))
    with Gemini(settings, tools=smoke.TOOLS) as gemini:
        calls = gemini.send("hello")
        assert not isinstance(calls, str)
        assert isinstance(smoke.validate_call(calls[0]), TransactionSearch)
        for message in ("continue", {}, {"wrong": "result"}):
            with pytest.raises(GeminiError):
                gemini.send(message)
        transport.assert_called_once()


@pytest.mark.parametrize("name,args", [
    ("unknown", {}), ("search_transactions", {}), ("search_transactions", {"amount": 1.25}),
    ("search_transactions", {"amount": "0"}), ("search_transactions", {"amount": "1.001"}),
    ("search_transactions", {"amount": "1", "customer_id": "forged"}),
    ("search_transactions", {"merchant_name": "name", "effective_at": "now"}),
    ("get_payment_evidence", {"transaction_id": "bad"}),
    ("get_payment_evidence", {"transaction_id": str(smoke.TRANSACTION)}),
    ("get_payment_evidence", {"transaction_id": str(smoke.TRANSACTION), "employee_id": "x"}),
])
def test_reject_invalid_calls(name: str, args: dict) -> None:
    step = interactions.FunctionCallStep(id="id", name=name, arguments=args)
    with pytest.raises(GeminiError, match="invalid arguments"):
        smoke.validate_call(step)


@pytest.mark.parametrize("data", [
    {}, {"status": "completed"}, output("  "), {"status": "failed"},
    {"status": "completed", "errors": [{"code": "safety", "message": "dummy_marker"}]},
    {"status": "completed", "steps": [{"type": "model_output", "error": {"code": 7}}]},
    call("unknown"), call("search_transactions") | {"status": "incomplete"},
])
def test_invalid_response(settings: LLMSettings, transport: Mock, data: dict) -> None:
    transport.return_value = httpx2.Response(200, json=data)
    with Gemini(settings) as gemini, pytest.raises(GeminiError) as caught:
        gemini.send("private_prompt")
    assert "dummy_marker" not in str(caught.value)
    transport.assert_called_once()


@pytest.mark.parametrize("text", ["dummy_marker", '{"amount": 1.25}', '{}'])
def test_structured_rejection(settings: LLMSettings, transport: Mock, text: str) -> None:
    transport.return_value = httpx2.Response(200, json=output(text))
    with Gemini(settings) as gemini, pytest.raises(GeminiError, match="invalid structured output"):
        gemini.structured("prompt", smoke.Details)


@pytest.mark.parametrize("code,reason,attempts", [
    (400, "request rejected", 1), (401, "authentication", 1), (403, "authentication", 1),
    (429, "quota", 1), (503, "temporary", 2), (504, "timeout", 2),
])
def test_http_failures(
    settings: LLMSettings, transport: Mock, code: int, reason: str, attempts: int,
) -> None:
    transport.side_effect = lambda request: httpx2.Response(
        code, json={"error": {"code": code, "message": "dummy_marker private_prompt"}},
    )
    with Gemini(settings) as gemini, pytest.raises(GeminiError, match=reason) as caught:
        gemini.send("private_prompt")
    assert transport.call_count == attempts
    assert "dummy_marker" not in str(caught.value) and "private_prompt" not in str(caught.value)
    assert caught.value.__suppress_context__


@pytest.mark.parametrize("failure,reason", [
    (httpx2.ReadTimeout, "timeout"), (httpx2.ConnectError, "connection"),
])
def test_transport_failures(
    settings: LLMSettings, transport: Mock, failure: type[Exception], reason: str,
) -> None:
    transport.side_effect = failure("dummy_marker")
    with Gemini(settings) as gemini, pytest.raises(GeminiError, match=reason):
        gemini.send("hello")
    assert transport.call_count == 2
    assert transport.call_args.args[0].extensions["timeout"]["read"] == 30


def test_no_smoke_retries(settings: LLMSettings, transport: Mock) -> None:
    transport.side_effect = httpx2.ConnectError("dummy_marker")
    assert smoke.run(settings) == 1
    transport.assert_called_once()


def test_one_budget_and_retry_after(settings: LLMSettings, transport: Mock) -> None:
    transport.side_effect = [
        httpx2.Response(503, headers={"Retry-After": "4"}, json={"error": {"code": 503}}),
        httpx2.ReadTimeout("dummy_marker"),
    ]
    with patch("app.llm.gemini.sleep") as sleep, Gemini(settings) as gemini:
        with pytest.raises(GeminiError, match="timeout"):
            gemini.send("hello")
        sleep.assert_called_once_with(4)
    assert transport.call_count == 2


def test_recovery(settings: LLMSettings, transport: Mock) -> None:
    transport.side_effect = [httpx2.ConnectError("dummy_marker"), httpx2.Response(200, json=output("OK"))]
    with Gemini(settings) as gemini:
        assert gemini.send("hello") == "OK"
    assert transport.call_count == 2


def test_retry_limit_and_timeout_override(settings: LLMSettings, transport: Mock) -> None:
    settings = settings.model_copy(update={"llm_max_retries": 3, "llm_timeout_seconds": 7})
    transport.side_effect = httpx2.ReadTimeout("dummy_marker")
    with Gemini(settings) as gemini, pytest.raises(GeminiError, match="timeout"):
        gemini.send("hello")
    assert transport.call_count == 4
    assert transport.call_args.args[0].extensions["timeout"]["read"] == 7


def test_long_retry_after_stops(settings: LLMSettings, transport: Mock) -> None:
    transport.return_value = httpx2.Response(503, headers={"Retry-After": "90"}, json={})
    with Gemini(settings) as gemini, pytest.raises(GeminiError, match="temporary"):
        gemini.send("hello")
    transport.assert_called_once()


def test_skip_evidence_for_invented_id(
    settings: LLMSettings, transport: Mock, capsys: pytest.CaptureFixture[str],
) -> None:
    invented = call("get_payment_evidence", transaction_id=str(smoke.TRANSACTION))
    transport.side_effect = [
        httpx2.Response(200, json=invented),
        httpx2.Response(429, json={"error": {"code": 429, "message": "dummy_marker"}}),
    ]
    assert smoke.run(settings) == 1
    assert transport.call_count == 2
    report = capsys.readouterr().out
    assert "B skipped" in report and "dummy_marker" not in report
    assert str(smoke.TRANSACTION) not in report


def test_graph_attempt_reserve(settings: LLMSettings, transport: Mock) -> None:
    settings = settings.model_copy(update={"llm_max_retries": 3, "llm_timeout_seconds": 7})
    budget = InvestigationBudget()
    transport.side_effect = [
        httpx2.Response(503, json={}), httpx2.ReadTimeout("timeout"),
        httpx2.Response(200, json=output("OK")), httpx2.Response(503, json={}),
        httpx2.Response(503, json={}),
    ]
    with Gemini(settings, budget=budget) as gemini, patch("app.llm.gemini.sleep") as sleep:
        budget.request()
        with pytest.raises(GeminiError):
            gemini.send("one")
        assert budget.api_attempts == transport.call_count == 2
        budget.request()
        assert gemini.send("two") == "OK"
        budget.request()
        with pytest.raises(BudgetExhausted):
            gemini.send("three")
        assert budget.api_attempts == transport.call_count == 4
        budget.request(final=True)
        with pytest.raises(BudgetExhausted):
            gemini.structured("final", smoke.Details)
        assert budget.api_attempts == transport.call_count == 5
        assert budget.logical_calls == 4 and budget.refinements == 2
        sleep.assert_called_once_with(1)
        for request in transport.call_args_list:
            assert request.args[0].extensions["timeout"]["read"] == 30


def test_graph_redirect_blocked(settings: LLMSettings, transport: Mock) -> None:
    transport.return_value = httpx2.Response(307, headers={"Location": "/elsewhere"}, json={})
    budget = InvestigationBudget()
    with Gemini(settings, budget=budget) as gemini, pytest.raises(GeminiError):
        budget.request()
        gemini.send("hello")
    assert budget.api_attempts == transport.call_count == 1


def test_investigation_smoke_opt_in(transport: Mock, monkeypatch: pytest.MonkeyPatch) -> None:
    from scripts import investigation_smoke

    for args in ([], ["--li"]):
        monkeypatch.setattr("sys.argv", ["investigation_smoke", *args])
        with pytest.raises(SystemExit) as exc:
            investigation_smoke.main()
        assert exc.value.code == 2
    transport.assert_not_called()
    genai.Client.assert_not_called()


def test_investigation_smoke_ceiling(settings: LLMSettings, transport: Mock) -> None:
    from app.agent import budget
    from app.llm import gemini
    from scripts.investigation_smoke import _limits

    tracker = InvestigationBudget()
    transport.side_effect = [
        httpx2.Response(200, json=call("search_transactions", amount="12.00")),
        httpx2.Response(503, json={"error": {"code": 503}}),
    ]
    with _limits(), Gemini(settings, tools=smoke.TOOLS, budget=tracker) as client:
        tracker.request()
        client.send("test")
        with pytest.raises(BudgetExhausted):
            tracker.request()
        tracker.request(final=True)
        with pytest.raises(GeminiError, match="temporary"):
            client.structured("test", smoke.Details)
        with pytest.raises(BudgetExhausted):
            client.structured("over limit", smoke.Details)
        assert transport.call_count == tracker.api_attempts == tracker.logical_calls == 2
        gemini.sleep.assert_not_called()
    assert (budget.MAX_REQUESTS, budget.MAX_ATTEMPTS, gemini.MAX_RETRIES) == (4, 5, 1)


@pytest.mark.parametrize("mode", ["timeout", "quota", "unavailable", "invalid", "no_match"])
def test_investigation_smoke_stop(mode: str, settings: LLMSettings, transport: Mock,
                                  capsys: pytest.CaptureFixture[str]) -> None:
    from unittest.mock import MagicMock

    from scripts import investigation_smoke

    from uuid import UUID
    from app.investigations.contracts import Complaint, InvestigationContext, InvestigationInput, Receipt

    cutoff = investigation_smoke.M2_SNAPSHOT
    receipt = Receipt(merchant_name="Test Shop", order_reference="private-order",
                      amount="12.00", issued_at=cutoff, currency="INR")
    case = InvestigationInput(
        context=InvestigationContext(customer_id=UUID(int=1), employee_id=UUID(int=2),
                                     effective_at=cutoff),
        complaint=Complaint(text="test", receipts=(receipt,)),
    )
    engine = MagicMock()
    db = engine.connect.return_value.__enter__.return_value
    db.execute.return_value.mappings.return_value.all.return_value = []
    if mode == "timeout":
        transport.side_effect = httpx2.ReadTimeout("private")
    elif mode in ("quota", "unavailable"):
        transport.return_value = httpx2.Response(429 if mode == "quota" else 503, json={})
    else:
        amount = "invalid" if mode == "invalid" else str(receipt.amount)
        transport.return_value = httpx2.Response(200, json=call("search_transactions", amount=amount))
    with patch("app.llm.gemini.LLMSettings", return_value=settings):
        assert investigation_smoke._run(case, engine) == 1
    transport.assert_called_once()
    report = capsys.readouterr().out
    assert '"api_attempts": 1' in report and "dummy_marker" not in report
    assert str(case.context.customer_id) not in report and receipt.order_reference not in report
    assert "private" not in report and "YWJj" not in report
    if mode == "no_match":
        assert "canonical True candidates 0" in report and "no_match" in report
    else:
        engine.connect.assert_not_called()


def test_development_only_smoke_input(monkeypatch: pytest.MonkeyPatch) -> None:
    from scripts.generation import dataset, development_input

    plan = dataset._plan(42, 20, development_only=True)
    assert len(plan) == 400 and all(row[2] == "development" for row in plan)
    monkeypatch.setattr(development_input, "approved_dataset", Mock(side_effect=AssertionError))
    case = development_input.development_input(development_only=True)
    assert len(case.complaint.receipts) == 1
    assert case.complaint.receipts[0].merchant_name == "Copper Kite Cafe"

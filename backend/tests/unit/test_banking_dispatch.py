import json
from datetime import UTC, datetime
from unittest.mock import Mock, patch
from uuid import UUID

import pytest
from sqlalchemy import Connection
from sqlalchemy.exc import SQLAlchemyError

from app.agent.tools import TOOLS, BankingTools
from app.banking.evidence import PaymentEvidence, PaymentTransaction, PaymentUnavailable
from app.banking.search import TransactionCandidate, TransactionSearchResult
from app.investigations.contracts import Complaint, InvestigationContext, InvestigationInput, Receipt

CONTEXT = InvestigationContext(
    customer_id=UUID(int=1), employee_id=UUID(int=2),
    effective_at=datetime(2026, 1, 10, 12, 30, tzinfo=UTC),
)
RECEIPT = Receipt(
    merchant_name="Cafe", amount="12.30", currency="INR",
    order_reference="private-order", issued_at=CONTEXT.effective_at,
)
CASE = InvestigationInput(
    context=CONTEXT, complaint=Complaint(text="Duplicate debit", receipts=(RECEIPT,)),
)
FIRST = TransactionCandidate(
    transaction_id=UUID(int=3), merchant_name="Cafe", currency="INR", amount="12.30",
    merchant_order_reference="private-order", initiated_at=CONTEXT.effective_at,
)
SECOND = FIRST.model_copy(update={"transaction_id": UUID(int=4)})
SEARCH = "search_transactions"
PAYMENT = "get_payment_evidence"
DISPUTES = "get_existing_disputes"
REF = {"transaction_ref": "txn_1"}


def test_declarations() -> None:
    assert [tool["name"] for tool in TOOLS] == [SEARCH, "trace_refund_reference", PAYMENT, DISPUTES]
    for tool in TOOLS:
        assert tool["type"] == "function"
        schema = tool["parameters"]
        assert schema["additionalProperties"] is False
        if tool["name"] == SEARCH:
            assert set(schema["properties"]) == {
                "merchant_name", "amount", "merchant_order_reference", "start_at", "end_at",
            }
            assert schema["properties"]["amount"]["type"] == "string"
        elif tool["name"] == "trace_refund_reference":
            assert schema["required"] == ["refund_ref"]
        else:
            assert set(schema["properties"]) == {"transaction_ref"}
            assert schema["required"] == ["transaction_ref"]


@pytest.mark.parametrize("name,args,code", [
    ("reconcile_payment", {}, "unknown_function"),
    ("__import__", {}, "unknown_function"),
    (SEARCH, None, "invalid_arguments"),
    (SEARCH, {}, "invalid_arguments"),
    (SEARCH, {"merchant_name": " "}, "invalid_arguments"),
    (SEARCH, {"amount": "1", "extra": True}, "invalid_arguments"),
    (SEARCH, {"amount": 1}, "invalid_arguments"),
    (SEARCH, {"amount": 12.30}, "invalid_arguments"),
    (SEARCH, {"amount": "1e2"}, "invalid_arguments"),
    (SEARCH, {"amount": "1.001"}, "invalid_arguments"),
    (SEARCH, {"amount": "0.00"}, "invalid_arguments"),
    (SEARCH, {"start_at": "2026-01-10T00:00:00"}, "invalid_arguments"),
    (SEARCH, {"end_at": "1234567890"}, "invalid_arguments"),
    (SEARCH, {"start_at": "2026-01-10T00:00:00Z", "end_at": "2026-01-09T00:00:00Z"},
     "invalid_arguments"),
    (SEARCH, {"amount": "1", "customer_id": str(CONTEXT.customer_id)}, "protected_argument"),
    (PAYMENT, {**REF, "employee_id": "x"}, "protected_argument"),
    (DISPUTES, {**REF, "effective_at": "now"}, "protected_argument"),
    (DISPUTES, {**REF, "transaction_id": str(FIRST.transaction_id)}, "invalid_arguments"),
    (PAYMENT, {"transaction_ref": str(FIRST.transaction_id)}, "invalid_arguments"),
    (PAYMENT, {"transaction_ref": "txn_0"}, "invalid_arguments"),
    (DISPUTES, {"transaction_ref": "txn_999"}, "unknown_transaction_ref"),
    (PAYMENT, REF, "unknown_transaction_ref"),
])
def test_rejection_before_sql(name: str, args: object, code: str) -> None:
    db = Mock(spec=Connection)
    tools = BankingTools(CASE)
    assert tools.dispatch(db, name, args) == {"error": code}
    assert not db.mock_calls
    assert not tools.payments and not tools.disputes


def test_reordered_search_and_isolation() -> None:
    db = Mock(spec=Connection)
    tools = BankingTools(CASE)
    with patch("app.agent.tools.search_transactions") as search:
        search.side_effect = [
            TransactionSearchResult(candidates=(FIRST, SECOND), has_more=True),
            TransactionSearchResult(candidates=(SECOND,), has_more=False),
            TransactionSearchResult(candidates=(), has_more=False),
        ]
        response = tools.dispatch(db, SEARCH, {"amount": "12.30"})
        assert search.call_args.args[:2] == (db, CONTEXT)
        expected = {
            "merchant_name": "Cafe", "amount": "12.30", "currency": "INR",
            "initiated_at": "2026-01-10T12:30:00Z",
        }
        assert response == {"candidates": [
            {**expected, "transaction_ref": "txn_1"}, {**expected, "transaction_ref": "txn_2"},
        ], "has_more": True}
        assert tools.dispatch(db, SEARCH, {"merchant_name": "Cafe"}) == {
            "candidates": [{**expected, "transaction_ref": "txn_2"}], "has_more": False,
        }
        assert tools.dispatch(db, SEARCH, {"amount": "12.30", "end_at": "2026-01-01T00:00:00Z"}) == {"candidates": [], "has_more": False}

    # Even identical trusted context does not grant another investigation the mapping.
    assert BankingTools(CASE).dispatch(db, DISPUTES, REF) == {"error": "unknown_transaction_ref"}
    with patch("app.agent.tools.get_existing_disputes", return_value=()) as lookup:
        assert tools.dispatch(db, DISPUTES, {"transaction_ref": "txn_2"}) == {"disputes": []}
        lookup.assert_called_once_with(db, CONTEXT, SECOND.transaction_id)
    payment = PaymentEvidence(
        transaction=PaymentTransaction(**FIRST.model_dump(), merchant_id=UUID(int=5),
                                       processing_status=None, channel="POS"),
        authorizations=(), clearings=(), reversals=(), refunds=(), ledger_entries=(),
    )
    with patch("app.agent.tools.get_payment_evidence", return_value=payment) as read:
        view = tools.dispatch(db, PAYMENT, REF)
        read.assert_called_once_with(db, CONTEXT, FIRST.transaction_id)
    assert tools.payments["txn_1"] is payment
    assert tools.disputes["txn_2"] == ()
    assert view["processing_status"] is None and view["posted_credits"] == []
    assert "private-order" not in json.dumps(view)


@pytest.mark.parametrize("name", [SEARCH, PAYMENT, DISPUTES])
def test_failed_read_is_not_empty(name: str) -> None:
    db = Mock(spec=Connection)
    tools = BankingTools(CASE)
    clues = {"amount": "12.30"}
    with patch("app.agent.tools.search_transactions", return_value=TransactionSearchResult(
        candidates=(FIRST,), has_more=False,
    )):
        tools.dispatch(db, SEARCH, clues)
    db.execute.side_effect = SQLAlchemyError("private SQL and dummy credentials")
    args = clues if name == SEARCH else REF
    assert tools.dispatch(db, name, args) == {"error": "banking_read_failed"}
    assert not tools.payments and not tools.disputes
    if name != SEARCH:
        db.execute.side_effect = PaymentUnavailable("private details")
        assert tools.dispatch(db, name, args) == {"error": "payment_unavailable"}


@pytest.mark.parametrize("args,code", [
    ({"start_at": "2026-01-09T00:00:00Z"}, "invalid_arguments"),
    ({"end_at": "2026-01-10T23:59:59Z"}, "invalid_arguments"),
    ({"merchant_name": "a"}, "receipt_conflict"),
    ({"merchant_name": "Other Cafe", "amount": "12.30"}, "receipt_conflict"),
    ({"merchant_name": "Ca fe"}, "receipt_conflict"),
    ({"merchant_name": "Cafe", "amount": "12.31"}, "receipt_conflict"),
    ({"amount": "12.30", "merchant_order_reference": "wrong"}, "receipt_conflict"),
    ({"amount": "12.30", "receipt": {"merchant_name": "Other"}}, "protected_argument"),
])
def test_reject_out_of_scope_clues_without_sql(args: dict, code: str) -> None:
    db = Mock(spec=Connection)
    tools = BankingTools(CASE)
    assert tools.dispatch(db, SEARCH, args) == {"error": code}
    assert not db.mock_calls and not tools._transactions


@pytest.mark.parametrize("receipts", [(), (RECEIPT, RECEIPT)])
def test_requires_one_receipt(receipts: tuple[Receipt, ...]) -> None:
    db = Mock(spec=Connection)
    case = InvestigationInput(context=CONTEXT, complaint=Complaint(text="test", receipts=receipts))
    tools = BankingTools(case)
    for name, args in [(SEARCH, {"amount": "12.30"}), (PAYMENT, REF), (DISPUTES, REF)]:
        assert tools.dispatch(db, name, args) == {"error": "receipt_scope_required"}
    assert not db.mock_calls


@pytest.mark.parametrize("args", [
    {"amount": "12.3"}, {"merchant_name": "  CAFE "}, {"merchant_order_reference": "private-order"},
])
def test_receipt_supplies_both_constraints(args: dict) -> None:
    db = Mock(spec=Connection)
    with patch("app.agent.tools.search_transactions") as search:
        search.return_value = TransactionSearchResult(candidates=(), has_more=False)
        result = BankingTools(CASE).dispatch(db, SEARCH, {**args, "start_at": "2026-01-09T00:00:00Z"})
    assert result == {"candidates": [], "has_more": False}
    connection, context, clues = search.call_args.args
    assert connection is db and context == CONTEXT
    assert clues.merchant_name == "Cafe" and clues.amount == RECEIPT.amount
    assert clues.merchant_order_reference == args.get("merchant_order_reference")
    assert clues.start_at == datetime(2026, 1, 9, tzinfo=UTC)


@pytest.mark.parametrize("exact", [(), (FIRST,)])
def test_truncation_survives_filtering(exact: tuple[TransactionCandidate, ...]) -> None:
    db = Mock(spec=Connection)
    tools = BankingTools(CASE)
    similar = SECOND.model_copy(update={"merchant_name": "Cafe Annex"})
    result = TransactionSearchResult(candidates=(similar, *exact), has_more=True)
    with patch("app.agent.tools.search_transactions", return_value=result):
        view = tools.dispatch(db, SEARCH, {"amount": "12.30"})
    assert view["has_more"] is True and len(view["candidates"]) == len(exact)
    assert SECOND.transaction_id not in tools._transactions.values()
    assert "Annex" not in json.dumps(view)


@pytest.mark.parametrize("name", [PAYMENT, DISPUTES])
@pytest.mark.parametrize("failure,code", [
    (SQLAlchemyError("private"), "banking_read_failed"),
    (PaymentUnavailable(), "payment_unavailable"),
])
def test_failed_refresh_invalidates_only_affected_entry(
    name: str, failure: Exception, code: str,
) -> None:
    db = Mock(spec=Connection)
    tools = BankingTools(CASE)
    result = TransactionSearchResult(candidates=(FIRST, SECOND), has_more=False)
    with patch("app.agent.tools.search_transactions", return_value=result):
        tools.dispatch(db, SEARCH, {"amount": "12.30"})
    with (
        patch("app.agent.tools.get_payment_evidence") as payment,
        patch("app.agent.tools.get_existing_disputes", return_value=()) as disputes,
    ):
        for candidate, ref in [(FIRST, "txn_1"), (SECOND, "txn_2")]:
            payment.return_value = PaymentEvidence(
                transaction=PaymentTransaction(**candidate.model_dump(), merchant_id=UUID(int=5),
                                               processing_status=None, channel="POS"),
                authorizations=(), clearings=(), reversals=(), refunds=(), ledger_entries=(),
            )
            for tool in (PAYMENT, DISPUTES):
                assert "error" not in tools.dispatch(db, tool, {"transaction_ref": ref})
        assert tools.payments.keys() == tools.disputes.keys() == {"txn_1", "txn_2"}
        read = payment if name == PAYMENT else disputes
        read.side_effect = failure
        assert tools.dispatch(db, name, REF) == {"error": code}
    assert tools.payments.keys() == ({"txn_2"} if name == PAYMENT else {"txn_1", "txn_2"})
    assert tools.disputes.keys() == ({"txn_2"} if name == DISPUTES else {"txn_1", "txn_2"})


def test_graph_equivalent_operations() -> None:
    from app.agent.budget import InvestigationBudget

    budget = InvestigationBudget()
    tools = BankingTools(CASE, budget=budget)
    db = Mock(spec=Connection)
    args = {"amount": "12.3", "start_at": "2026-01-09T00:00:00Z"}
    equivalent = {"merchant_name": " CAFE ", "start_at": "2026-01-09T05:30:00+05:30",
                  "end_at": "2026-01-11T00:00:00Z"}
    with patch("app.agent.tools.search_transactions") as search:
        search.return_value = TransactionSearchResult(candidates=(FIRST,), has_more=False)
        assert tools.prepare_search(args) == tools.prepare_search(equivalent)
        assert "error" not in tools.dispatch(db, SEARCH, args)
        assert tools.dispatch(db, SEARCH, equivalent) == {"error": "repeated_search"}
        assert tools.dispatch(db, SEARCH, {**args, "amount": "12.30"}) == {"error": "repeated_search"}
        assert tools.discoveries[0].candidates == (("txn_1", FIRST),)
        search.assert_called_once()
    with patch("app.agent.tools.get_existing_disputes", return_value=()) as lookup:
        assert tools.dispatch(db, DISPUTES, REF) == {"disputes": []}
        assert tools.dispatch(db, DISPUTES, REF) == {"error": "repeated_lookup"}
        lookup.assert_called_once()
    assert budget.tool_executions == 2

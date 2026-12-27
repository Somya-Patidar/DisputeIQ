"""Explicit single-purchase evidence, independent of generators and answer keys."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest
from pydantic import ValidationError

from app.banking.evidence import (
    AuthorizationEvidence, ClearingEvidence, PaymentEvidence, PaymentTransaction, Posting,
    RefundEvidence, ReversalEvidence,
)
from app.investigations.contracts import Receipt
from app.rules.reconciliation import ReconciliationResult, outstanding_hold, reconcile_payment


def uid(n: int) -> UUID:
    return UUID(int=n)


def at(minute: int) -> datetime:
    return datetime(2026, 1, 1, tzinfo=UTC) + timedelta(minutes=minute)


PRICE = Decimal("100.13")
ZERO = Decimal("0.00")
TX = PaymentTransaction(
    transaction_id=uid(1), merchant_id=uid(2), merchant_name="Station Cafe",
    merchant_order_reference="ORDER-1", amount=PRICE, currency="INR", initiated_at=at(0),
    channel="POS", processing_status="APPROVED",
)
RECEIPT = Receipt(
    merchant_name="Station Cafe", order_reference="ORDER-1", amount=PRICE,
    currency="INR", issued_at=at(2),
)
AUTH = AuthorizationEvidence(
    authorization_id=uid(3), transaction_id=uid(1), amount=PRICE, status="CAPTURED",
    requested_at=at(0), authorized_at=at(1), expires_at=None, released_at=None,
)
FIRST = ClearingEvidence(
    clearing_id=uid(4), transaction_id=uid(1), authorization_id=uid(3), amount=PRICE,
    network_reference="N1", status="ACCEPTED", received_at=at(3), processed_at=at(4),
)
SECOND = ClearingEvidence(
    clearing_id=uid(5), transaction_id=uid(1), authorization_id=uid(3), amount=PRICE,
    network_reference="N2", status="ACCEPTED", received_at=at(5), processed_at=at(6),
)
DEBIT = Posting(
    entry_id=uid(10), transaction_id=uid(1), clearing_id=uid(4), reversal_id=None,
    refund_id=None, direction="DEBIT", amount=PRICE, posted_at=at(7),
)
EXTRA = Posting(
    entry_id=uid(11), transaction_id=uid(1), clearing_id=uid(5), reversal_id=None,
    refund_id=None, direction="DEBIT", amount=PRICE, posted_at=at(8),
)
REVERSAL = ReversalEvidence(
    reversal_id=uid(6), transaction_id=uid(1), clearing_id=uid(5), authorization_id=None,
    status="COMPLETED", amount=PRICE, initiated_at=at(9), completed_at=at(10), failed_at=None,
)
CREDIT = Posting(
    entry_id=uid(12), transaction_id=uid(1), reversal_id=uid(6), clearing_id=None,
    refund_id=None, direction="CREDIT", amount=PRICE, posted_at=at(11),
)
REFUND = RefundEvidence(
    refund_id=uid(7), transaction_id=uid(1), refund_reference="R-1", amount=PRICE,
    currency="INR", status="POSTED", observed_at=at(12), initiated_at=at(11),
    issuer_received_at=at(12), failed_at=None,
)
REFUND_CREDIT = Posting(
    entry_id=uid(13), transaction_id=None, reversal_id=None, clearing_id=None,
    refund_id=uid(7), direction="CREDIT", amount=PRICE, posted_at=at(13),
)
SINGLE = PaymentEvidence(
    transaction=TX, authorizations=(AUTH,), clearings=(FIRST,), reversals=(), refunds=(),
    ledger_entries=(DEBIT,),
)
DOUBLE = SINGLE.model_copy(update={"clearings": (FIRST, SECOND), "ledger_entries": (DEBIT, EXTRA)})
CORRECTED = DOUBLE.model_copy(update={
    "reversals": (REVERSAL,), "ledger_entries": (DEBIT, EXTRA, CREDIT),
})


@pytest.mark.parametrize(("payment", "gross", "credit", "net", "excess", "reason"), [
    (SINGLE, "100.13", "0.00", "100.13", "0.00", "single_debit"),
    (DOUBLE, "200.26", "0.00", "200.26", "100.13", "duplicate_debit"),
    (CORRECTED, "200.26", "100.13", "100.13", "0.00", "duplicate_reversed"),
])
def test_supported_findings(payment: PaymentEvidence, gross: str, credit: str, net: str,
                            excess: str, reason: str) -> None:
    result = reconcile_payment(payment, RECEIPT)
    assert result.determination == "determined" and result.reasons == (reason,)
    assert result.transaction_id == uid(1) and result.receipt_reference == "ORDER-1"
    assert result.purchase_obligation == Decimal("100.13")
    assert result.gross_posted_debits == Decimal(gross)
    assert result.posted_reversal_credits == Decimal(credit)
    assert result.posted_refund_credits == ZERO
    assert result.net_deduction == Decimal(net)
    assert result.outstanding_excess == Decimal(excess)


@pytest.mark.parametrize("status", ["PENDING", "COMPLETED"])
def test_no_credit_no_recovery(status: str) -> None:
    reversal = REVERSAL.model_copy(update={
        "status": status, "completed_at": at(10) if status == "COMPLETED" else None,
    })
    result = reconcile_payment(DOUBLE.model_copy(update={"reversals": (reversal,)}), RECEIPT)
    assert result.determination == "indeterminate" and "reversal_without_credit" in result.reasons
    assert result.posted_reversal_credits == ZERO
    assert result.net_deduction == Decimal("200.26")
    assert result.outstanding_excess == Decimal("100.13")


def test_partial_reversal() -> None:
    partial = Decimal("33.37")
    payment = CORRECTED.model_copy(update={
        "reversals": (REVERSAL.model_copy(update={"amount": partial}),),
        "ledger_entries": (DEBIT, EXTRA, CREDIT.model_copy(update={"amount": partial})),
    })
    result = reconcile_payment(payment, RECEIPT)
    assert result.determination == "determined" and result.reasons == ("partial_reversal",)
    assert result.net_deduction == Decimal("166.89")
    assert result.outstanding_excess == Decimal("66.76")


@pytest.mark.parametrize("changes", [
    {"status": "PENDING", "completed_at": None},
    {"status": "FAILED", "completed_at": None, "failed_at": at(10)},
    {"completed_at": at(12)}, {"amount": Decimal("90.00")},
])
def test_posting_survives_processing_conflict(changes: dict) -> None:
    payment = CORRECTED.model_copy(update={"reversals": (REVERSAL.model_copy(update=changes),)})
    result = reconcile_payment(payment, RECEIPT)
    assert result.determination == "indeterminate" and "reversal_conflict" in result.reasons
    assert result.posted_reversal_credits == result.net_deduction == Decimal("100.13")
    assert result.outstanding_excess == ZERO


@pytest.mark.parametrize("receipt", [
    None, RECEIPT.model_copy(update={"merchant_name": "Another Cafe"}),
    RECEIPT.model_copy(update={"amount": Decimal("100.12")}),
    RECEIPT.model_copy(update={"order_reference": "OTHER"}),
    RECEIPT.model_copy(update={"issued_at": at(-1)}),
])
def test_unknown_obligation_preserves_postings(receipt: Receipt | None) -> None:
    result = reconcile_payment(CORRECTED, receipt)
    assert result.determination == "indeterminate"
    assert result.purchase_obligation is result.receipt_reference is result.outstanding_excess is None
    assert result.net_deduction == Decimal("100.13")


def test_foreign_credit_cannot_cancel_excess() -> None:
    other = CREDIT.model_copy(update={"transaction_id": uid(99)})
    result = reconcile_payment(DOUBLE.model_copy(update={"ledger_entries": (DEBIT, EXTRA, other)}),
                               RECEIPT)
    assert result.determination == "indeterminate" and "foreign_posting" in result.reasons
    assert result.posted_reversal_credits == ZERO and result.entry_ids == (uid(10), uid(11))
    assert result.net_deduction == Decimal("200.26")
    assert result.outstanding_excess == Decimal("100.13")


@pytest.mark.parametrize("changes", [
    {"reversals": ()},
    {"reversals": (REVERSAL.model_copy(update={"transaction_id": uid(99)}),)},
    {"reversals": (REVERSAL.model_copy(update={"clearing_id": uid(99)}),)},
    {"reversals": (REVERSAL.model_copy(update={"clearing_id": None, "authorization_id": uid(3)}),)},
    {"ledger_entries": (DEBIT, EXTRA, CREDIT.model_copy(update={"refund_id": uid(7)}))},
    {"ledger_entries": (DEBIT, EXTRA, CREDIT.model_copy(update={"direction": "DEBIT"}))},
    {"clearings": (FIRST, SECOND.model_copy(update={"transaction_id": uid(99)}))},
    {"clearings": (FIRST,)},
])
def test_ambiguous_posting(changes: dict) -> None:
    result = reconcile_payment(CORRECTED.model_copy(update=changes), RECEIPT)
    assert result.determination == "indeterminate" and "ambiguous_posting" in result.reasons
    assert result.posted_reversal_credits == ZERO
    assert result.net_deduction is result.outstanding_excess is None


def test_no_postings_or_authorization_proof() -> None:
    empty = SINGLE.model_copy(update={"ledger_entries": (), "clearings": ()})
    result = reconcile_payment(empty, RECEIPT)
    assert result.determination == "indeterminate" and result.gross_posted_debits == result.net_deduction == ZERO
    unsupported = reconcile_payment(CORRECTED.model_copy(update={"authorizations": ()}), RECEIPT)
    assert unsupported.determination == "indeterminate" and "unverified_authorization" in unsupported.reasons
    assert unsupported.net_deduction == Decimal("100.13")


def test_multiple_credit_sources_count_each_posting_once() -> None:
    payment = CORRECTED.model_copy(update={
        "refunds": (REFUND,), "ledger_entries": (DEBIT, EXTRA, CREDIT, REFUND_CREDIT, REFUND_CREDIT),
    })
    result = reconcile_payment(payment, RECEIPT)
    assert result.determination == "indeterminate" and "refund_review" in result.reasons
    assert result.posted_reversal_credits == result.posted_refund_credits == Decimal("100.13")
    assert result.net_deduction == result.outstanding_excess == ZERO
    assert result.refund_ids == (uid(7),) and len(result.entry_ids) == 4


def test_refund_without_posting_and_unverified_refund_link() -> None:
    processing = REFUND.model_copy(update={"status": "PROCESSING", "issuer_received_at": None})
    result = reconcile_payment(DOUBLE.model_copy(update={"refunds": (processing,)}), RECEIPT)
    assert result.determination == "indeterminate" and result.posted_refund_credits == ZERO
    assert result.outstanding_excess == Decimal("100.13")
    for refunds in ((), (REFUND.model_copy(update={"transaction_id": uid(99)}),)):
        payment = DOUBLE.model_copy(update={
            "refunds": refunds, "ledger_entries": (DEBIT, EXTRA, REFUND_CREDIT),
        })
        result = reconcile_payment(payment, RECEIPT)
        assert result.determination == "indeterminate" and result.posted_refund_credits == ZERO
        assert result.net_deduction is result.outstanding_excess is None


def test_negative_net_not_hidden_by_zero_excess() -> None:
    payment = CORRECTED.model_copy(update={
        "ledger_entries": (DEBIT, EXTRA, CREDIT, CREDIT.model_copy(update={"entry_id": uid(14)}),
                           CREDIT.model_copy(update={"entry_id": uid(15)})),
    })
    result = reconcile_payment(payment, RECEIPT)
    assert result.determination == "indeterminate" and "over_credit" in result.reasons
    assert result.posted_reversal_credits == Decimal("300.39")
    assert result.net_deduction == Decimal("-100.13") and result.outstanding_excess == ZERO


def test_conflicting_identities_rejected() -> None:
    for changes in (
        {"ledger_entries": (DEBIT, DEBIT.model_copy(update={"amount": Decimal("1.00")}))},
        {"reversals": (REVERSAL, REVERSAL.model_copy(update={"clearing_id": uid(4)}))},
    ):
        with pytest.raises(ValueError, match="Conflicting evidence"):
            reconcile_payment(CORRECTED.model_copy(update=changes), RECEIPT)


def test_replay_order_and_immutability() -> None:
    payment = CORRECTED.model_copy(update={
        "ledger_entries": (CREDIT, DEBIT, EXTRA, CREDIT, EXTRA), "clearings": (SECOND, FIRST),
    })
    before = payment.model_dump_json(), RECEIPT.model_dump_json()
    result = reconcile_payment(payment, RECEIPT)
    assert result == reconcile_payment(CORRECTED, RECEIPT) == reconcile_payment(payment, RECEIPT)
    assert result.gross_posted_debits == Decimal("200.26")
    assert result.posted_reversal_credits == Decimal("100.13")
    assert result.entry_ids == (uid(10), uid(11), uid(12))
    assert result.clearing_ids == (uid(4), uid(5)) and result.reversal_ids == (uid(6),)
    assert before == (payment.model_dump_json(), RECEIPT.model_dump_json())
    assert ReconciliationResult.model_validate_json(result.model_dump_json()) == result
    with pytest.raises(ValidationError, match="frozen"):
        result.net_deduction = ZERO


def test_unverified_clearing_keeps_direct_postings() -> None:
    for clearings in ((), (FIRST.model_copy(update={"status": "REJECTED"}),)):
        payment = SINGLE.model_copy(update={"clearings": clearings})
        result = reconcile_payment(payment, RECEIPT)
        assert result.determination == "indeterminate" and result.gross_posted_debits == Decimal("100.13")
        assert result.net_deduction == Decimal("100.13")


def test_refund_alone_cannot_prove_duplicate_reversal() -> None:
    payment = DOUBLE.model_copy(update={
        "refunds": (REFUND,), "ledger_entries": (DEBIT, EXTRA, REFUND_CREDIT),
    })
    result = reconcile_payment(payment, RECEIPT)
    assert result.determination == "determined" and result.reasons == ("duplicate_refunded",)
    assert result.net_deduction == result.posted_refund_credits == Decimal("100.13")
    assert result.posted_reversal_credits == result.outstanding_excess == ZERO


def test_two_postings_on_one_clearing_preserve_money_without_assuming_two_captures() -> None:
    payment = SINGLE.model_copy(update={
        "ledger_entries": (DEBIT, DEBIT.model_copy(update={"entry_id": uid(19)})),
    })
    result = reconcile_payment(payment, RECEIPT)
    assert result.determination == "determined" and result.reasons == ("duplicate_debit",)
    assert result.clearing_ids == (uid(4),) and result.entry_ids == (uid(10), uid(19))
    assert result.gross_posted_debits == Decimal("200.26")
    assert result.outstanding_excess == Decimal("100.13")


def test_hold_release_is_not_a_credit() -> None:
    released = AUTH.model_copy(update={"released_at": at(10), "status": "RELEASED"})
    release = REVERSAL.model_copy(update={"authorization_id": uid(3), "clearing_id": None})
    payment = DOUBLE.model_copy(update={"authorizations": (released,), "reversals": (release,)})
    result = reconcile_payment(payment, RECEIPT)
    assert result.determination == "indeterminate" and result.posted_reversal_credits == ZERO
    assert result.net_deduction == Decimal("200.26")


def test_determination_is_independent_of_resolution() -> None:
    result = reconcile_payment(DOUBLE, RECEIPT)
    assert result.determination == "determined" and result.outstanding_excess == PRICE
    assert "status" not in result.model_dump()
    for invalid in ({"status": "resolved"}, {"determination": "unresolved"}):
        with pytest.raises(ValidationError):
            ReconciliationResult.model_validate({**result.model_dump(), **invalid})


def two_debits(amount: str) -> tuple[PaymentEvidence, Receipt]:
    data = DOUBLE.model_dump()
    data["transaction"]["amount"] = amount
    for group in ("authorizations", "clearings", "ledger_entries"):
        for row in data[group]:
            row["amount"] = amount
    receipt = Receipt.model_validate({**RECEIPT.model_dump(), "amount": amount})
    return PaymentEvidence.model_validate(data), receipt


def test_two_maximum_postings_exceed_individual_limit() -> None:
    payment, receipt = two_debits("999999999999.99")
    result = reconcile_payment(payment, receipt)
    assert result.determination == "determined"
    assert result.gross_posted_debits == result.net_deduction == Decimal("1999999999999.98")
    assert result.outstanding_excess == Decimal("999999999999.99")
    assert ReconciliationResult.model_validate_json(result.model_dump_json()) == result
    with pytest.raises(ValidationError):
        Posting.model_validate({**DEBIT.model_dump(), "amount": "1000000000000.00"})
    with pytest.raises(ValidationError):
        ReconciliationResult.model_validate({
            **result.model_dump(), "purchase_obligation": "1000000000000.00",
        })


@pytest.mark.parametrize("field", [
    "gross_posted_debits", "posted_reversal_credits", "posted_refund_credits",
    "outstanding_excess", "net_deduction",
])
def test_aggregate_validation(field: str) -> None:
    values = reconcile_payment(SINGLE, RECEIPT).model_dump()
    large = "1999999999999.98"
    valid = ReconciliationResult.model_validate({**values, field: large})
    assert valid.model_dump(mode="json")[field] == large
    for invalid in (True, 0.25, "1_000.00", "0.001", "1.230", "NaN", "-Infinity", Decimal("Infinity")):
        with pytest.raises(ValidationError):
            ReconciliationResult.model_validate({**values, field: invalid})
    negative = {**values, field: "-1999999999999.98"}
    if field == "net_deduction":
        assert ReconciliationResult.model_validate(negative).net_deduction == Decimal("-1999999999999.98")
    else:
        with pytest.raises(ValidationError):
            ReconciliationResult.model_validate(negative)


@pytest.mark.parametrize(("second", "target", "total", "net", "excess", "reasons"), [
    ("20.00", 5, "80.00", "120.00", "20.00", ("partial_reversal",)),
    ("40.00", 5, "100.00", "100.00", "0.00", ("duplicate_reversed",)),
    ("60.00", 5, "120.00", "80.00", "0.00", ("clearing_over_credit", "over_credit")),
    ("60.00", 4, "120.00", "80.00", "0.00", ("over_credit",)),
    ("40.00", 4, "100.00", "100.00", "0.00", ("duplicate_reversed",)),
])
def test_cumulative_reversals(second: str, target: int, total: str, net: str,
                              excess: str, reasons: tuple[str, ...]) -> None:
    payment, receipt = two_debits("100.00")
    first = REVERSAL.model_copy(update={"amount": Decimal("60.00")})
    other = REVERSAL.model_copy(update={
        "reversal_id": uid(20), "clearing_id": uid(target), "amount": Decimal(second),
    })
    one = CREDIT.model_copy(update={"amount": Decimal("60.00")})
    two = CREDIT.model_copy(update={
        "entry_id": uid(21), "reversal_id": uid(20), "amount": Decimal(second),
    })
    payment = payment.model_copy(update={
        "reversals": (first, other), "ledger_entries": (*payment.ledger_entries, one, two),
    })
    result = reconcile_payment(payment, receipt)
    assert result.reasons == reasons
    assert result.determination == ("indeterminate" if total == "120.00" else "determined")
    assert result.gross_posted_debits == Decimal("200.00")
    assert result.posted_reversal_credits == Decimal(total)
    assert result.net_deduction == Decimal(net)
    assert result.outstanding_excess == Decimal(excess)
    # Replay an observation in memory. The ledger primary key prevents duplicate stored rows.
    replay = payment.model_copy(update={"ledger_entries": (*payment.ledger_entries, one)})
    assert reconcile_payment(replay, receipt) == result
    if second == "60.00" and target == 5:
        unknown = reconcile_payment(payment, None)
        assert unknown.reasons == ("clearing_over_credit", "missing_receipt")
        assert unknown.net_deduction == Decimal("80.00")
        assert unknown.outstanding_excess is None


@pytest.mark.parametrize("status,expires,released,expected", [
    ("APPROVED", None, None, "100.13"), ("PENDING", None, None, None),
    ("APPROVED", 15, None, None), ("APPROVED", 16, None, "100.13"),
    ("RELEASED", None, 10, "0.00"), ("EXPIRED", 15, None, "0.00"),
    ("EXPIRED", 16, None, None), ("CAPTURED", None, None, None),
])
def test_residual_hold(status, expires, released, expected):
    auth = AUTH.model_copy(update={"status": status, "expires_at": at(expires) if expires else None,
                                   "released_at": at(released) if released else None})
    payment = SINGLE.model_copy(update={"authorizations": (auth,), "ledger_entries": (), "clearings": ()})
    assert outstanding_hold(payment, at(15)) == (Decimal(expected) if expected else None)


def test_partial_capture_and_authorization_releases():
    clearing = FIRST.model_copy(update={"amount": Decimal("40.00")})
    auth = AUTH.model_copy(update={"status": "PARTIALLY_CAPTURED"})
    release = REVERSAL.model_copy(update={"authorization_id": uid(3), "clearing_id": None,
                                           "amount": Decimal("10.13")})
    payment = SINGLE.model_copy(update={"authorizations": (auth,), "clearings": (clearing, clearing),
                                        "ledger_entries": (), "reversals": (release, release)})
    assert outstanding_hold(payment, at(15)) == Decimal("50.00")
    closed = auth.model_copy(update={"released_at": at(11), "status": "RELEASED"})
    assert outstanding_hold(payment.model_copy(update={"authorizations": (closed,)}), at(15)) == ZERO
    assert outstanding_hold(payment.model_copy(update={"ledger_entries": (CREDIT,)}), at(15)) is None
    assert outstanding_hold(SINGLE, at(15)) == ZERO
    assert outstanding_hold(DOUBLE, at(15)) is None


def test_split_captures_are_not_duplicate_deductions():
    amounts = (Decimal("40.00"), Decimal("60.13"))
    split = DOUBLE.model_copy(update={
        "clearings": tuple(c.model_copy(update={"amount": v}) for c, v in zip((FIRST, SECOND), amounts)),
        "ledger_entries": tuple(e.model_copy(update={"amount": v}) for e, v in zip((DEBIT, EXTRA), amounts)),
    })
    assert outstanding_hold(split, at(15)) == ZERO
    result = reconcile_payment(split, RECEIPT)
    assert result.determination == "indeterminate" and result.gross_posted_debits == PRICE
    assert result.outstanding_excess == ZERO


@pytest.mark.parametrize("refund,reversed_amount,reason,net,excess", [
    ("40.00", None, "partial_refund", "160.26", "60.13"),
    ("40.00", "30.00", "partial_combined_correction", "130.26", "30.13"),
    ("40.00", "60.13", "duplicate_corrected", "100.13", "0.00"),
])
def test_combined_corrections(refund, reversed_amount, reason, net, excess):
    event = REFUND.model_copy(update={"amount": Decimal(refund)})
    credit = REFUND_CREDIT.model_copy(update={"amount": Decimal(refund)})
    entries = (DEBIT, EXTRA, credit, credit)
    reversals = ()
    if reversed_amount:
        reversals = (REVERSAL.model_copy(update={"amount": Decimal(reversed_amount)}),)
        restoration = CREDIT.model_copy(update={"amount": Decimal(reversed_amount)})
        entries += (restoration, restoration)
    result = reconcile_payment(DOUBLE.model_copy(update={
        "refunds": (event, event), "reversals": reversals, "ledger_entries": entries,
    }), RECEIPT)
    assert result.determination == "determined" and result.reasons == (reason,)
    assert result.net_deduction == Decimal(net) and result.outstanding_excess == Decimal(excess)


@pytest.mark.parametrize("changes", [
    {"status": "FAILED", "failed_at": at(12)}, {"status": "PROCESSING"},
    {"initiated_at": None}, {"issuer_received_at": at(14)}, {"amount": Decimal("89.99")},
])
def test_unverified_refund_credit_stays_provisional(changes):
    data = DOUBLE.model_copy(update={"refunds": (REFUND.model_copy(update=changes),),
                                    "ledger_entries": (DEBIT, EXTRA, REFUND_CREDIT)})
    result = reconcile_payment(data, RECEIPT)
    assert result.determination == "indeterminate" and "refund_review" in result.reasons
    assert result.posted_refund_credits == PRICE and result.outstanding_excess == ZERO


@pytest.mark.parametrize("status,reason", [("PROCESSING", "refund_pending"), ("FAILED", "refund_failed")])
def test_unposted_refund_does_not_reduce_excess(status, reason):
    refund = REFUND.model_copy(update={"status": status, "issuer_received_at": None,
                                       "failed_at": at(12) if status == "FAILED" else None})
    result = reconcile_payment(DOUBLE.model_copy(update={"refunds": (refund,)}), RECEIPT)
    assert result.determination == "indeterminate" and reason in result.reasons
    assert result.posted_refund_credits == ZERO
    assert result.net_deduction == Decimal("200.26") and result.outstanding_excess == PRICE


def test_refund_before_duplicate_cannot_verify_correction():
    refund = REFUND.model_copy(update={"initiated_at": at(7)})
    result = reconcile_payment(DOUBLE.model_copy(update={
        "refunds": (refund,), "ledger_entries": (DEBIT, EXTRA, REFUND_CREDIT),
    }), RECEIPT)
    assert result.determination == "indeterminate" and "refund_review" in result.reasons
    assert result.net_deduction == PRICE


def test_reversal_before_second_posting_is_not_a_verified_duplicate_correction():
    # First debit was already restored when the next one posted.
    prior = REVERSAL.model_copy(update={"clearing_id": FIRST.clearing_id})
    later = EXTRA.model_copy(update={"posted_at": at(12)})
    payment = DOUBLE.model_copy(update={"reversals": (prior,), "ledger_entries": (DEBIT, CREDIT, later)})
    result = reconcile_payment(payment, RECEIPT)
    assert result.determination == "indeterminate"
    assert result.net_deduction == PRICE and result.posted_reversal_credits == PRICE


@pytest.mark.parametrize("amount", ["-0.01", "0.00", "100.14"])
def test_invalid_authorization_release_cannot_prove_a_hold(amount: str):
    auth = AUTH.model_copy(update={"status": "APPROVED"})
    release = REVERSAL.model_copy(update={"authorization_id": uid(3), "clearing_id": None,
                                           "amount": Decimal(amount)})
    payment = SINGLE.model_copy(update={"authorizations": (auth,), "clearings": (),
                                        "reversals": (release,), "ledger_entries": ()})
    assert outstanding_hold(payment, at(15)) is None


def test_expired_before_partial_capture_is_not_verified_zero():
    auth = AUTH.model_copy(update={"status": "EXPIRED", "expires_at": at(2)})
    partial = FIRST.model_copy(update={"amount": Decimal("10.00")})
    payment = SINGLE.model_copy(update={"authorizations": (auth,), "clearings": (partial,)})
    assert outstanding_hold(payment, at(15)) is None

"""Read-only banking tools for one trusted investigation."""

import re
from uuid import UUID

from google.genai import interactions
from pydantic import BaseModel, Field, ValidationError, ValidationInfo, field_validator
from sqlalchemy import Connection
from sqlalchemy.exc import SQLAlchemyError

from app.banking.disputes import DisputeEvidence, get_existing_disputes
from app.banking.evidence import PaymentEvidence, PaymentUnavailable, get_payment_evidence
from app.banking.search import TransactionSearch, TransactionSearchResult, search_transactions
from app.investigations.contracts import InvestigationInput, Receipt


class _Search(TransactionSearch):
    """Gemini supplies only strings. TransactionSearch enforces banking constraints."""

    @field_validator("*", mode="before")
    @classmethod
    def check_format(cls, value: object, info: ValidationInfo) -> str:
        if not isinstance(value, str) or "\x00" in value:
            raise ValueError("Expected a string")
        if info.field_name == "amount" and not re.fullmatch(r"[0-9]{1,12}(\.[0-9]{1,2})?", value):
            raise ValueError("Expected a decimal string")
        # Pydantic would also accept a numeric string as a Unix timestamp.
        if info.field_name in ("start_at", "end_at") and "T" not in value.upper():
            raise ValueError("Expected a date-time string")
        return value


class _Lookup(BaseModel, extra="forbid"):
    transaction_ref: str = Field(pattern=r"^txn_[1-9][0-9]*$")


TOOLS: list[interactions.FunctionParam] = [
    {
        "type": "function",
        "name": "search_transactions",
        "description": (
            "Find purchases matching the investigation receipt. Supply its full merchant name, "
            "exact amount or order reference. All clues must agree. Dates only narrow a search."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "merchant_name": {"type": "string"},
                "amount": {"type": "string", "description": "Exact decimal INR amount"},
                "merchant_order_reference": {"type": "string"},
                "start_at": {"type": "string", "format": "date-time"},
                "end_at": {"type": "string", "format": "date-time"},
            },
            "additionalProperties": False,
        },
    },
    {
        "type": "function",
        "name": "get_payment_evidence",
        "description": "Read payment events and postings for a transaction_ref returned by search.",
        "parameters": _Lookup.model_json_schema(),
    },
    {
        "type": "function",
        "name": "get_existing_disputes",
        "description": "Read existing disputes for a transaction_ref returned by search.",
        "parameters": _Lookup.model_json_schema(),
    },
]


def _payment_view(payment: PaymentEvidence) -> dict[str, object]:
    # Observations and actual postings stay separate, including equal amounts.
    fields = {"amount", "status"}
    return {
        "processing_status": payment.transaction.processing_status,
        "currency": payment.transaction.currency,
        "authorizations": [a.model_dump(mode="json", include=fields) for a in payment.authorizations],
        "clearing_count": len(payment.clearings),
        "clearings": [c.model_dump(mode="json", include=fields) for c in payment.clearings],
        "reversals": [r.model_dump(mode="json", include=fields) for r in payment.reversals],
        "refunds": [r.model_dump(mode="json", include=fields) for r in payment.refunds],
        "posted_debits": [
            str(e.amount) for e in payment.ledger_entries if e.direction == "DEBIT"
        ],
        "posted_credits": [
            {
                "amount": str(e.amount),
                "source": "refund" if e.refund_id else "reversal" if e.reversal_id else None,
            }
            for e in payment.ledger_entries if e.direction == "CREDIT"
        ],
    }


def _merchant_key(name: str) -> str:
    """Compare the complete synthetic name, preserving punctuation and internal spaces."""
    return name.strip().lower()


class BankingTools:
    """Create once per investigation. Only dispatch results are model-visible."""

    def __init__(self, investigation: InvestigationInput) -> None:
        self._context = investigation.context
        receipts = investigation.complaint.receipts
        self._receipt = receipts[0] if len(receipts) == 1 else None
        self._transactions: dict[str, UUID] = {}
        self.payments: dict[str, PaymentEvidence] = {}
        self.disputes: dict[str, tuple[DisputeEvidence, ...]] = {}

    def _search(self, db: Connection, args: _Search, receipt: Receipt) -> dict[str, object]:
        merchant = _merchant_key(args.merchant_name) if args.merchant_name else None
        if not any((merchant, args.amount, args.merchant_order_reference)):
            return {"error": "invalid_arguments"}
        if (
            merchant not in (None, _merchant_key(receipt.merchant_name))
            or args.amount not in (None, receipt.amount)
            or args.merchant_order_reference not in (None, receipt.order_reference)
        ):
            return {"error": "receipt_conflict"}

        clues = TransactionSearch(
            merchant_name=receipt.merchant_name, amount=receipt.amount,
            merchant_order_reference=args.merchant_order_reference,
            start_at=args.start_at, end_at=args.end_at,
        )
        return self._search_view(search_transactions(db, self._context, clues), receipt)

    def _search_view(self, result: TransactionSearchResult, receipt: Receipt) -> dict[str, object]:
        references = {tx_id: ref for ref, tx_id in self._transactions.items()}
        fields = {"merchant_name", "amount", "currency", "initiated_at"}
        candidates = []
        for row in result.candidates:
            # Banking search uses substring matching. Filter before issuing references
            # and preserve its has_more flag even if only one visible match remains.
            if (_merchant_key(row.merchant_name) != _merchant_key(receipt.merchant_name)
                    or row.amount != receipt.amount):
                continue
            ref = references.get(row.transaction_id)
            if ref is None:
                ref = f"txn_{len(self._transactions) + 1}"
                self._transactions[ref] = row.transaction_id
                references[row.transaction_id] = ref
            candidates.append({
                "transaction_ref": ref, **row.model_dump(mode="json", include=fields),
            })
        return {"candidates": candidates, "has_more": result.has_more}

    def dispatch(
        self, db: Connection, name: str, arguments: object,
    ) -> dict[str, object]:
        """The caller owns the connection and transaction, including rollback on error."""
        if name not in ("search_transactions", "get_payment_evidence", "get_existing_disputes"):
            return {"error": "unknown_function"}
        if not isinstance(arguments, dict):
            return {"error": "invalid_arguments"}
        if arguments.keys() & {"customer_id", "employee_id", "effective_at", "context", "db",
                               "receipt", "receipts", "investigation"}:
            return {"error": "protected_argument"}
        if self._receipt is None:
            return {"error": "receipt_scope_required"}
        try:
            if name == "search_transactions":
                args = _Search.model_validate(arguments)
            else:
                args = _Lookup.model_validate(arguments)
        except (ValidationError, OverflowError):
            return {"error": "invalid_arguments"}

        try:
            if isinstance(args, _Search):
                return self._search(db, args, self._receipt)

            ref = args.transaction_ref
            transaction_id = self._transactions.get(ref)
            if transaction_id is None:
                return {"error": "unknown_transaction_ref"}

            if name == "get_payment_evidence":
                self.payments.pop(ref, None)
                payment = get_payment_evidence(db, self._context, transaction_id)
                self.payments[ref] = payment
                return _payment_view(payment)

            self.disputes.pop(ref, None)
            disputes = get_existing_disputes(db, self._context, transaction_id)
            self.disputes[ref] = disputes
            fields = {"category", "status", "disputed_amount", "opened_at", "due_at", "closed_at"}
            return {"disputes": [d.model_dump(mode="json", include=fields) for d in disputes]}
        except PaymentUnavailable:
            return {"error": "payment_unavailable"}
        except (SQLAlchemyError, ValidationError):
            return {"error": "banking_read_failed"}

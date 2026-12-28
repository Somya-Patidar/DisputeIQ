"""Read-only banking tools for one trusted investigation."""

import re
from dataclasses import dataclass
from uuid import UUID

from google.genai import interactions
from pydantic import BaseModel, Field, ValidationError, ValidationInfo, field_validator
from sqlalchemy import Connection
from sqlalchemy.exc import SQLAlchemyError

from app.agent.budget import InvestigationBudget
from app.banking.disputes import DisputeEvidence, get_existing_disputes
from app.banking.evidence import PaymentEvidence, PaymentUnavailable, get_payment_evidence
from app.banking.search import (
    TransactionCandidate, TransactionSearch, TransactionSearchResult, search_transactions,
)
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


@dataclass(frozen=True)
class Discovery:
    clues: TransactionSearch
    candidates: tuple[tuple[str, TransactionCandidate], ...]
    has_more: bool

    @property
    def canonical(self) -> bool:
        return (self.clues.start_at is None and self.clues.end_at is None
                and self.clues.merchant_order_reference is None)


def receipt_scope(receipts: tuple[Receipt, ...]) -> Receipt | None:
    """Two distinct orders may share one bounded merchant and amount search."""
    if len(receipts) == 1:
        return receipts[0]
    if len(receipts) == 2:
        first, second = receipts
        if (first.order_reference != second.order_reference and first.amount == second.amount
                and first.merchant_name == second.merchant_name):
            return first
    return None


class BankingTools:
    """Create once per investigation. Only dispatch results are model-visible."""

    def __init__(
        self, investigation: InvestigationInput, *, budget: InvestigationBudget | None = None,
    ) -> None:
        self._budget = budget
        self._discoveries: list[Discovery] = []
        self._context = investigation.context
        receipts = investigation.complaint.receipts
        self._receipt = receipt_scope(receipts)
        self._transactions: dict[str, UUID] = {}
        self.payments: dict[str, PaymentEvidence] = {}
        self.disputes: dict[str, tuple[DisputeEvidence, ...]] = {}

    @property
    def discoveries(self) -> tuple[Discovery, ...]:
        return tuple(self._discoveries)

    def _prepare(self, name: str, arguments: object) -> TransactionSearch | _Lookup | str:
        """Return a frozen effective operation or a fixed rejection code."""
        if name not in ("search_transactions", "get_payment_evidence", "get_existing_disputes"):
            return "unknown_function"
        if not isinstance(arguments, dict):
            return "invalid_arguments"
        if arguments.keys() & {"customer_id", "employee_id", "effective_at", "context", "db",
                               "receipt", "receipts", "investigation"}:
            return "protected_argument"
        receipt = self._receipt
        if receipt is None:
            return "receipt_scope_required"
        try:
            if name != "search_transactions":
                return _Lookup.model_validate(arguments)
            args = _Search.model_validate(arguments)
        except (ValidationError, OverflowError):
            return "invalid_arguments"

        merchant = _merchant_key(args.merchant_name) if args.merchant_name else None
        if not any((merchant, args.amount, args.merchant_order_reference)):
            return "invalid_arguments"
        if (
            merchant not in (None, _merchant_key(receipt.merchant_name))
            or args.amount not in (None, receipt.amount)
            or args.merchant_order_reference not in (None, receipt.order_reference)
        ):
            return "receipt_conflict"

        end = args.end_at
        if end is not None and end >= self._context.effective_at:
            end = None  # SQL always applies the tighter trusted cutoff.
        return TransactionSearch(
            merchant_name=receipt.merchant_name, amount=receipt.amount,
            merchant_order_reference=args.merchant_order_reference,
            start_at=args.start_at, end_at=end,
        )

    def prepare_search(self, arguments: object) -> TransactionSearch | str:
        prepared = self._prepare("search_transactions", arguments)
        assert not isinstance(prepared, _Lookup)
        return prepared

    def _search_view(
        self, result: TransactionSearchResult, clues: TransactionSearch,
    ) -> dict[str, object]:
        receipt = self._receipt
        assert receipt is not None
        matches = []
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
            matches.append((ref, row))
            candidates.append({
                "transaction_ref": ref, **row.model_dump(mode="json", include=fields),
            })
        self._discoveries.append(Discovery(clues, tuple(matches), result.has_more))
        return {"candidates": candidates, "has_more": result.has_more}

    def dispatch(
        self, db: Connection, name: str, arguments: object,
    ) -> dict[str, object]:
        """The caller owns the connection and transaction, including rollback on error."""
        args = self._prepare(name, arguments)
        if isinstance(args, str):
            return {"error": args}
        try:
            if isinstance(args, TransactionSearch):
                if self._budget is not None:
                    if any(d.clues == args for d in self._discoveries):
                        return {"error": "repeated_search"}
                    self._budget.banking(search=True)
                return self._search_view(search_transactions(db, self._context, args), args)

            ref = args.transaction_ref
            transaction_id = self._transactions.get(ref)
            if transaction_id is None:
                return {"error": "unknown_transaction_ref"}

            if self._budget is not None:
                cache = self.payments if name == "get_payment_evidence" else self.disputes
                if ref in cache:
                    return {"error": "repeated_lookup"}
                self._budget.banking(search=False)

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

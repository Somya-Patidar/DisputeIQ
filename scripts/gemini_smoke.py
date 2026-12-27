"""Explicitly opt-in Gemini experiment. No database or banking operations."""

import argparse
import json
import re
from decimal import Decimal
from time import perf_counter
from typing import Annotated, Literal
from uuid import UUID

from google.genai import interactions
from pydantic import BaseModel, Field, ValidationError

from app.banking.search import TransactionSearch, TransactionSearchResult
from app.config import LLMSettings
from app.llm.gemini import Gemini, GeminiError

COMPLAINT = "I paid INR 672.63 at Copper Kite Cafe, but my account was debited twice."
MERCHANT = "Copper Kite Cafe"
AMOUNT = "672.63"
TRANSACTION = UUID("113d5c89-3ace-494b-9329-56a7882db776")
AMOUNT_PATTERN = r"^[0-9]{1,12}(\.[0-9]{1,2})?$"


class Evidence(BaseModel, extra="forbid"):
    transaction_id: UUID


class Details(BaseModel, extra="forbid"):
    merchant_name: str = Field(min_length=1, max_length=150)
    amount: Annotated[str, Field(pattern=AMOUNT_PATTERN)]
    category: Literal["duplicate_deduction", "failed_payment", "refund", "other"]


TOOLS: list[interactions.FunctionParam] = [
    {
        "type": "function",
        "name": "search_transactions",
        "description": "Find purchases by at least one known clue. Omit unknown clues.",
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
        "description": "Inspect the payment lifecycle for a known transaction UUID.",
        "parameters": Evidence.model_json_schema(),
    },
]


def validate_call(
    call: interactions.FunctionCallStep, *, supplied: UUID | None = None,
) -> TransactionSearch | Evidence:
    args = call.arguments
    try:
        if call.name == "search_transactions" and all(isinstance(v, str) for v in args.values()):
            if "amount" in args and not re.fullmatch(AMOUNT_PATTERN, args["amount"]):
                raise GeminiError("invalid arguments: expected a decimal string")
            return TransactionSearch.model_validate(args)
        if call.name == "get_payment_evidence":
            evidence = Evidence.model_validate(args)
            if evidence.transaction_id == supplied:
                return evidence
    except ValidationError:
        pass
    raise GeminiError("invalid arguments or unknown transaction")


def synthetic_result() -> str:
    return TransactionSearchResult.model_validate({
        "candidates": [{
            "transaction_id": TRANSACTION, "merchant_name": MERCHANT,
            "amount": AMOUNT, "currency": "INR", "initiated_at": "2026-01-01T12:00:00Z",
            "merchant_order_reference": None,
        }],
        "has_more": False,
    }).model_dump_json()


def inspect_call(
    output: str | tuple[interactions.FunctionCallStep, ...], *, supplied: UUID | None = None,
) -> str | None:
    if isinstance(output, str):
        print("Text response without a tool call")
        return None
    search_id = None
    for call in output:
        args = call.arguments
        known = {*TransactionSearch.model_fields, "transaction_id", "customer_id",
                 "employee_id", "effective_at"}
        fields = sorted(k if k in known else "[unexpected]" for k in args)
        print(call.name, "argument fields", fields)
        try:
            value = validate_call(call, supplied=supplied)
        except GeminiError as error:
            print(error)
            continue
        if isinstance(value, Evidence):
            print("Matched supplied transaction", value.transaction_id)
        else:
            merchant = MERCHANT if value.merchant_name == MERCHANT else "[missing or different]"
            amount = AMOUNT if value.amount == Decimal(AMOUNT) else "[missing or different]"
            print("Valid search", merchant, amount)
            if (
                len(output) == 1
                and value.merchant_name in (None, MERCHANT)
                and value.amount in (None, Decimal(AMOUNT))
                and args.keys() <= {"amount", "merchant_name"}
            ):
                search_id = call.id
    return search_id


def run(settings: LLMSettings) -> int:
    # One attempt per experiment, even for transport failures. No extra decode hops.
    settings = settings.model_copy(update={"llm_max_retries": 0})
    count = 0
    with Gemini(settings, tools=TOOLS) as gemini:
        call_id = None
        for label in ("A", "B", "C"):
            if label == "B" and call_id is None:
                print("B skipped")
                continue
            started = perf_counter()
            count += 1
            try:
                if label == "A":
                    call_id = inspect_call(gemini.send(COMPLAINT))
                elif label == "B" and call_id is not None:
                    inspect_call(gemini.send({call_id: synthetic_result()}), supplied=TRANSACTION)
                else:
                    details = gemini.structured(
                        "Extract the merchant, decimal INR amount and complaint category. " + COMPLAINT,
                        Details,
                    )
                    print("Validated", details.category,
                          MERCHANT if details.merchant_name == MERCHANT else "[different merchant]",
                          AMOUNT if details.amount == AMOUNT else "[different amount]")
            except GeminiError as error:
                print(label, error)
                return 1
            finally:
                usage = gemini.usage
                print(label, "requests so far", count, "seconds", round(perf_counter() - started, 3),
                      "tokens (input/output/total)",
                      (usage.total_input_tokens, usage.total_output_tokens, usage.total_tokens)
                      if usage else "unavailable")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.parse_args()
    try:
        settings = LLMSettings()
        if settings.gemini_api_key is None or settings.gemini_model != "gemini-3.5-flash-lite":
            print("Missing credential or unexpected model. Zero requests.")
            return 1
        return run(settings)
    except Exception:
        print("Smoke test stopped. Configuration or SDK failure.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

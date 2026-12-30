"""Offline graph evaluation. Provision one synthetic partition per invocation."""

import argparse
import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict
from typing import Any
from unittest.mock import Mock, patch

from google.genai import interactions
from langsmith import tracing_context
from sqlalchemy import Engine, event

from app.agent.graph import M2_SNAPSHOT, InvestigationOutcome, run_investigation
from app.agent.tools import SEARCH, TRACE
from app.db.models import SORTED_BANKING_TABLES
from app.investigations.contracts import EMPLOYEE_ID, Complaint, InvestigationContext, InvestigationInput
from app.config import LLMSettings
from migrations.database import APP, MIGRATOR, guarded_connection, verify_identity
from migrations.schema import APPROVAL_REVISION, check_test_schema
from scripts.generation import dataset
from scripts.generation.common import Receipt
from scripts.generation.dataset import Complaint as Submission, Dataset, Observation, generate_dataset
from scripts.generation.development_input import DEVELOPMENT_BASELINE
from scripts.generation.load import OPTIONS, compare
from scripts.generation.refunds import MerchantMessage
from scripts.generation.validate import fingerprint

from .financial_score import BASELINE, VERSION, Observation as Result, score, summarize


def development() -> Dataset:
    data = generate_dataset(seed=42, development_only=True, **OPTIONS)
    if (len(data.complaints) != 400 or data.complaints.keys() != data.private.keys()
            or any(m.partition != "development" for m in data.private.values())
            or fingerprint(data) != DEVELOPMENT_BASELINE):
        raise ValueError("Unapproved development snapshot")
    return data


def held_out() -> Dataset:
    """Restrict the frozen, partition-seeded plan before any groups are built."""
    plan = dataset._plan(42, OPTIONS["cases_per_scenario"])
    selected = [group for group in plan if group[2] == "held_out"]
    if len(selected) != 100:
        raise ValueError("Unexpected partition size")
    with patch.object(dataset, "_plan", return_value=selected):
        data = generate_dataset(seed=42, **OPTIONS)
    if (len(data.complaints) != 100 or data.complaints.keys() != data.private.keys()
            or any(m.partition != "held_out" for m in data.private.values())):
        raise ValueError("Unexpected partition membership")
    return data


def project(source: Submission) -> InvestigationInput:
    """One employee transcription rule for every submission. No bank or oracle joins."""
    words = [source.text]
    receipts, observations = [], []
    clues = {}
    for item in source.evidence:
        if isinstance(item, Receipt):
            if item.issued_at <= M2_SNAPSHOT:
                receipts.append(asdict(item))
        elif item.recorded_at <= M2_SNAPSHOT:
            at = item.recorded_at
            if isinstance(item, MerchantMessage):
                kind = {"APPROVED": "refund_approved", "SUBMITTED": "refund_initiated",
                        "NOT_SUBMITTED": "refund_not_submitted", "PROMISED": "refund_promised",
                        "OFFERED": "refund_contested"}[item.event]
                observations.append(dict(source="merchant", kind=kind, observed_at=at,
                                         amount=item.amount, order_reference=item.order_reference, currency="INR"))
                if item.refund_reference:
                    clues.setdefault("refund_reference", item.refund_reference)
                if item.event in ("APPROVED", "PROMISED"):
                    clues["promised_amount"] = item.amount
            elif isinstance(item, Observation):
                if item.source == "customer":
                    words.append(item.text)
                elif item.source == "payment log":
                    observations.append(dict(source="processor", kind="timeout", observed_at=at))
                elif item.source == "merchant":
                    order = re.search(r"Order (\w+)\.$", item.text)
                    if order:
                        clues["order_reference"] = order[1]
                    observations.append(dict(source="merchant", observed_at=at,
                                             kind="fulfilment_failed" if order else "confirmation_unknown",
                                             order_reference=order[1] if order else None))
    # The generator displays a UTC day, not a reliable India calendar-day filter.
    if not receipts or clues:
        match = re.search(r"INR (\d+\.\d{2}) at (.+) on \d{4}-", source.text)
        if match:
            clues.update(amount=match[1], merchant_name=match[2])
    return InvestigationInput(
        context=InvestigationContext(customer_id=source.customer_id, employee_id=EMPLOYEE_ID,
                                     effective_at=M2_SNAPSHOT),
        complaint=Complaint(text=" ".join(words), receipts=receipts, observations=observations,
                            clues=clues or None),
    )


def respond(*, input: Any, tools: list[dict] | None = None, **_: Any) -> interactions.Interaction:
    """Controlled SDK response. Use only offered declarations and public conversation."""
    if tools:
        available = {t["name"]: t["parameters"]["properties"] for t in tools}
        if input[-1]["type"] == "function_result":
            remaining = json.loads(input[-1]["result"])["remaining"]
            available = {k: v for k, v in available.items() if k in remaining}
        name = TRACE if TRACE in available else SEARCH
        args = {"refund_ref": "refund_1"} if name == TRACE else {}
        if "amount" in available[name]:
            args["amount"] = json.loads(input[0]["content"][0]["text"].split("\n", 1)[1])["amount"]
        step = dict(type="function_call", name=name, arguments=args, id=str(len(input)))
        return interactions.Interaction.model_validate(dict(status="requires_action", steps=[step]))
    # Same single-payment assessment fixture as the API tests. The graph validates it.
    facts = json.loads(input.split("\n", 1)[1])["facts"]
    refs = {f["kind"]: f["ref"] for f in facts}
    answer = dict(claims=[dict(topic="charged_twice", verdict="supported",
                               evidence=[refs["debits"], refs["reversal"], refs["balance"]])],
                  findings=[refs["debits"], refs["reversal"]], concerns=[])
    return interactions.Interaction.model_validate(dict(status="completed", steps=[
        dict(type="model_output", content=[dict(type="text", text=json.dumps(answer))])]))


@contextmanager
def isolated(banking: dict) -> Iterator[Engine]:
    """Exclusive empty test DB. Commit only fixture rows for separate read-only connections."""
    rows = {t.name: [{c.name: getattr(r, c.name) for c in t.c} for r in banking[t.name]]
            for t in SORTED_BANKING_TABLES}
    with guarded_connection(APP, test=True) as reader, guarded_connection(MIGRATOR, test=True) as owner:
        engine = reader.engine
        event.listen(engine, "begin", lambda db: verify_identity(db, APP, test=True))
        # Reuse the strict emptiness/lock check only. No Alembic operation.
        check_test_schema(owner, downgrade=True)
        if owner.exec_driver_sql("SELECT version_num FROM public.alembic_version").scalar_one() != APPROVAL_REVISION:
            raise RuntimeError("Unexpected isolated schema")
        for table in SORTED_BANKING_TABLES:
            owner.execute(table.insert(), rows[table.name])
        owner.commit()
        try:
            yield engine
        finally:
            verify_identity(owner, MIGRATOR, test=True)
            if not compare(owner, rows):
                raise RuntimeError("Fixture drift")
            for table in reversed(SORTED_BANKING_TABLES):
                key, = table.primary_key
                ids = [r[key.name] for r in rows[table.name]]
                if owner.execute(table.delete().where(key.in_(ids))).rowcount != len(ids):
                    raise RuntimeError("Unexpected fixture removal count")
            check_test_schema(owner, downgrade=True)
            owner.commit()


def observe(out: InvestigationOutcome) -> Result:
    f = out.financial
    values = dict(net=out.result.net_deduction, excess=out.result.outstanding_excess)
    ids = set()
    detail = f or out.reconciliation
    if detail:
        values.update(gross=detail.gross_posted_debits, reversal=detail.posted_reversal_credits,
                      refund=detail.posted_refund_credits, obligation=detail.purchase_obligation,
                      hold=getattr(detail, "outstanding_hold", None))
    if f:
        values.update(expected=f.expected_refund, allocated=f.allocated_refund, balance=f.refund_balance,
                      recoverable=f.recoverable, unallocated=f.unallocated_credits)
        ids.add(out.sources.payment.transaction.transaction_id)
    if out.reconciliation:
        ids.add(out.reconciliation.transaction_id)
        if hasattr(out.reconciliation, "related_transaction_id"):
            ids.add(out.reconciliation.related_transaction_id)
    failure = out.fallback_reason or out.explanation.failure
    if failure in {"clarification_required", "discovery_clarify", "discovery_insufficient",
                   "discovery_urgent", "no_match", "receipt_scope_required", "contradictory_evidence"}:
        failure = None
    return Result(values, out.routing.action, out.termination_reason == "determined", frozenset(ids),
                  f.association if f else None, out.routing.dispute_statuses,
                  bool(f and (f.deadline or f.clock == "overdue")), failure)


def execute(source: Submission, engine: Engine) -> Result:
    try:
        case = project(source)
        return observe(run_investigation(case, engine))
    except Exception as exc:
        # No payloads, provider text, database details or identifiers in the report.
        return Result({}, "", False, frozenset(), failure=type(exc).__name__)


def evaluate(split: str) -> dict:
    data = {"development": development, "held-out": held_out}[split]()
    settings = LLMSettings(_env_file=None, gemini_api_key="offline", llm_max_retries=0)
    sdk = Mock()
    sdk.interactions.create.side_effect = respond
    with (isolated(data.banking) as engine, tracing_context(enabled=False),
          patch("app.llm.gemini.LLMSettings", return_value=settings),
          patch("app.llm.gemini.genai.Client", return_value=sdk)):
        results = [execute(source, engine) for source in data.complaints.values()]
    # Join only after all executions finish and the test fixtures are removed.
    scores = [score(data.private[key], result)
              for key, result in zip(data.complaints, results, strict=True)]
    return dict(protocol=VERSION, baseline=BASELINE, split=split, fingerprint=fingerprint(data),
                results=summarize(scores))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", required=True, choices=["development", "held-out"])
    args = parser.parse_args()
    try:
        report = evaluate(args.split)
    except Exception as exc:
        raise SystemExit(f"Evaluation stopped ({type(exc).__name__}). Check isolated test prerequisites.") from None
    print(json.dumps(report, indent=2))
    if report["results"]["overall"]["failures"]:
        raise SystemExit(1)

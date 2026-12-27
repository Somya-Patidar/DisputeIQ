"""One opt-in investigation. Run only as a standalone, single-threaded CLI."""

import argparse
import json
import logging
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict
from types import FrameType
from typing import Any

from google.genai import interactions
from sqlalchemy import Connection, Engine, create_engine, event, make_url

from app.agent import budget
from app.agent.finalization import Assessment, minimize
from app.agent.graph import M2_SNAPSHOT, run_investigation
from app.agent.tools import TOOLS, BankingTools
from app.config import LLMSettings, Settings
from app.investigations.contracts import InvestigationInput
from app.llm import gemini
from migrations.database import APP, verify_identity


def _input() -> InvestigationInput:
    # Only the adapter's validated envelope crosses the offline process boundary.
    raw = subprocess.check_output(
        [sys.executable, "-m", "scripts.generation.development_input", "--development-only"],
        stderr=subprocess.DEVNULL,
    )
    case = InvestigationInput.model_validate_json(raw)
    if case.context.effective_at != M2_SNAPSHOT or len(case.complaint.receipts) != 1:
        raise ValueError("Unexpected scope")
    return case


def _engine() -> Engine:
    url = make_url(Settings().database_url.get_secret_value())
    if (url.drivername != "postgresql+psycopg" or url.username != APP or url.database != "disputeiq"
            or url.host != "127.0.0.1" or url.port != 5432 or url.query):
        raise ValueError("Unexpected development configuration")
    engine = create_engine(url, hide_parameters=True, connect_args={
        "hostaddr": "127.0.0.1", "connect_timeout": 5, "options": "-c default_transaction_read_only=on",
    })

    @event.listens_for(engine, "begin")
    def guard(db: Connection) -> None:
        verify_identity(db, APP, test=False)
        if db.exec_driver_sql("SHOW transaction_read_only").scalar_one() != "on":
            raise ValueError("Read-only transaction required")

    return engine


@contextmanager
def _limits() -> Iterator[None]:
    # The graph creates its own budget. Limit its admission checks in this CLI process.
    previous = budget.MAX_REQUESTS, budget.MAX_ATTEMPTS, gemini.MAX_RETRIES
    try:
        budget.MAX_REQUESTS = budget.MAX_ATTEMPTS = 2
        gemini.MAX_RETRIES = 0
        yield
    finally:
        budget.MAX_REQUESTS, budget.MAX_ATTEMPTS, gemini.MAX_RETRIES = previous


_WATCH = {gemini.Gemini.send.__code__, gemini.Gemini.structured.__code__,
          gemini.Gemini._request.__code__, BankingTools.dispatch.__code__}


def _observe(frame: FrameType, event: str, value: Any) -> Any:
    """Observe synchronous returns and fixed errors without replacing graph components."""
    code = frame.f_code
    if code not in _WATCH:
        return None
    frame.f_trace_lines = False
    if event == "exception":
        error = value[1]
        if isinstance(error, gemini.GeminiError):
            print(code.co_name, str(error))
        elif isinstance(error, gemini.sdk_errors.APIError):
            print("Provider HTTP status", getattr(error, "status_code", None))
    if event == "return":
        if isinstance(value, interactions.Interaction):
            for step in value.steps or ():
                if isinstance(step, interactions.FunctionCallStep):
                    known = {tool["name"] for tool in TOOLS}
                    print("Tool", step.name if step.name in known else "unknown",
                          "argument count", len(step.arguments))
        elif isinstance(value, Assessment):
            print("Structured assessment", value.model_dump_json())
        elif code is BankingTools.dispatch.__code__ and isinstance(value, dict):
            name = frame.f_locals["name"]
            print(name, value.get("error", "ok"))
            if name == "search_transactions" and "error" not in value:
                args = frame.f_locals["arguments"]
                safe = {k: v for k, v in args.items() if k != "merchant_order_reference"}
                if "merchant_order_reference" in args:
                    safe["merchant_order_reference"] = "[redacted]"
                search = frame.f_locals["self"].discoveries[-1]
                print("Search", minimize(json.dumps(safe)), "canonical", search.canonical,
                      "candidates", len(search.candidates), "has_more", search.has_more)
            if "disputes" in value:
                print("Dispute count", len(value["disputes"]))
    return _observe


def _run(case: InvestigationInput, engine: Engine) -> int:
    receipt = case.complaint.receipts[0]
    print("Complaint", json.dumps(minimize(case.complaint.text)))
    print("Receipt", receipt.model_dump_json(exclude={"order_reference"}))
    print("Cutoff", case.context.effective_at.isoformat(), flush=True)
    previous = sys.gettrace()
    with _limits():
        try:
            sys.settrace(_observe)
            out = run_investigation(case, engine)
        finally:
            sys.settrace(previous)
    print("Investigation", out.termination_reason, out.fallback_reason, out.result.model_dump_json())
    if out.reconciliation:
        print("Reconciliation", out.reconciliation.model_dump_json(include={
            "purchase_obligation", "gross_posted_debits", "posted_reversal_credits",
            "posted_refund_credits", "net_deduction", "outstanding_excess", "reasons",
        }))
    print("Metrics", json.dumps(asdict(out.metrics)))
    for fact in out.explanation.facts:
        print(fact.ref, fact.kind, fact.basis)
    print("Explanation", out.explanation.source, out.explanation.failure)
    print(out.explanation.text)
    return 0 if out.explanation.source == "assessment" else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--live", action="store_true", required=True)
    parser.parse_args()
    old_logging = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    stage = "configuration"
    try:
        settings = LLMSettings()
        if settings.gemini_api_key is None or settings.gemini_model != "gemini-3.5-flash-lite":
            print("Missing credential or unexpected model. Zero requests.")
            return 1
        stage = "development input"
        case = _input()
        stage = "database guard"
        engine = _engine()
        try:
            with engine.begin():
                pass
            stage = "investigation"
            return _run(case, engine)
        finally:
            engine.dispose()
    except Exception as error:
        print("Stopped during", stage, type(error).__name__)
        return 1
    finally:
        logging.disable(old_logging)


if __name__ == "__main__":
    raise SystemExit(main())

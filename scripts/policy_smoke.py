"""Opt-in, standalone, read-only C1 run on six pinned synthetic inputs."""

import argparse
from hashlib import sha256
import json
import logging
from pathlib import Path
import re
from time import monotonic
from unittest.mock import patch
from typing import Any

from sqlalchemy import Engine

import httpx2

from app.agent.graph import M2_SNAPSHOT, run_investigation
from app.config import LLMSettings
from app.investigations.contracts import EMPLOYEE_ID, InvestigationInput
from app.investigations.persistence import deserialize_outcome, serialize_outcome
from app.llm import gemini
from app.retrieval.recommend import recommend
from scripts.investigation_smoke import _engine

INPUTS = Path(__file__).resolve().parents[1] / "evaluation/results/policy_smoke_inputs.json"
DIGEST = "80c5fb717abdd483167301e399d8e7f2089ef357343e5f0945cd352e0f39b647"
# Acceptance checks only. No labels cross into the graph or policy prompt.
CASES = (
    ("duplicate", "financial_review", "duplicate_debit", "3.2"),
    ("hold", "financial_review", "posted_and_held", "3.1"),
    ("restored", "financial_review", "duplicate_reversed", "3.2"),
    ("denial", "urgent_review", None, "1.1"),
    ("clarification", "clarify", None, "2.2"),
    ("overlap", "existing_dispute", "duplicate_debit", "5.1"),
)


def inputs() -> list[InvestigationInput]:
    raw = INPUTS.read_bytes()
    if sha256(raw).hexdigest() != DIGEST:
        raise ValueError("Unexpected inputs")
    cases = [InvestigationInput.model_validate(row) for row in json.loads(raw)]
    if len(cases) != len(CASES) or any(c.context.effective_at != M2_SNAPSHOT
                                      or c.context.employee_id != EMPLOYEE_ID for c in cases):
        raise ValueError("Unexpected scope")
    return cases


# Single-threaded CLI only. Guard the actual SDK transport across all graph budgets.
STAGES = (
    ("plan", "Assessment", "Selection"), ("plan", "Selection"),
    ("plan", "Assessment", "Selection"), (), (), ("plan", "Assessment", "Selection"),
)


def _offline_response(body: dict[str, Any], stage: str) -> httpx2.Response:
    """Exercise SDK serialization and parsing, without forwarding to the network."""
    message = body["input"][0]["content"][0]["text"] if stage == "plan" else body["input"]
    data = json.loads(message.split("\n", 1)[1])
    if stage == "plan":
        return httpx2.Response(200, json={"status": "requires_action", "steps": [{
            "type": "function_call", "name": "search_transactions", "id": "mock",
            "arguments": {"amount": data["amount"]},
        }]})
    if stage == "Assessment":
        debit = next(f["ref"] for f in data["facts"] if f["kind"] == "debits")
        answer = {"claims": [{"topic": "charged_twice", "verdict": "supported", "evidence": [debit]}],
                  "findings": [debit], "concerns": []}
    elif stage == "Selection":
        refs = [k for k, item in data["provisions"].items() if item["required"]]
        answer = {"action": data["action"], "finding": "F1", "citations": refs}
    else:
        raise ValueError("Unexpected mock stage")
    return httpx2.Response(200, json={"status": "completed", "steps": [
        {"type": "model_output", "content": [{"type": "text", "text": json.dumps(answer)}]},
    ]})


def _run(cases: list[InvestigationInput], settings: LLMSettings, engine: Engine, *,
         live: bool = False, duplicate: bool = False, policy_only: bool = False) -> int:
    send = httpx2.HTTPTransport.handle_request
    attempts = 0
    limit = 1 if policy_only else 3 if duplicate else 11
    count = 1 if duplicate or policy_only else len(CASES)
    physical = 0
    forbidden = [str(value) for case in cases for value in (
        case.context.customer_id, case.context.employee_id,
        *(receipt.order_reference for receipt in case.complaint.receipts),
    )]
    key = settings.gemini_api_key.get_secret_value()

    def guarded(transport, request):
        nonlocal attempts, physical
        body = json.loads(request.content)
        stage = "plan" if "tools" in body else body["response_format"]["schema"]["title"]
        text = json.dumps(body["input"])
        if (attempts >= limit or len(sent) >= len(stages) or stages[len(sent)] != stage
                or any(status != 200 for status in sent)
                or request.method != "POST" or str(request.url) != "https://generativelanguage.googleapis.com/v1/interactions"
                or request.headers.get("x-goog-api-key") != key or key in text
                or body["model"] != "gemini-3.5-flash-lite" or body["store"] is not False
                or any(v in text for v in forbidden)
                or re.search(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", text, re.I)):
            raise gemini.GeminiError("Blocked unexpected request")
        if stage == "Selection":
            schema = body["response_format"]["schema"]["properties"]
            data = json.loads(body["input"].split("\n", 1)[1])
            if (body["generation_config"]["max_output_tokens"] != 512
                    or schema["action"]["enum"] != [data["action"]]
                    or schema["finding"]["enum"] != ["F1"]
                    or schema["citations"]["items"]["enum"] != list(data["provisions"])
                    or any(p["authority"] != "DisputeIQ simulated issuer procedure (fictional)"
                           for p in data["provisions"].values())):
                raise gemini.GeminiError("Unexpected policy projection")
        attempts += 1
        sent.append(None)
        if live:
            physical += 1
            response = send(transport, request)
        else:
            response = _offline_response(body, stage)
        sent[-1] = response.status_code
        return response

    def _mock_financial(transport, request):
        body = json.loads(request.content)
        stage = "plan" if "tools" in body else body["response_format"]["schema"]["title"]
        if stage not in ("plan", "Assessment"):
            raise gemini.GeminiError("Unexpected financial stage")
        return _offline_response(body, stage)

    with patch.object(httpx2.HTTPTransport, "handle_request", guarded), patch.object(gemini, "MAX_RETRIES", 0):
        for case, (name, route, reason, code), stages in zip(
            cases[:count], CASES[:count], STAGES[:count], strict=True,
        ):
            sent = []
            started = monotonic()
            if policy_only:
                # Mock planning and assessment only. Real scoped banking tools,
                # reconciliation and routing must reproduce the pinned findings.
                stages = ("Selection",)
                with patch.object(httpx2.HTTPTransport, "handle_request", _mock_financial):
                    financial = run_investigation(case, engine)
                if deserialize_outcome(serialize_outcome(financial)) != financial:
                    raise ValueError("Financial round trip failed")
                amount = case.complaint.receipts[0].amount
                if (financial.termination_reason != "determined" or financial.explanation.failure
                        or financial.routing.action != route or financial.reconciliation.reasons != (reason,)
                        or financial.result.net_deduction != amount * 2
                        or financial.result.outstanding_excess != amount or not financial.events):
                    raise ValueError("Unexpected financial evidence")
            else:
                financial = run_investigation(case, engine)
            diagnostics = []
            out = recommend(financial, engine, diagnostics=diagnostics)
            stored = deserialize_outcome(serialize_outcome(out))
            policy = stored.policy
            rec = policy.recommendation
            measured = (policy.metrics,) if policy_only else (out.metrics, policy.metrics)
            metrics = [m for m in measured if m.api_attempts]
            price = case.complaint.receipts[0].amount if reason else None
            excess = price if reason == "duplicate_debit" else 0 if reason else None
            net = price + excess if reason else None
            hold = getattr(out.reconciliation, "outstanding_hold", None)
            valid = (stored == out and rec.action == route and code in {p.code for p in rec.citations}
                     and len(sent) == len(stages) == sum(m.api_attempts for m in metrics)
                     and all(status == 200 for status in sent)
                     and (out.result.net_deduction, out.result.outstanding_excess) == (net, excess)
                     and (hold == price if name == "hold" else hold is None)
                     and (out.reconciliation.reasons == (reason,) if out.reconciliation else reason is None)
                     and rec.source == ("validated_selection" if reason else
                                        "protective" if route == "urgent_review" else "fallback"))
            print(json.dumps(dict(
                case=name, passed=valid, live=live, physical_requests=physical,
                mocked_financial=policy_only or not live, diagnostics=diagnostics,
                requests=len(sent), total_requests=attempts, http=sent,
                seconds=round(monotonic()-started, 3), financial=out.result.model_dump(mode="json"),
                hold=hold, termination=out.termination_reason, graph_failure=out.fallback_reason,
                explanation=out.explanation.source, assessment_failure=out.explanation.failure,
                action=rec.action, finding=rec.finding, instruction=rec.next_step,
                source=rec.source, failure=rec.failure, citations=[p.code for p in rec.citations],
                optional=[p.code for p in rec.citations if p.code not in policy.requirements.mandatory],
                usage=[(m.input_tokens, m.output_tokens, m.total_tokens, m.usage_complete) for m in metrics],
            ), default=str), flush=True)
            if not valid:
                return 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true")
    mode.add_argument("--offline-sdk", action="store_true")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--duplicate", action="store_true")
    scope.add_argument("--policy-only", action="store_true", help="Confirmed duplicate with mocked financial SDK")
    args = parser.parse_args()
    if (args.duplicate or args.policy_only) and not (args.live or args.offline_sdk):
        parser.error("Select --offline-sdk or explicitly authorize --live")
    logging.disable(logging.CRITICAL)
    cases = inputs()
    settings = LLMSettings()
    if not settings.gemini_api_key or settings.gemini_model != "gemini-3.5-flash-lite":
        raise ValueError("Check local configuration")
    if not (args.live or args.offline_sdk):
        print("Six inputs and local configuration verified. Model availability untested.")
        return 0
    engine = _engine()
    try:
        return _run(cases, settings, engine, live=args.live, duplicate=args.duplicate,
                    policy_only=args.policy_only)
    finally:
        engine.dispose()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:
        raise SystemExit("Controlled policy check stopped. Verify local prerequisites.") from None

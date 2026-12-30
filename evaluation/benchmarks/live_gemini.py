"""Opt-in, single-process development smoke. Never run concurrently with other work in-process."""

import argparse
from dataclasses import asdict, dataclass, field
import json
import logging
from time import monotonic
from unittest.mock import patch

import httpx2
from langsmith import tracing_context

from app.agent.budget import BudgetExhausted, InvestigationBudget
from app.agent.graph import run_investigation
from app.agent.tools import BankingTools, SEARCH
from sqlalchemy import Connection
from app.config import LLMSettings
from app.retrieval.recommend import recommend
from scripts.investigation_smoke import _engine

from .financial_score import score
from .investigations import development, observe, project

# Receipt search for duplicates, scoped search for failed payments. Either
# offered refund operation, then the unused lead if asked. Zero-based offsets.
PLAN = (
    ("R7", 0, "clarify"),
    ("S2", 0, "financial_review"),
    ("F3", 0, "clarify"),
    ("R4", 1, "financial_review"),
    ("F7", 0, "financial_review"),
    ("S8", 0, "existing_dispute"),
)
LIMIT = 18
_dispatch = BankingTools.dispatch
_check = InvestigationBudget.check_attempt
_send = httpx2.Client._send_single_request


@dataclass
class Meter:
    statuses: list[int | None] = field(default_factory=list)

    operations: list[str] = field(default_factory=list)

    def dispatch(self, tools: BankingTools, db: Connection, name: str,
                 arguments: object) -> dict[str, object]:
        result = _dispatch(tools, db, name, arguments)
        if "error" not in result:
            if name == SEARCH and not tools.adaptive:
                name += "_canonical" if tools.discoveries[-1].canonical else "_narrow"
            self.operations.append(name)
        return result

    def guard(self) -> None:
        if len(self.statuses) >= LIMIT or 429 in self.statuses:
            raise BudgetExhausted

    def check(self, budget: InvestigationBudget) -> None:
        self.guard()
        _check(budget)

    def send(self, client: httpx2.Client, request: httpx2.Request) -> httpx2.Response:
        self.guard()
        self.statuses.append(None)
        response = _send(client, request)
        self.statuses[-1] = response.status_code
        return response


def run(meter: Meter) -> None:
    settings = LLMSettings()
    if not settings.gemini_api_key or settings.gemini_model != "gemini-3.5-flash-lite":
        raise ValueError
    data = development()
    cases = []
    for code, index, expected in PLAN:
        key = [k for k, m in data.private.items() if m.answer.scenario == code][index]
        cases.append((project(data.complaints[key]), key, expected))

    engine = _engine()
    try:
        with engine.begin():
            pass
        with (tracing_context(enabled=False),
              patch.object(BankingTools, "dispatch", lambda *a: meter.dispatch(*a)),
              patch.object(InvestigationBudget, "check_attempt", lambda b: meter.check(b)),
              patch.object(httpx2.Client, "_send_single_request", lambda c, r: meter.send(c, r))):
            for number, (case, key, expected) in enumerate(cases, 1):
                meter.guard()
                start = len(meter.statuses)
                meter.operations.clear()
                started = monotonic()
                out = run_investigation(case, engine)
                if not (out.discovery and not out.financial):
                    out = recommend(out, engine)
                seconds = round(monotonic() - started, 2)
                policy = out.policy
                metrics = [out.metrics] + ([policy.metrics] if policy else [])
                statuses = meter.statuses[start:]
                print(json.dumps(dict(
                    case=number, operations=meter.operations, expected=expected, actual=out.routing.action,
                    discovery=out.discovery.model_dump() if out.discovery else None,
                    termination=out.termination_reason, fallback=out.fallback_reason,
                    explanation=out.explanation.source, failure=out.explanation.failure,
                    policy=policy.recommendation.failure if policy else "skipped",
                    selected=bool(policy and policy.selection),
                    metrics=[asdict(m) for m in metrics], seconds=seconds, http=statuses,
                    checks=asdict(score(data.private[key], observe(out))),
                )), flush=True)
                if (len(statuses) != sum(m.api_attempts for m in metrics)
                        or not statuses or statuses[-1] in (None, 401, 403, 429)):
                    break
    finally:
        engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--live", required=True, action="store_true")
    parser.parse_args()
    logging.disable(logging.CRITICAL)
    meter = Meter()
    try:
        run(meter)
    except Exception as exc:
        print("Stopped", type(exc).__name__)
        raise SystemExit(1) from None
    finally:
        print("HTTP attempts", len(meter.statuses), meter.statuses)

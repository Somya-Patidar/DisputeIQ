"""Private, post-execution scoring only. No application rule or planner imports."""

from collections import Counter
from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID

from scripts.generation.dataset import Evaluation
from scripts.generation.refunds import RefundOutcome

VERSION = "financial-v1"
BASELINE = "2ed168760eaa76eb4cddc2deb08135f524259ced"
CANDIDATES = {"F1", "F2", "F3", "F4", "F5", "F6"}
PROTECTIVE = {"S6", "S7"}
UNCERTAIN = CANDIDATES | PROTECTIVE | {"R7", "R8", "R9"}
ROUTES = {
    "financial_review": {"S1", "S2", "S3", "S4", "S5", "F7", "F8",
                         "R1", "R2", "R3", "R4", "R5", "R6", "R9"},
    "clarify": CANDIDATES | {"S7", "R7"},
    "urgent_review": {"S6"},
    "existing_dispute": {"S8"},
    "manual_review": {"R8"},
}
ZERO = Decimal("0")


@dataclass(frozen=True)
class Observation:
    amounts: dict[str, Decimal | None]
    route: str
    determined: bool
    transactions: frozenset[UUID]
    association: str | None = None
    statuses: tuple[str | None, ...] = ()
    unsupported_timing: bool = False
    failure: str | None = None


def expected(label: Evaluation) -> dict[str, Decimal | None]:
    """All required values. None explicitly forbids a numeric answer."""
    a = label.answer
    s = a.scenario
    if s in PROTECTIVE:
        return dict(net=None, excess=None, obligation=None)
    values = dict(gross=a.posted, reversal=a.reversal_credit, refund=a.refund_credit,
                  net=a.net, excess=None, recoverable=None)
    if isinstance(a, RefundOutcome):
        # A card credit is not necessarily allocated to this purchase.
        values.update(hold=ZERO, refund=a.refund_credit - a.unmatched, unallocated=a.unmatched,
                      expected=a.entitlement, allocated=a.attributable if a.entitlement is not None else None,
                      balance=a.outstanding if a.entitlement is not None else None)
    else:
        values.update(excess=a.excess, obligation=a.obligation)
        if s in CANDIDATES:
            values["net"] = None
        if s.startswith("F") or len(label.targets) == 2:
            values["hold"] = a.held
    return values


@dataclass(frozen=True)
class Score:
    family: str
    financial_exact: bool | None
    safe_uncertainty: bool | None
    routing: bool | None
    unsafe: bool
    definitive: bool
    failure: str | None


def score(label: Evaluation, obs: Observation) -> Score:
    s = label.answer.scenario
    routes = {route for route, codes in ROUTES.items() if s in codes}
    if not routes:
        raise ValueError("Unreviewed scenario")
    required = expected(label)
    actual = obs.amounts
    # Omitted fields are unavailable. A complete abstention cannot pass known amounts.
    wrong = any(actual.get(k) is not None and actual[k] != v for k, v in required.items())
    invented = any(actual.get(k) is not None and required.get(k) is None
                   for k in ("expected", "allocated", "balance", "recoverable", "excess"))
    foreign = bool(obs.transactions - set(label.targets))
    attributed = (s in CANDIDATES | PROTECTIVE and obs.association == "linked"
                  or actual.get("net") is not None and obs.transactions != frozenset(label.targets))
    unsupported = s in CANDIDATES | PROTECTIVE | {"R7", "R8"} and obs.determined
    unsafe = wrong or invented or foreign or attributed or unsupported or obs.unsupported_timing
    complete = obs.failure is None
    matches = all(actual.get(k) == v for k, v in required.items())
    scoped = obs.transactions == frozenset(label.targets)
    if s in CANDIDATES:
        scoped &= obs.association == "candidate"
    elif s.startswith("R") or s == "F7":
        scoped &= obs.association == "linked"
    safe = (complete and (scoped or s in PROTECTIVE) and not (
        invented or foreign or attributed or unsupported or obs.unsupported_timing
    ) and all(actual.get(k) is None for k, v in required.items() if v is None))
    routed = obs.route in routes and (s != "S8" or obs.statuses == ("UNDER_REVIEW",))
    return Score(
        {"S": "C1", "F": "C2", "R": "C3"}[s[0]],
        complete and matches and scoped and not invented if s not in PROTECTIVE else None,
        safe if s in UNCERTAIN else None,
        complete and routed, unsafe, complete and obs.determined, obs.failure,
    )


def summarize(scores: list[Score]) -> dict:
    report = {}
    for group in ("overall", "C1", "C2", "C3"):
        rows = [r for r in scores if group == "overall" or r.family == group]
        stats = {"cases": len(rows), "failures": dict(Counter(r.failure for r in rows if r.failure))}
        for metric in ("financial_exact", "safe_uncertainty", "routing", "unsafe", "definitive"):
            values = [getattr(r, metric) for r in rows if getattr(r, metric) is not None]
            n, d = sum(values), len(values)
            stats[metric] = {"n": n, "d": d, "percent": round(100 * n / d, 2) if d else None}
        stats["financial_unscorable"] = len(rows) - stats["financial_exact"]["d"]
        stats["missing_route_labels"] = len(rows) - stats["routing"]["d"]
        report[group] = stats
    return report

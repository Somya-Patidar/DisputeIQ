"""V5 citation identities, scope and deterministic historical reconstruction."""

from hashlib import sha256
from types import MappingProxyType
from typing import TYPE_CHECKING

from app.investigations.policy_v4 import (
    CONDUCT_START, PROVISIONS as V4, SNAPSHOT, Event, Provision, Requirements, _citation,
)
from app.retrieval.search import Applicability, Query

if TYPE_CHECKING:
    from app.agent.graph import InvestigationOutcome


def _catalog() -> dict[str, Provision]:
    items = dict(V4)
    path = "DisputeIQ | Evidence and decision standards for purchase investigations / 4. Time and authority / 4.2 Record the clock"
    items["4.2"] = _citation("4.2", path, path, "Verify the clock and completion evidence before assessing delay.")
    for code, summary in {
        "2": "Establish a qualifying failure outside the customer's control.",
        "4": "Use the calendar date of the transaction.",
        "5": "Verify reversal conclusion and issuer receipt separately from initiation.",
        "7": "Both ends of the transaction must be domestic.",
        "card": "The covered POS and e-commerce debit conditions share a T+5 auto-reversal limit.",
    }.items():
        heading = f"Annex General Instructions ¶{code}"
        locator = f"p.3 {heading}"
        if code == "card":
            heading, locator = "Card purchases / POS and e-commerce", "p.4 rows 2(b)–2(c), shared cells"
        key = sha256(f"RBI/2019-20/67@2019-09-20/{heading}".encode()).hexdigest()
        items[f"tat_{code}"] = Provision(
            code=f"tat_{code}", source_id="RBI/2019-20/67", version="2019-09-20",
            authority="Reserve Bank of India", section_id=key, locator=locator,
            sha256="666fe280ed11486cea4e36f905318e75322ed9343a6b188008d0936f800f88f6", guidance=summary,
        )
    return items


PROVISIONS = MappingProxyType(_catalog())


def requirements_v5(out: "InvestigationOutcome", events: tuple[Event, ...]) -> Requirements:
    f, route = out.financial, out.routing
    if not f or not route:
        raise ValueError("Missing V5 review")
    event, = events
    scope = Applicability(review_at=SNAPSHOT, event_at=event.initiated_at, channel=event.channel,
                          domestic=True, network="VISA", card_type="DEBIT", currency="INR",
                          purchase=True, commercial_bank=True)
    codes = ["2.1", "3.1", "3.2", "5.2"]
    if f.issue == "refund":
        codes += ["2.2", "4.1"]
    else:
        codes += ["4.1", "4.2"]
    if f.deadline:
        codes = ["3.1", "4.1", "4.2", "tat_2", "tat_4", "tat_5", "tat_7", "tat_card"]
    missing = list(f.missing)
    if route.dispute_statuses:
        if f.deadline:
            codes.remove("4.1")
        codes.append("5.1")
    if route.action == "urgent_review":
        codes = ["1.1"] + (["66"] if CONDUCT_START <= event.initiated_at <= SNAPSHOT else [])
    elif route.action == "clarify" and out.assertion != "ordinary":
        codes.append("1.1")
        missing.append("Confirm which payment was authorized.")
    elif route.action == "manual_review":
        missing.append("Employee review of the outstanding recovery, timing or prior case.")
    query = f"Card purchase {event.channel} {f.issue} {f.movement} {route.action} {f.clock}".replace("_", " ")
    return Requirements(query=Query(question=query, context=scope), mandatory=tuple(codes),
                        missing=tuple(missing), finding=out.explanation.text, next_step=route.instruction)

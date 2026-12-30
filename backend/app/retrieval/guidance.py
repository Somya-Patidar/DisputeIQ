"""Execution-time C1 selection and retrieval for the current writer."""

from typing import TYPE_CHECKING

from app.investigations.policy_v5 import PROVISIONS, requirements_v5
from app.investigations.policy_v4 import Event, Provision, Requirements, requirements_v4
from app.retrieval.search import Retrieval

if TYPE_CHECKING:
    from app.agent.graph import InvestigationOutcome


def requirements(out: "InvestigationOutcome", events: tuple[Event, ...]) -> Requirements:
    if out.financial:
        return requirements_v5(out, events)
    return requirements_v4(out, events)


class InapplicableEvidence(ValueError):
    """A required reference was present but failed the scope or source checks."""


def merge(req: Requirements, search: Retrieval) -> tuple[tuple[str, ...], tuple[Provision, ...]]:
    """Allow only reviewed provisions, independent of their semantic rank."""
    eligible = req.query.context.eligible()
    parents = {p.id: p for p in search.eligible_parents if p.source in eligible}
    allowed = {}
    for code, item in PROVISIONS.items():
        p = parents.get(item.section_id)
        if (p and p.locator == item.locator and p.source.sha256 == item.sha256
                and p.source.source_id == item.source_id and p.source.version == item.version
                and (code in req.mandatory or code in ("1.2", "4.1"))):
            allowed[item.section_id] = item
    mandatory = [PROVISIONS[k].section_id for k in req.mandatory]
    missing = set(mandatory) - allowed.keys()
    if missing:
        if any(p.id in missing for p in search.eligible_parents):
            raise InapplicableEvidence("Missing mandatory provision in applicable evidence")
        raise ValueError("Missing mandatory provision")
    ranked = tuple(r.parent.id for r in search.results if r.parent.id in allowed)
    return ranked, tuple(allowed[key] for key in dict.fromkeys((*ranked, *mandatory)))

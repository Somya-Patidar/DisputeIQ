"""Version 1 of the internal JSONB outcome. No provider or database access."""

import json
import re
from dataclasses import asdict, dataclass
from decimal import Decimal
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.agent.budget import Metrics
from app.agent.finalization import (
    Assessment, Explanation, Fact, _Balance, _Debits, _Disputes, _Refund, _Reversal,
    _render, grounded, project_facts,
)
from app.agent.graph import M2_SNAPSHOT, EvidenceProvenance, InvestigationOutcome, fallback_explanation
from app.banking.evidence import Posting
from app.investigations.contracts import InvestigationResult
from app.rules.reconciliation import ReconciliationResult


class _Stored(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False, hide_input_in_errors=True)


class _ExplanationV1(_Stored):
    text: str = Field(min_length=1)
    source: Literal["assessment", "fallback", "deterministic"]
    # Fixed projection order preserves subclass fields even when reading plain JSON.
    facts: tuple[Fact, _Debits, _Reversal, _Refund, _Balance, _Disputes] | tuple[()]
    assessment: Assessment | None
    failure: Literal["budget_exhausted", "generation_failed", "ungrounded"] | None

    @model_validator(mode="after")
    def check_source(self) -> Self:
        if (self.source == "assessment") != (self.assessment is not None):
            raise ValueError("Only an accepted assessment may be stored")
        if (self.source == "fallback") != (self.failure is not None):
            raise ValueError("Inconsistent explanation failure")
        return self


def _kind(entry: Posting) -> str:
    if entry.clearing_id is not None:
        return "debits"
    return "reversal" if entry.reversal_id is not None else "refund"


def _validate_sources(sources: EvidenceProvenance, result: ReconciliationResult) -> None:
    if (sources.transaction_id != result.transaction_id or sources.effective_at != M2_SNAPSHOT
            or sources.receipt_issued_at > sources.effective_at):
        raise ValueError("Invalid payment scope")
    for ids in (result.entry_ids, result.authorization_ids, result.clearing_ids,
                result.reversal_ids, result.refund_ids, sources.dispute_ids):
        if len(set(ids)) != len(ids):
            raise ValueError("Duplicate source identity")
    if tuple(e.entry_id for e in sources.postings) != result.entry_ids:
        raise ValueError("Posting identities differ from reconciliation")

    totals = {"debits": Decimal(0), "reversal": Decimal(0), "refund": Decimal(0)}
    for entry in sources.postings:
        links = (entry.clearing_id, entry.reversal_id, entry.refund_id)
        if (sum(key is not None for key in links) != 1 or entry.amount <= 0
                or entry.posted_at > sources.effective_at):
            raise ValueError("Invalid posting source")
        kind = _kind(entry)
        if (entry.transaction_id != (None if kind == "refund" else result.transaction_id)
                or entry.direction != ("DEBIT" if kind == "debits" else "CREDIT")
                or kind == "refund" and entry.refund_id not in result.refund_ids
                or kind == "reversal" and entry.reversal_id not in result.reversal_ids
                # A direct debit can be observed even when its clearing is missing.
                or (kind == "debits" and entry.clearing_id not in result.clearing_ids
                    and "unsupported_payment" not in result.reasons)):
            raise ValueError("Posting does not belong to its reconciled source")
        totals[kind] += entry.amount
    if (totals["debits"], totals["reversal"], totals["refund"]) != (
        result.gross_posted_debits, result.posted_reversal_credits, result.posted_refund_credits,
    ):
        raise ValueError("Posting amounts differ from reconciliation")
    if "ambiguous_posting" in result.reasons:
        if result.net_deduction is not None or result.outstanding_excess is not None:
            raise ValueError("Ambiguous postings require unknown balances")
    else:
        net = totals["debits"] - totals["reversal"] - totals["refund"]
        obligation = result.purchase_obligation
        if (obligation is None or obligation <= 0 or net != result.net_deduction
                or max(Decimal(0), net - obligation) != result.outstanding_excess):
            raise ValueError("Balances differ from the counted postings")


class OutcomeV1(_Stored):
    version: Literal["v1"]
    result: InvestigationResult
    reconciliation: ReconciliationResult | None
    termination_reason: Literal["determined", "indeterminate", "fallback"]
    fallback_reason: str | None = Field(pattern=r"^[a-z][a-z0-9_]*$")
    metrics: Metrics
    explanation: _ExplanationV1
    provenance: EvidenceProvenance | None

    @model_validator(mode="after")
    def check_outcome(self) -> Self:
        m = self.metrics
        tokens = (m.input_tokens, m.output_tokens, m.total_tokens)
        if (min(m.logical_calls, m.api_attempts, m.tool_executions, m.refinements, m.elapsed_seconds) < 0
                or any(n is not None and n < 0 for n in tokens)
                or m.usage_complete and (None in tokens or not m.api_attempts)):
            raise ValueError("Invalid execution metrics")
        r, e, p = self.reconciliation, self.explanation, self.provenance
        if not e.facts and e.text != fallback_explanation(self.fallback_reason).text:
            raise ValueError("Invalid deterministic fallback text")
        if r is None:
            if (self.termination_reason != "fallback" or not self.fallback_reason or p is not None
                    or self.result.net_deduction is not None or self.result.outstanding_excess is not None
                    or e.facts or e.source != "deterministic"):
                raise ValueError("Invalid fallback outcome")
            return self
        if (self.termination_reason != r.determination or p is None or not r.reasons
                or not r.receipt_reference or r.purchase_obligation is None
                or r.determination == "determined" and None in (r.net_deduction, r.outstanding_excess)
                or self.result.net_deduction != r.net_deduction
                or self.result.outstanding_excess != r.outstanding_excess):
            raise ValueError("Inconsistent reconciliation")
        _validate_sources(p, r)
        if not e.facts:
            if self.fallback_reason != "recursion_limit" or e.source != "deterministic":
                raise ValueError("Missing explanation facts")
            return self  # Recursion stop after reconciliation, before finalization.
        scope = e.facts[0].ref.rsplit("_", 1)[-1]
        if not re.fullmatch("[0-9a-f]{12}", scope):
            raise ValueError("Invalid receipt or citation scope")
        debit_count = sum(entry.direction == "DEBIT" for entry in p.postings)
        expected = project_facts(scope, r.purchase_obligation, debit_count, len(p.dispute_ids), r)
        if e.facts != expected:
            raise ValueError("Facts differ from their scoped evidence")
        if self.fallback_reason is not None or (
            (e.source == "deterministic") != (r.determination == "indeterminate")
        ):
            raise ValueError("Unexpected explanation source")
        if e.assessment is not None and not grounded(e.assessment, e.facts, r):
            raise ValueError("Invalid assessment citations or verdicts")
        if e.text != _render(e.facts, r, e.assessment):
            raise ValueError("Explanation differs from the cited facts")
        return self


def serialize_outcome(outcome: InvestigationOutcome) -> dict[str, object]:
    """Return a JSON-compatible object suitable for Investigation.outcome."""
    stored = OutcomeV1.model_validate({"version": "v1", **asdict(outcome)})
    return stored.model_dump(mode="json")


def deserialize_outcome(data: dict[str, object]) -> InvestigationOutcome:
    """Use strict JSON validation so UUIDs, aware instants and tuples regain their types."""
    stored = OutcomeV1.model_validate_json(json.dumps(data, allow_nan=False), strict=True)
    if stored.model_dump(mode="json") != data:
        raise ValueError("Expected a complete canonical v1 outcome")
    e = stored.explanation
    return InvestigationOutcome(
        stored.result, stored.reconciliation, stored.termination_reason, stored.fallback_reason,
        stored.metrics, Explanation(e.text, e.source, e.facts, e.assessment, e.failure), stored.provenance,
    )


@dataclass(frozen=True)
class CitationSources:
    transaction_id: UUID
    receipt_reference: str | None
    posting_ids: tuple[UUID, ...]
    dispute_ids: tuple[UUID, ...]


def resolve_citation(outcome: InvestigationOutcome, ref: str) -> CitationSources:
    """Resolve only a fact in this outcome. No ephemeral transaction aliases are needed."""
    fact = next((f for f in outcome.explanation.facts if f.ref == ref), None)
    p, r = outcome.provenance, outcome.reconciliation
    if fact is None or p is None or r is None:
        raise ValueError("Unknown evidence reference")
    return CitationSources(
        p.transaction_id, r.receipt_reference if fact.kind in ("receipt", "balance") else None,
        tuple(e.entry_id for e in p.postings if fact.kind in ("balance", _kind(e))),
        p.dispute_ids if fact.kind == "dispute" else (),
    )

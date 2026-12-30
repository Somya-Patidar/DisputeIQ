"""Versioned internal JSONB outcomes. No provider or database access."""

import json
import re
from dataclasses import asdict, dataclass, replace
from decimal import Decimal
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, model_validator

from app.agent.budget import MAX_ATTEMPTS, MAX_OPERATIONS, Metrics
from app.agent.discovery import DiscoveryRecord
from app.agent.finalization import (
    Assessment, Explanation, Fact, _Balance, _Debits, _Disputes, _Refund, _Reversal,
    _render, explain_pair, grounded, project_facts,
)
from app.agent.graph import (
    M2_SNAPSHOT, EvidenceProvenance, InvestigationOutcome, PairedEvidence, fallback_explanation,
)
from app.banking.evidence import Posting
from app.rules.financial import Financial, Sources, describe, review, route
from app.investigations.policy_v4 import Event, PolicyRecord, validate_policy
from app.investigations.contracts import InvestigationResult
from app.rules.routing import Assertion, DisputeSource, Route, decide
from app.rules.reconciliation import PairedResult, ReconciliationResult, duplicate_reason, reconcile_pair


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
        if (result.determination != "indeterminate" or result.net_deduction is not None
                or result.outstanding_excess is not None):
            raise ValueError("Ambiguous postings require unknown balances")
    else:
        net = totals["debits"] - totals["reversal"] - totals["refund"]
        obligation = result.purchase_obligation
        if (obligation is None or obligation <= 0 or net != result.net_deduction
                or max(Decimal(0), net - obligation) != result.outstanding_excess):
            raise ValueError("Balances differ from the counted postings")
        if result.determination == "determined":
            debits = [e for e in sources.postings if e.direction == "DEBIT"]
            if (len(debits) not in (1, 2) or any(e.amount != obligation for e in debits)
                    or net < obligation):
                raise ValueError("Invalid determined purchase totals")
            reason = "single_debit" if len(debits) == 1 else duplicate_reason(
                totals["reversal"], totals["refund"], net - obligation,
            )
            if result.reasons != (reason,):
                raise ValueError("Determination differs from the counted corrections")


def _validate_metrics(m: Metrics) -> None:
    tokens = (m.input_tokens, m.output_tokens, m.total_tokens)
    if (min(m.logical_calls, m.api_attempts, m.tool_executions, m.refinements, m.elapsed_seconds) < 0
            or any(n is not None and n < 0 for n in tokens)
            or m.usage_complete and (None in tokens or not m.api_attempts)):
        raise ValueError("Invalid execution metrics")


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
    def check_outcome(self, info: ValidationInfo) -> Self:
        _validate_metrics(self.metrics)
        r, e, p = self.reconciliation, self.explanation, self.provenance
        if self.result.status != "unresolved":
            raise ValueError("An investigation cannot resolve a complaint")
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
            and not (info.context == "denied" and e.source == "deterministic")
        ):
            raise ValueError("Unexpected explanation source")
        if e.assessment is not None and not grounded(e.assessment, e.facts, r):
            raise ValueError("Invalid assessment citations or verdicts")
        if e.text != _render(e.facts, r, e.assessment):
            raise ValueError("Explanation differs from the cited facts")
        return self


class _PairedExplanation(_ExplanationV1):
    facts: tuple[Fact, _Debits, _Reversal, _Refund, _Balance, _Disputes, Fact] | tuple[()]


class OutcomeV2(_Stored):
    """A bounded pair has its own evidence and independently reproducible financial proof."""
    version: Literal["v2"]
    result: InvestigationResult
    reconciliation: PairedResult
    termination_reason: Literal["determined", "indeterminate"]
    fallback_reason: Literal["recursion_limit"] | None
    metrics: Metrics
    explanation: _PairedExplanation
    provenance: PairedEvidence

    @model_validator(mode="after")
    def check_pair(self) -> Self:
        _validate_metrics(self.metrics)
        p, r, e = self.provenance, self.reconciliation, self.explanation
        if (p.effective_at != M2_SNAPSHOT or len(set(p.dispute_ids)) != len(p.dispute_ids)
                or any(c.network_reference is not None for tx in p.payments for c in tx.clearings)
                or any(f.refund_reference is not None for tx in p.payments for f in tx.refunds)
                or reconcile_pair(p.payments, p.receipts, p.effective_at) != r
                or self.termination_reason != r.determination
                or self.result != InvestigationResult(status="unresolved", net_deduction=r.net_deduction,
                                                      outstanding_excess=r.outstanding_excess)):
            raise ValueError("Inconsistent paired evidence")
        if self.fallback_reason:
            expected = fallback_explanation(self.fallback_reason)
        else:
            scope = e.facts[0].ref.rsplit("_", 1)[-1] if e.facts else ""
            if not re.fullmatch("[0-9a-f]{12}", scope):
                raise ValueError("Invalid paired citation scope")
            expected = explain_pair(r, len(p.dispute_ids), scope)
        if Explanation(e.text, e.source, e.facts, e.assessment, e.failure) != expected:
            raise ValueError("Invalid paired explanation")
        return self


class RoutingEvidence(_Stored):
    assertion: Assertion
    dispute_sources: tuple[DisputeSource, ...]
    routing: Route


class OutcomeV5(_Stored):
    version: Literal["v5"]
    kind: Literal["payment_review"]
    sources: Sources
    financial: Financial
    discovery: DiscoveryRecord | None
    assertion: Assertion
    routing: Route
    dispute_sources: tuple[DisputeSource, ...]
    result: InvestigationResult
    termination_reason: Literal["determined", "indeterminate"]
    explanation: str
    metrics: Metrics
    policy: PolicyRecord | None

    def restore(self) -> InvestigationOutcome:
        f = review(self.sources, M2_SNAPSHOT)
        # Earlier V5 labelled an exact mixed recovery as a reversal. Preserve that
        # historical description only with matching credits and manual review.
        if (self.financial.movement == "payment_reversed" and f.review_required
                and f.movement != "unmatched_reference" and f.posted_reversal_credits
                and f.posted_refund_credits
                and f.gross_posted_debits == f.posted_reversal_credits + f.posted_refund_credits):
            f = f.model_copy(update={"movement": "payment_reversed"})
        tx = self.sources.payment.transaction
        disputes = self.dispute_sources
        m = self.metrics
        _validate_metrics(m)
        if (len({d.dispute_id for d in disputes}) != len(disputes)
                or any(d.transaction_id != tx.transaction_id or d.disputed_amount <= 0
                       or not tx.initiated_at <= d.opened_at <= M2_SNAPSHOT
                       or d.closed_at and not d.opened_at <= d.closed_at <= M2_SNAPSHOT
                       or d.status in ("CLOSED", "REJECTED", "RESOLVED") and not d.closed_at
                       for d in disputes)):
            raise ValueError("Invalid dispute evidence")
        d, trace = self.discovery, self.sources.trace
        if (trace and not d or d and (
                not d.checked_payment or d.disputes != len(disputes)
                or d.reason not in ("discovery_only", "discovery_clarify")
                or d.truncated != bool(trace and trace.has_more)
                or d.purchases is not None and not d.linked_refund and d.purchases != 1
                or (f.association == "candidate") != ("order_confirmation" in d.missing)
                or ("refund_trace" in d.missing) != bool(trace and not trace.linked)
                or d.related_refunds != len(self.sources.payment.refunds)
                or d.refunds != (len(trace.candidates) if trace else None)
                or d.linked_refund != bool(trace and trace.linked)
                or d.exact_reference != (trace.exact if trace else None)
                or d.unallocated_credits != (trace.unallocated_credits if trace else 0)
                or m.tool_executions != len(d.operations) + 2
                or m.logical_calls != 1 + int(bool(d.follow_up)))):
            raise ValueError("Invalid discovery provenance")
        expected = "indeterminate" if f.review_required or f.missing else "determined"
        if (self.financial != f or self.routing != route(f, self.assertion, disputes, M2_SNAPSHOT)
                or self.result != InvestigationResult(status="unresolved", net_deduction=f.net_deduction)
                or self.explanation != describe(f) or self.termination_reason != expected
                or m.logical_calls > 2 or m.api_attempts > 4 or m.tool_executions > MAX_OPERATIONS):
            raise ValueError("Invalid financial reconstruction")
        out = InvestigationOutcome(
            self.result, None, expected, None, m, Explanation(self.explanation, "deterministic"),
            assertion=self.assertion, dispute_sources=disputes, routing=self.routing,
            events=(Event(channel=tx.channel, initiated_at=tx.initiated_at),), policy=self.policy,
            discovery=d, sources=self.sources, financial=f,
        )
        if self.policy:
            _validate_metrics(self.policy.metrics)
            validate_policy(out, self.policy)
        return out


def serialize_outcome(outcome: InvestigationOutcome) -> dict[str, object]:
    if outcome.policy and (not outcome.routing or outcome.events != outcome.policy.events):
        raise ValueError("Policy requires consistent event and routing provenance")
    if outcome.financial:
        saved = OutcomeV5(
            version="v5", kind="payment_review", sources=outcome.sources, financial=outcome.financial,
            discovery=outcome.discovery, assertion=outcome.assertion, routing=outcome.routing,
            dispute_sources=outcome.dispute_sources, result=outcome.result, metrics=outcome.metrics,
            explanation=outcome.explanation.text, termination_reason=outcome.termination_reason, policy=outcome.policy,
        )
        if saved.restore() != outcome:
            raise ValueError("Financial outcome mismatch")
        return saved.model_dump(mode="json")
    fields = asdict(outcome)
    fields.pop("sources")
    fields.pop("financial")
    fields.pop("duplicate_v5")
    fields.pop("events")
    fields.pop("policy")
    fields.pop("discovery")
    extra = {key: fields.pop(key) for key in RoutingEvidence.model_fields}
    contract = OutcomeV2 if isinstance(outcome.provenance, PairedEvidence) else OutcomeV1
    version = "v2" if contract is OutcomeV2 else "v1"
    data = contract.model_validate({"version": version, **fields}, context=outcome.assertion).model_dump(mode="json")
    if outcome.discovery and (not outcome.routing or outcome.policy):
        raise ValueError("Discovery cannot carry a financial recommendation")
    if outcome.routing is not None:
        data.update(RoutingEvidence.model_validate(extra).model_dump(mode="json"), version="v3")
        if outcome.policy is not None:
            data.update(version="v4", policy=outcome.policy.model_dump(mode="json"))
        if outcome.duplicate_v5:
            data.update(version="v5", kind="duplicate")
        if outcome.discovery:
            data.update(version="discovery_v1", discovery=outcome.discovery.model_dump(mode="json"))
        deserialize_outcome(data)
    return data


def deserialize_outcome(data: dict[str, object]) -> InvestigationOutcome:
    if not isinstance(data, dict):
        raise ValueError("Expected an outcome object")
    if data.get("version") == "v5":
        if data.get("kind") == "duplicate":
            # The duplicate branch deliberately preserves every V4 evidence check.
            raw = data.copy()
            raw.pop("kind")
            raw["version"] = "v4" if "policy" in raw else "v3"
            restored = deserialize_outcome(raw)
            if not restored.reconciliation:
                raise ValueError("Missing duplicate investigation")
            return replace(restored, duplicate_v5=True)
        saved = OutcomeV5.model_validate_json(json.dumps(data, allow_nan=False), strict=True)
        if saved.model_dump(mode="json") != data:
            raise ValueError("Noncanonical financial record")
        return saved.restore()
    extra = {}
    policy = None
    discovery = None
    if data.get("version") == "discovery_v1":
        data = data.copy()
        raw_record = data.pop("discovery", None)
        discovery = DiscoveryRecord.model_validate_json(json.dumps(raw_record), strict=True)
        if discovery.model_dump(mode="json") != raw_record:
            raise ValueError("Invalid discovery record")
        data["version"] = "v3"
    if data.get("version") == "v4":
        data = data.copy()
        raw_policy = data.pop("policy", None)
        policy = PolicyRecord.model_validate_json(json.dumps(raw_policy, allow_nan=False), strict=True)
        if policy.model_dump(mode="json") != raw_policy:
            raise ValueError("Noncanonical policy outcome")
        _validate_metrics(policy.metrics)
        data["version"] = "v3"
    if data.get("version") == "v3":
        data = data.copy()
        if not RoutingEvidence.model_fields.keys() <= data.keys():
            raise ValueError("Missing routing evidence")
        raw = {key: data.pop(key) for key in RoutingEvidence.model_fields}
        proof = RoutingEvidence.model_validate_json(json.dumps(raw), strict=True)
        if proof.model_dump(mode="json") != raw:
            raise ValueError("Invalid routing evidence")
        p = data.get("provenance")
        data["version"] = "v2" if isinstance(p, dict) and "payments" in p else "v1"
        extra = {key: getattr(proof, key) for key in raw}
    contract = OutcomeV2 if data.get("version") == "v2" else OutcomeV1
    stored = contract.model_validate_json(json.dumps(data, allow_nan=False), strict=True,
                                          context=extra.get("assertion"))
    if stored.model_dump(mode="json") != data:
        raise ValueError("Expected a complete canonical outcome")
    if extra:
        p = stored.provenance
        sources = proof.dispute_sources
        ids = tuple(d.dispute_id for d in sources)
        if ids != (p.dispute_ids if p else ()):
            raise ValueError("Dispute provenance mismatch")
        txs = {tx.transaction.transaction_id for tx in p.payments} if isinstance(p, PairedEvidence) else (
            {p.transaction_id} if p else set())
        if any(d.transaction_id not in txs or d.opened_at > M2_SNAPSHOT or d.disputed_amount <= 0
               or (d.status in ("CLOSED", "RESOLVED", "REJECTED") and d.closed_at is None)
               or (d.closed_at and not d.opened_at <= d.closed_at <= M2_SNAPSHOT) for d in sources):
            raise ValueError("Invalid dispute source")
        r = stored.reconciliation
        amount = p.receipts[0].amount if isinstance(p, PairedEvidence) else r.purchase_obligation if r else None
        if decide(proof.assertion, stored.fallback_reason, stored.termination_reason, sources, amount) != proof.routing:
            raise ValueError("Inconsistent routing decision")
    if discovery:
        m = stored.metrics
        if (stored.reconciliation or stored.termination_reason != "fallback"
                or discovery.reason != stored.fallback_reason or m.logical_calls > 2
                or m.api_attempts > MAX_ATTEMPTS or m.tool_executions > MAX_OPERATIONS
                or m.tool_executions < len(discovery.operations) + 2 * discovery.checked_payment
                or (discovery.reason == "discovery_urgent") != (proof.assertion == "denied")):
            raise ValueError("Invalid discovery state")
    e = stored.explanation
    outcome = InvestigationOutcome(
        stored.result, stored.reconciliation, stored.termination_reason, stored.fallback_reason,
        stored.metrics, Explanation(e.text, e.source, e.facts, e.assessment, e.failure), stored.provenance,
        events=policy.events if policy else (), policy=policy, discovery=discovery, **extra,
    )
    if policy:
        validate_policy(outcome, policy)
    return outcome


@dataclass(frozen=True)
class CitationSources:
    transaction_id: UUID
    receipt_reference: str | None
    posting_ids: tuple[UUID, ...]
    dispute_ids: tuple[UUID, ...]
    related_transaction_id: UUID | None = None
    second_receipt_reference: str | None = None
    authorization_ids: tuple[UUID, ...] = ()
    release_ids: tuple[UUID, ...] = ()
    clearing_ids: tuple[UUID, ...] = ()


def resolve_citation(outcome: InvestigationOutcome, ref: str) -> CitationSources:
    """Resolve only a fact in this outcome. No ephemeral transaction aliases are needed."""
    fact = next((f for f in outcome.explanation.facts if f.ref == ref), None)
    p, r = outcome.provenance, outcome.reconciliation
    if fact is None or p is None or r is None:
        raise ValueError("Unknown evidence reference")
    if isinstance(p, PairedEvidence) and isinstance(r, PairedResult):
        receipt = fact.kind in ("receipt", "balance")
        entries = {e.entry_id: e for payment in p.payments for e in payment.ledger_entries}
        return CitationSources(
            r.transaction_id, r.receipt_reference if receipt else None,
            tuple(key for key in r.entry_ids if fact.kind in ("balance", _kind(entries[key]))),
            p.dispute_ids if fact.kind == "dispute" else (), r.related_transaction_id,
            r.second_receipt_reference if receipt else None,
            r.authorization_ids if fact.kind == "hold" else (),
            tuple(rev.reversal_id for payment in p.payments for rev in payment.reversals
                  if fact.kind == "hold" and rev.authorization_id is not None),
            r.clearing_ids if fact.kind == "hold" else (),
        )
    return CitationSources(
        p.transaction_id, r.receipt_reference if fact.kind in ("receipt", "balance") else None,
        tuple(e.entry_id for e in p.postings if fact.kind in ("balance", _kind(e))),
        p.dispute_ids if fact.kind == "dispute" else (),
    )

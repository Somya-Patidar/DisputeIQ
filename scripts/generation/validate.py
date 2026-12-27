"""Offline checks of generated records. No database connection or artifact export."""

import argparse
from collections import Counter, defaultdict
from dataclasses import asdict, fields
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from resource import RUSAGE_SELF, getrusage
from time import perf_counter
from uuid import UUID

from app.db.models import BANKING_TABLES, Transaction

from .common import ExpectedOutcome, Receipt
from .dataset import SCENARIOS, Dataset, Observation, generate_dataset
from .failed_payments import SyntheticRecoveryPolicy
from .refunds import MerchantMessage, SyntheticProcessingPolicy

ZERO = Decimal("0.00")


def fingerprint(data: Dataset) -> str:
    """Include every mapped value, collection order and all offline metadata."""
    digest = sha256()
    if data.banking.keys() != BANKING_TABLES.keys():
        raise ValueError("Unexpected banking table membership")
    for name in sorted(BANKING_TABLES):
        columns = BANKING_TABLES[name].columns
        for row in data.banking[name]:
            values = tuple(getattr(row, c.key) for c in columns)
            digest.update(repr((name, values)).encode())
    for mapping in (data.complaints, data.policies, data.private):
        for key, value in mapping.items():
            digest.update(repr((key, value)).encode())
    return digest.hexdigest()


def _index(data: Dataset, cutoff: datetime) -> dict:
    # Index every table by its UUID. Verify even optional composite links when present.
    tables = BANKING_TABLES
    assert data.banking.keys() == tables.keys()
    ids = set(data.private) | {case.group_id for case in data.private.values()}
    indexes = {}
    findings = {c.answer.finding for c in data.private.values()}
    for name, rows in data.banking.items():
        table = tables[name]
        pk, = table.primary_key.columns
        allowed = set(table.c.keys()) | {"_sa_instance_state"}
        index = {}
        for row in rows:
            key = getattr(row, pk.key)
            assert key.version == 4 and key not in ids
            ids.add(key)
            index[key] = row
            assert row.__table__ is table
            assert vars(row).keys() <= allowed
            for col in table.columns:
                value = getattr(row, col.key)
                assert col.nullable or value is not None
                if isinstance(value, str):
                    assert value not in findings and not any(code in value for code in SCENARIOS)
                if col.key in ("amount", "disputed_amount"):
                    assert isinstance(value, Decimal) and value.is_finite() and value > ZERO
                    assert value.as_tuple().exponent == -2
                if col.key.endswith("_at") and value is not None:
                    assert value.utcoffset() is not None
                    assert col.key == "expires_at" or value <= cutoff
        indexes[name] = index
    for name, rows in data.banking.items():
        for fk in tables[name].foreign_key_constraints:
            # All banking composite keys contain the referenced UUID primary key.
            target, = [link for link in fk.elements if link.column.primary_key]
            for row in rows:
                key = getattr(row, target.parent.key)
                if key is None:
                    continue
                parent = indexes[fk.referred_table.name][key]
                assert all(getattr(row, link.parent.key) == getattr(parent, link.column.key)
                           for link in fk.elements)
    return indexes


def _check_evidence(
    data: Dataset, key: UUID, idx: dict, tx: Transaction, cutoff: datetime,
    authorized_at: datetime, debit_time: datetime | None,
) -> list[Receipt]:
    case = data.private[key]
    answer = case.answer
    code = answer.scenario
    amount = tx.amount
    complaint = data.complaints[key]
    assert {f.name for f in fields(complaint)} == {"customer_id", "text", "evidence"}
    evidence = complaint.evidence
    for item in evidence:
        assert isinstance(item, (Observation, Receipt, MerchantMessage))
        assert (item.issued_at if isinstance(item, Receipt) else item.recorded_at) <= cutoff
    visible = repr(asdict(complaint))
    assert answer.finding not in visible and not any(label in visible for label in SCENARIOS)
    assert all(str(t) not in visible and t.hex not in visible for t in case.targets)
    observations = [item for item in evidence if isinstance(item, Observation)]
    if code in ("S6", "S7"):
        assert len(observations) == 2 and all(m.source == "customer" for m in observations)
        if code == "S6":
            assert "do not recognize" in observations[1].text or "don't remember" in observations[1].text
        else:
            assert "one purchase" in observations[0].text and "two purchases" in observations[1].text
    if code == "F2":
        event, = observations
        assert event.source == "payment log" and event.recorded_at > authorized_at
    if code in ("F3", "F4", "F5", "F6", "F7"):
        event, = observations
        assert debit_time is not None and event.source == "merchant" and event.recorded_at >= debit_time
        assert (tx.merchant_order_reference in event.text if code == "F7" else "confirmation" in event.text)
    if code == "F8":
        retry, = observations
        assert len(case.targets) == 2 and "same order" in retry.text
    receipts = [r for r in evidence if isinstance(r, Receipt)]
    assert all(r.merchant_name == idx["merchants"][tx.merchant_id].merchant_name
               and r.amount == amount for r in receipts)
    return receipts


def _check_references(data: Dataset, targets: set[UUID]) -> None:
    # An order reference can be reused within a purchase, never between cases.
    references = []
    for table, column in (("clearing_records", "network_reference"),
                          ("refunds", "refund_reference"), ("disputes", "dispute_reference")):
        references.extend(getattr(row, column) for row in data.banking[table])
    orders = {t.transaction_id: t.merchant_order_reference for t in data.banking["transactions"]}
    references.extend(ref for key, ref in orders.items() if key not in targets and ref)
    for key, case in data.private.items():
        evidence = data.complaints[key].evidence
        refs = {orders[t] for t in case.targets}
        refs.update(item.order_reference for item in evidence if isinstance(item, Receipt))
        references.extend(refs - {None})
        if case.answer.scenario == "R7":
            references.extend(m.refund_reference for m in evidence
                              if isinstance(m, MerchantMessage) and m.event == "SUBMITTED")
    assert all(references) and len(references) == len(set(references))


def validate(data: Dataset, *, reference_time: datetime, cases_per_scenario: int = 20,
             history_min: int = 3, history_max: int = 10) -> None:
    """Independently reconstruct target finances and verify all ordinary purchases."""
    if not __debug__:
        raise RuntimeError("Run validation without Python optimization")
    if reference_time.utcoffset() is None:
        raise ValueError("reference_time must be timezone-aware")
    cutoff = reference_time.astimezone(UTC)
    n = len(SCENARIOS) * cases_per_scenario
    assert len(data.private) == n and data.private.keys() == data.complaints.keys()
    assert data.policies.keys() <= data.private.keys()
    groups = {case.group_id for case in data.private.values()}
    assert len(groups) == n and groups.isdisjoint(data.private)
    counts = Counter((c.answer.scenario, c.partition) for c in data.private.values())
    for scenario in SCENARIOS:
        assert counts[scenario, "held_out"] == round(cases_per_scenario / 5)
        assert counts[scenario, "development"] == cases_per_scenario - round(cases_per_scenario / 5)
    idx = _index(data, cutoff)
    assert len(idx["customers"]) == len(idx["cards"]) == n
    owners = {c.customer_id: key for key, c in data.complaints.items()}
    assert owners.keys() == idx["customers"].keys()
    assert {card.customer_id for card in idx["cards"].values()} == owners.keys()
    # A unique customer and card per case plus the verified FK paths above
    # confine every non-merchant row to exactly one evaluation partition.
    by_case = defaultdict(list)
    for tx in data.banking["transactions"]:
        card = idx["cards"][tx.card_id]
        assert idx["customers"][card.customer_id].created_at <= card.issued_at <= tx.initiated_at
        assert tx.currency == "INR" and tx.channel in ("POS", "ECOMMERCE")
        by_case[owners[card.customer_id]].append(tx)
    auths = {a.transaction_id: a for a in data.banking["authorizations"]}
    assert len(auths) == len(idx["authorizations"]) == len(idx["transactions"])
    captured = set()
    for c in data.banking["clearing_records"]:
        auth = auths[c.transaction_id]
        assert c.authorization_id == auth.authorization_id and c.amount == auth.amount
        assert c.status == "ACCEPTED" and auth.authorized_at <= c.received_at <= c.processed_at
        captured.add(c.transaction_id)
    for tx_id, a in auths.items():
        tx = idx["transactions"][tx_id]
        assert tx.initiated_at <= a.requested_at <= a.authorized_at and tx.amount == a.amount
        assert a.status == ("CAPTURED" if tx_id in captured else "APPROVED")
        if tx_id not in captured:
            assert not a.released_at and (not a.expires_at or a.expires_at > cutoff)

    targets = {tx for case in data.private.values() for tx in case.targets}
    assert len(targets) == sum(len(case.targets) for case in data.private.values())
    _check_references(data, targets)
    for r in data.banking["reversals"]:
        assert r.transaction_id in targets and r.clearing_id and r.authorization_id is None
        assert r.initiated_at >= idx["clearing_records"][r.clearing_id].processed_at
        assert (r.completed_at is not None) == (r.status == "COMPLETED")
    for r in data.banking["refunds"]:
        assert r.transaction_id is None or r.transaction_id in targets
        assert r.initiated_at <= r.observed_at and r.currency == "INR"
        if r.issuer_received_at:
            assert r.initiated_at <= r.issuer_received_at <= r.observed_at
        if r.status == "FAILED":
            assert r.initiated_at <= r.failed_at <= r.observed_at
    debits, reversals, credits, unmatched = (Counter() for _ in range(4))
    posted_sources = set()
    debit_times = {}
    refunds_by_card = defaultdict(list)
    for r in data.banking["refunds"]:
        refunds_by_card[r.card_id].append(r)
    reversals_by_tx = {r.transaction_id: r for r in data.banking["reversals"]}
    disputes = {d.transaction_id: d for d in data.banking["disputes"]}
    for e in data.banking["ledger_entries"]:
        sources = [s for s in (e.clearing_id, e.reversal_id, e.refund_id) if s]
        source, = sources
        assert source not in posted_sources
        posted_sources.add(source)
        if e.clearing_id:
            c = idx["clearing_records"][source]
            assert e.direction == "DEBIT" and c.processed_at <= e.posted_at and c.amount == e.amount
            debits[e.transaction_id] += e.amount
            debit_times[e.transaction_id] = e.posted_at
        elif e.reversal_id:
            r = idx["reversals"][source]
            assert e.direction == "CREDIT" and r.amount == e.amount
            assert r.initiated_at <= r.completed_at <= e.posted_at
            reversals[e.transaction_id] += e.amount
        else:
            r = idx["refunds"][source]
            assert e.transaction_id is None and e.direction == "CREDIT" and e.amount == r.amount
            assert r.issuer_received_at <= e.posted_at
            if r.transaction_id:
                credits[r.transaction_id] += e.amount
            else:
                unmatched[r.card_id] += e.amount
    assert posted_sources == (
        set(idx["clearing_records"])
        | {r.refund_id for r in data.banking["refunds"] if r.status == "POSTED"}
        | {r.reversal_id for r in data.banking["reversals"] if r.status == "COMPLETED"}
    )
    assert all(d.transaction_id in targets for d in data.banking["disputes"])
    assert len(disputes) == len(data.banking["disputes"]) == cases_per_scenario
    assert len(reversals_by_tx) == len(data.banking["reversals"]) == 5 * cases_per_scenario
    for key, case in data.private.items():
        transactions = by_case[key]
        assert set(case.targets) <= {tx.transaction_id for tx in transactions}
        background = [tx for tx in transactions if tx.transaction_id not in case.targets]
        assert history_min <= len(background) <= history_max
        for tx in background:
            assert tx.processing_status == "APPROVED" and tx.transaction_id in captured
            assert debits[tx.transaction_id] == tx.amount
        tx = idx["transactions"][case.targets[0]]
        amount = tx.amount
        for target in case.targets:
            related = idx["transactions"][target]
            assert (related.amount, related.merchant_id, related.channel) == (
                amount, tx.merchant_id, tx.channel
            )
        gross = sum((debits[t] for t in case.targets), ZERO)
        restored = sum((reversals[t] for t in case.targets), ZERO)
        linked = sum((credits[t] for t in case.targets), ZERO)
        held = sum((auths[t].amount for t in case.targets if t not in captured), ZERO)
        unallocated = unmatched[tx.card_id]
        answer = case.answer
        code = answer.scenario
        assert tx.processing_status == ("UNKNOWN" if code == "F2" else "APPROVED")
        if code in ("S4", "F4", "F5", "F6", "R9"):
            reversal = reversals_by_tx[tx.transaction_id]
            assert reversal.status == ("PENDING" if code in ("F5", "F6") else "COMPLETED")
            assert reversal.initiated_at >= debit_times[tx.transaction_id]
        if code == "S8":
            dispute = disputes[tx.transaction_id]
            assert dispute.status == answer.dispute_status == "UNDER_REVIEW"
            assert dispute.disputed_amount == amount and dispute.opened_at >= debit_times[tx.transaction_id]
        if code == "S2":
            assert len(case.targets) in (1, 2)
        else:
            assert len(case.targets) == (2 if code in ("S1", "S3", "S6", "S7", "F8") else 1)
        expected_units = 2 if code in ("S2", "S3", "S4", "S5", "S6", "S7", "S8", "F8") else 1
        if code in ("F1", "F2"):
            expected_units = 0
        assert gross == answer.posted == expected_units * amount
        assert restored == answer.reversal_credit == (amount if code in ("S4", "F4", "R9") else ZERO)
        assert linked + unallocated == answer.refund_credit
        assert held == (amount if code in ("S1", "F1", "F2") else ZERO)
        assert answer.net == (None if unallocated else gross - restored - linked)

        records = refunds_by_card[tx.card_id]
        evidence = data.complaints[key].evidence
        receipts = _check_evidence(data, key, idx, tx, cutoff,
                                   auths[tx.transaction_id].authorized_at, debit_times.get(tx.transaction_id))
        if isinstance(answer, ExpectedOutcome):
            assert len(records) == int(code == "S5")
            assert held == answer.held and not unallocated
            assert linked == (amount if code == "S5" else ZERO)
            if code in ("S1", "S2", "S3", "S4", "S5", "S8", "F8"):
                assert {r.order_reference for r in receipts} == {
                    idx["transactions"][t].merchant_order_reference for t in case.targets
                }
                obligation = sum((r.amount for r in receipts), ZERO)
                assert obligation == answer.obligation == (2 if code == "S3" else 1) * amount
                assert answer.excess == gross - restored - linked - obligation
            else:
                assert answer.obligation is answer.excess is None
        else:
            assert answer.purchase_amount == amount and answer.unmatched == unallocated
            receipt, = receipts
            messages = [m for m in evidence if isinstance(m, MerchantMessage)]
            assert all(m.order_reference == receipt.order_reference for m in messages)
            states = {"R2": "PROCESSING", "R3": "POSTED", "R4": "POSTED",
                      "R5": "FAILED", "R6": "ISSUER_RECEIVED", "R7": "POSTED"}
            if code in states:
                assert len(records) in ((2, 3, 4) if code == "R4" else (1,))
                assert all(r.status == states[code] for r in records)
                references = {m.refund_reference for m in messages if m.event == "SUBMITTED"}
                assert references and None not in references
                if code == "R7":
                    assert records[0].refund_reference not in references
                else:
                    assert references == {r.refund_reference for r in records}
            else:
                assert not records
            if code == "R1":
                assert [m.event for m in messages] == ["PROMISED", "NOT_SUBMITTED"]
            if code == "R8":
                assert messages[0].amount < amount and any(
                    isinstance(m, Observation) and f"{amount:.2f}" in m.text for m in evidence
                )
            assert answer.attributable == (None if unallocated else linked)
            confirmed = [m.amount for m in evidence if isinstance(m, MerchantMessage)
                         and m.event in ("APPROVED", "PROMISED")]
            if code in ("R8", "R9"):
                assert not confirmed and answer.entitlement is None
                assert answer.outstanding == (ZERO if code == "R9" else None)
            else:
                due, = confirmed
                assert due == answer.entitlement
                assert answer.outstanding == (None if unallocated else due - linked)
                if code == "R4":
                    assert ZERO < linked < due < amount
                elif code == "R7":
                    assert unallocated == amount and linked == ZERO
                else:
                    assert linked == (due if code == "R3" else ZERO)

        if code in ("F3", "F4", "F5", "F6"):
            policy = data.policies[key]
            assert isinstance(policy, SyntheticRecoveryPolicy)
            assert (cutoff > policy.deadline(debit_times[tx.transaction_id])) == (code == "F6")
        elif code == "R2":
            policy = data.policies[key]
            assert isinstance(policy, SyntheticProcessingPolicy)
            assert policy.within_window(records[0].initiated_at, cutoff)
        else:
            assert key not in data.policies


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--reference-time", type=datetime.fromisoformat, default="2026-01-10T12:30:00+00:00")
    parser.add_argument("--cases-per-scenario", type=int, default=20)
    parser.add_argument("--history-min", type=int, default=3)
    parser.add_argument("--history-max", type=int, default=10)
    args = vars(parser.parse_args())
    seed = args.pop("seed")
    started = perf_counter()
    data = generate_dataset(seed=seed, **args)
    generated = perf_counter()
    validate(data, **args)
    validated = perf_counter()
    print("Cases", len(data.private), Counter(c.partition for c in data.private.values()))
    print("Background purchases", len(data.banking["transactions"]) - sum(
        len(case.targets) for case in data.private.values()
    ))
    print("Rows", {name: len(rows) for name, rows in data.banking.items()})
    print(f"Generation {generated-started:.3f}s, validation {validated-generated:.3f}s")
    print(f"Peak process RSS {getrusage(RUSAGE_SELF).ru_maxrss / 1024:.1f} MiB (Linux)")


if __name__ == "__main__":
    main()

import random
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from scripts.generation.dataset import SCENARIOS, generate_dataset
from scripts.generation.validate import fingerprint, validate

CUTOFF = datetime(2026, 1, 10, 12, 30, tzinfo=UTC)


def test_reproducibility_and_partition_stability() -> None:
    state = random.getstate()
    params = dict(reference_time=CUTOFF, cases_per_scenario=2, history_min=0, history_max=0)
    small = generate_dataset(seed=42, **params)
    validate(small, **params)
    assert fingerprint(small) == fingerprint(generate_dataset(seed=42, **params))
    other = generate_dataset(seed=43, **params)
    assert fingerprint(small) != fingerprint(other)
    assert {t.amount for t in small.banking["transactions"]} != {
        t.amount for t in other.banking["transactions"]
    }
    assert random.getstate() == state
    larger = generate_dataset(seed=42, reference_time=CUTOFF, cases_per_scenario=5)
    assert all(larger.private[k] == case for k, case in small.private.items())


def test_distribution_variation_and_reconciliation() -> None:
    data = generate_dataset(seed=42, reference_time=CUTOFF, cases_per_scenario=5)
    validate(data, reference_time=CUTOFF, cases_per_scenario=5)
    cases = data.private
    assert len(cases) == 125
    counts = Counter((c.partition, c.answer.scenario) for c in cases.values())
    for code in SCENARIOS:
        assert (counts["development", code], counts["held_out", code]) == (4, 1)
    customers = {
        split: {data.complaints[k].customer_id for k, c in cases.items() if c.partition == split}
        for split in ("development", "held_out")
    }
    assert customers["development"].isdisjoint(customers["held_out"])
    tx = {t.transaction_id: t for t in data.banking["transactions"]}
    targets = {t for case in cases.values() for t in case.targets}
    assert {tx[t].channel for t in targets} == {"POS", "ECOMMERCE"}
    assert len({m.merchant_category_code for m in data.banking["merchants"]}) > 1
    assert {tx[t].merchant_order_reference is None for t in targets} == {True, False}
    assert len({tx[t].amount for t in targets}) > 50
    assert len({tx[t].initiated_at for t in targets}) > 50
    assert {len(c.targets) for c in cases.values() if c.answer.scenario == "S2"} == {1, 2}
    partials = [c for c in cases.values() if c.answer.scenario == "R4"]
    assert {sum(r.transaction_id in c.targets for r in data.banking["refunds"])
            for c in partials} == {2, 3, 4}
    assert len({c.answer.entitlement / c.answer.purchase_amount for c in partials}) > 1
    for k, case in cases.items():
        if case.answer.scenario == "F8":
            assert len(case.targets) == 2
            assert any(word in data.complaints[k].text for word in ("fail", "error", "didn't"))
        for t in case.targets:
            assert t.hex not in repr(data.complaints[k]) and str(t) not in repr(data.complaints[k])
    # History can precede or follow the complaint transaction in the shuffled table.
    assert any(t not in targets for t in list(tx)[:10])
    assert any(t in targets for t in list(tx)[-20:])


def test_validator_rejects_contaminated_totals_and_wrong_scope() -> None:
    data = generate_dataset(seed=42, reference_time=CUTOFF, cases_per_scenario=1)
    case = next(iter(data.private.values()))
    background = next(t for t in data.banking["transactions"]
                      if t.transaction_id not in {x for c in data.private.values() for x in c.targets})
    row = next(e for e in data.banking["ledger_entries"] if e.transaction_id == background.transaction_id)
    row.amount += Decimal("0.01")
    with pytest.raises(AssertionError):
        validate(data, reference_time=CUTOFF, cases_per_scenario=1)
    row.amount -= Decimal("0.01")
    target = next(t for t in data.banking["transactions"] if t.transaction_id in case.targets)
    target.card_id = next(c.card_id for c in data.banking["cards"] if c.card_id != target.card_id)
    with pytest.raises(AssertionError):
        validate(data, reference_time=CUTOFF, cases_per_scenario=1)


@pytest.mark.parametrize("options", [
    {"cases_per_scenario": 0}, {"history_min": -1}, {"history_min": 5, "history_max": 2},
])
def test_invalid_sizes(options: dict[str, int]) -> None:
    with pytest.raises(ValueError):
        generate_dataset(seed=42, reference_time=CUTOFF, **options)


def test_validator_rejects_leaked_labels_and_reused_references() -> None:
    data = generate_dataset(seed=42, reference_time=CUTOFF, cases_per_scenario=1)
    merchant = data.banking["merchants"][0]
    name = merchant.merchant_name
    merchant.merchant_name = "S2 " + name
    with pytest.raises(AssertionError):
        validate(data, reference_time=CUTOFF, cases_per_scenario=1)
    merchant.merchant_name = name
    first, second = data.banking["clearing_records"][:2]
    first.network_reference = second.network_reference
    with pytest.raises(AssertionError):
        validate(data, reference_time=CUTOFF, cases_per_scenario=1)

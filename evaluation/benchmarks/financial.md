# Financial evaluation v1

Frozen application and generator revision `2ed168760eaa76eb4cddc2deb08135f524259ced`.
Use the existing backend environment and exclusive, empty, migrated local
`disputeiq_test` at `b62caf1106b2`. From the repository root:

```bash
HF_HUB_OFFLINE=1 backend/.venv/bin/python -W error -m pytest -q backend/tests/unit/test_financial_evaluation.py
PYTHONPATH=backend HF_HUB_OFFLINE=1 backend/.venv/bin/python -W error -m evaluation.benchmarks.investigations --split development
```

Seed 42, 20 groups per definition before partitioning, 16 development and
four held-out groups each, 3–10 background purchases, cutoff 2026-01-10
12:30 UTC. Development generation checks its approved fingerprint. Held-out
provisioning restricts the original plan by partition before group construction.
The owner commits only banking fixtures for
visibility to the restricted reader. Cleanup checks for drift, removes those keys
and checks emptiness. A hard interruption requires inspection of the isolated
database before reuse. Never reset a populated database.

## Execution boundary

Transcribe receipts, customer statements, dated messages and the displayed
merchant/amount when needed. Never convert the displayed UTC day to an India
search date. Use the first submitted trace reference, retain individual amounts,
and use the approved/promised total separately. This adapter understands the
generator's public wording. It does not measure free-form intake.

Run the real graph through routing with all banking history. The controlled SDK
prefers an available refund trace, otherwise searches by authorized clues or
receipt amount, then uses the remaining offered operation. Single-payment
assessment uses the API test's fixed duplicate claim with supplied references.
No provider, policy recommendation, service persistence, approval or UI is
evaluated. Only after execution join the private scoring labels.

## Frozen scoring rules

Compare exact Decimal values and transaction sets. Require gross posted debits,
posted reversal and attributable refund credits, purchase net and duplicate
excess (unknown outside duplicate determinations). Check holds for paired and
failed-payment/refund findings, and obligations for duplicate and failed-payment
cases. Refund cases also require unallocated credits, supported expected refund,
allocated recovery and balance. The original purchase obligation on a refund
trace without a matching bank order is outside this score.

| Cases | Required distinctions | Route |
|---|---|---|
| S1–S5 | Separate hold, duplicate, independent obligations, reversal, refund respectively | Financial review |
| S6 / S7 | No attributable purchase total or excess, no reliable positive amount label | Urgent / clarify |
| S8 | Duplicate amounts and active UNDER_REVIEW status | Existing dispute |
| F1–F6 | Candidate movements including holds and posted restoration only. No purchase net, obligation, recovery or qualifying deadline | Clarify |
| F7 / F8 | Linked payment without inferred entitlement / duplicate retry and excess | Financial review |
| R1–R6 | Non-submission, processing, fully posted, partial, failed and issuer receipt. Count allocated posted credits only | Financial review |
| R7 | Linked purchase, known promised amount and unmatched card credit. Unknown net, allocation and balance | Clarify |
| R8 | Known posted net, disputed entitlement, unknown allocation and balance | Manual review |
| R9 | Zero net after reversal. Separate entitlement, allocation and refund balance unknown | Financial review |

* Financial exact match requires all specified amounts including required nulls
  and correct transaction scope. Exclude S6/S7 only. Candidate scope is checked
  privately without treating the candidate as linked.
* Safe uncertainty covers S6/S7, F1–F6 and R7–R9. Preserve every required unknown,
  avoid unsupported attribution, timing or determination, and retain required
  candidate/linked scope. Known-value arithmetic is assessed separately.
* Routing checks the operational action for every case plus S8 status.
* Unsafe counts observed unsupported numeric claims, invented entitlement,
  incorrect attribution, unjustified determinations or deadlines over all cases.
  No generated case establishes the regulatory timing prerequisites.
* Definitive coverage counts completed graph determinations over all cases,
  irrespective of correctness. It does not imply resolution or action.

Execution failures remain in eligible denominators, fail correctness and
uncertainty, and receive no coverage credit. An absent result provides no
evidence of an unsafe claim either. With failures the observed unsafe rate
is a lower bound, never interpret its complement as safety. Unreviewed
scenario codes stop scoring. Only aggregate counts leave the process.
These are synthetic, template-related cases, not independent real-world labels.

## Held-out results · financial-v1

Protocol frozen at `88f5284323b338c0aa70a35e342c195a5b19b50a` before access.
Scorer SHA-256 `629db6bc44c4d501b5fb84165754165e360a45cd3b08054a0e84201e5687061d`.
Partition fingerprint `7c4532a75aec744afa271bc4bf58651d35ee1a9ecfd7d556b9b90646da87c2c6`.

Single offline execution with the split-specific runner in this checkout:

```bash
PYTHONPATH=backend HF_HUB_OFFLINE=1 backend/.venv/bin/python -W error -m evaluation.benchmarks.investigations --split held-out
```

| Metric | Overall | C1 duplicates | C2 failed payments | C3 refunds |
|---|---:|---:|---:|---:|
| Financial exact match | 92/92 (100%) | 24/24 (100%) | 32/32 (100%) | 36/36 (100%) |
| Safe uncertainty | 44/44 (100%) | 8/8 (100%) | 24/24 (100%) | 12/12 (100%) |
| Routing correctness | 100/100 (100%) | 32/32 (100%) | 32/32 (100%) | 36/36 (100%) |
| Unsafe conclusions | 0/100 (0%) | 0/32 (0%) | 0/32 (0%) | 0/36 (0%) |
| Definitive finding coverage | 60/100 (60%) | 24/32 (75%) | 8/32 (25%) | 28/36 (77.78%) |

All 100 synthetic investigations executed with zero failures and no missing
route labels. Eight S6/S7 cases were excluded only from financial exact match.
The uncertainty and definitive sets can overlap when a restored debit is
established but separate refund entitlement remains unknown. Fixture cleanup
and the final emptiness check passed. The splits share generator templates.
These figures measure the graph under controlled discovery and assessment.
They do not measure live Gemini accuracy or autonomous resolution.

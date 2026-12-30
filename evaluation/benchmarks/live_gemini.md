# Limited live Gemini verification · 2026-12-30

Checkout `6ae2010`, unchanged application from financial-v1, configured
`gemini-3.5-flash-lite`. Six preselected development submissions, each run once.
These observations describe this smoke sample only.

## Preselection

Use the [financial-v1 projection and expectations](financial.md) with seed 42,
`development_only=True` and the approved development fingerprint. The runner's
ordered PLAN takes the first generated submission per definition except the
second partial refund (missing bank order). Only projected public submissions
enter the graph. Compare the returned evidence to private expectations locally.

Accept an authorized receipt search for duplicate claims and scoped purchase
search for failed payments. Either purchase search or reference trace is useful
for refunds. If asked after an unresolved result, use the remaining lead.
A valid but premature stop would be inappropriate. Count only model choices,
excluding automatic checks. Expected routes appear first below.

## Observations

| Family and opportunity | First choice | Gemini follow-up | Valid / appropriate | Expected → actual | Logical / HTTP | Bank reads | Seconds | Failure or fallback |
|---|---|---|---|---|---:|---:|---:|---|
| Refund, unmatched credit | Trace | Search purchase | Yes / yes, both | Clarify → clarify | 2 / 2 | 4 | 8.84 | Missing trace, credit unallocated |
| Duplicate, excess debit | Receipt search | — | Yes / yes | Financial review → financial review | 3 / 4 | 3 | 50.69 | Assessment HTTP 503, retry succeeded |
| Failed payment, uncertain confirmation | Purchase search | — | Yes / yes | Clarify → clarify | 1 / 1 | 3 | 0.90 | Missing merchant and order confirmation |
| Refund, partial credits | Trace | — | Yes / yes | Financial review → financial review | 2 / 2 | 3 | 2.70 | Exact link, no further discovery needed |
| Failed payment, fulfilment issue | Purchase search | — | Yes / yes | Financial review → financial review | 2 / 2 | 3 | 31.90 | Recommendation provider failure, deterministic fallback |
| Duplicate, active dispute | Receipt search | — | Yes / yes | Existing dispute → existing dispute | 3 / 3 | 3 | 25.51 | None |

Gemini made 6/6 appropriate initial choices and took the sole adaptive
opportunity after an inconclusive trace. Only the two refunds offered both
operations. Both receipt searches were canonical. The application checked
payment evidence and disputes in each case (19 banking operations including
discovery), determined amounts and routed 6/6 as expected. All six passed
the scoped financial checks and both clarification cases preserved uncertainty.

The application used local policy retrieval and withheld model recommendations
on both incomplete cases. Gemini supplied both duplicate assessments and
three of four requested recommendation selections. One recommendation attempt
returned no HTTP status after 30.16 s. The precise cause is unknown. The route
remained intact. Latency covers graph and policy work including retries and
cold starts, excluding setup. Across 13 logical requests, 14/18 physical
attempts included 12 HTTP 200s, one 503 and one transport failure. No 429.
Reported tokens for the 12 successes totaled 7,808 (6,834 input, 974 output).
Usage for the two failures is unknown.

## Reproduction for a separately authorized run

From the repository root use the locked backend environment, configured key,
populated local development database with restricted reader, ingested policy
corpus and local encoder as described in the README. This consumes live quota.

```bash
PYTHONPATH=backend HF_HUB_OFFLINE=1 HF_HUB_DISABLE_PROGRESS_BARS=1 backend/.venv/bin/python -m evaluation.benchmarks.live_gemini --live
```

Run standalone. The smoke engine enforces read-only transactions. The runner
mirrors the service's graph and recommendation branch without persistence.
It checks both application admission and the pinned synchronous HTTP client
before dispatch across all stages. A 429 blocks further attempts. Mock transport
checks verified refusal after a 503 at attempt 18 and after a 429.

The runner also stops on a final transport failure. In this run it stopped
after row five. Only the untouched final row ran in a fresh process with
`PLAN = PLAN[5:]` and the meter initialized with the preceding 11 HTTP
statuses including the failed attempt. Never restart the full command to
resume a partial sample. No investigation was repeated.

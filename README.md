# DisputeIQ

DisputeIQ is a simulated tool for issuing-bank employees investigating domestic Indian Visa debit card purchases at points of sale and online.

**M6 employee workflow under review.** One workspace covers duplicate deductions, failed purchases and missing or partial refunds. Employees can review digital PDF evidence, supply clarification and reopen linked results. Only eligible duplicate registrations enter the separate approval workflow.

## What works today

| Component | Implemented and verified |
| --- | --- |
| Frontend | A responsive React and TypeScript workspace for customer selection, structured C1–C3 intake, reviewed evidence, clarification and linked results. M6 browser acceptance used the Vite proxy, FastAPI and isolated PostgreSQL with mocked Gemini and a fixture policy search. |
| Backend | FastAPI lists customers, runs and persists investigations, and reloads saved results. `GET /health` remains independent of database and provider configuration. |
| Database | SQLAlchemy and Psycopg 3 provide pooled PostgreSQL connections. Opt-in tests verify the development database, application role, pgvector and connection release. |
| Banking models | Ten SQLAlchemy mappings and an initial Alembic migration. PostgreSQL constraints, runtime permissions and a migration round-trip were verified on `disputeiq_test`. A separate investigation mapping and migration were verified on `disputeiq_test` at `bad661726a74`. |
| Synthetic data | Deterministic generation, validation and transactional development loading. Read-only verification matched 13,414 rows and all 400 development cases reconciled across 25 scenarios. |

## Run locally

Use Linux tools in WSL2 Ubuntu. The verified environment uses Python 3.12.3 with `venv` support, Node.js 24.21.0 and npm 11.19.0. Both services and the unit tests run without PostgreSQL, an `.env` file or provider credentials.

### Backend

From the repository root, create a virtual environment and start Uvicorn.

```bash
cd backend
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m pip check
python -W error -m pytest -q
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

In another WSL terminal, run `curl -i http://127.0.0.1:8000/health`. Expect HTTP 200 and `{"status":"ok"}`. Leave Uvicorn running to check both services together. Press Ctrl+C in the server terminal when finished.

### Frontend

In a second terminal at the repository root, install the locked dependencies and start Vite.

```bash
cd frontend
npm ci
npm run dev -- --host 127.0.0.1 --port 5173 --strictPort
```

Open [DisputeIQ](http://127.0.0.1:5173). Vite proxies `/api` to the loopback backend on port 8000 and strips that prefix. To use another local backend, set `DISPUTEIQ_API_TARGET` in the frontend shell before starting Vite. A production host must provide equivalent routing. Keep credentials on the server. Press Ctrl+C to stop Vite.

Search **Select customer** by part of a name or a full customer UUID. Search covers all eligible customers. Check the UUID for namesakes and explicitly select a row. Clearing the search restores the first page. Choosing a different customer clears the previous draft. Enter the complaint and leave payment recognition unspecified unless the customer supplied it. Add up to two receipts if available. Use INR and India time at or before 10 January 2026, 6:00 PM IST. For two orders the investigation supports the same merchant and amount with distinct references. Missing evidence can lead to clarification.

**Run investigation creates a saved record and can call Gemini.** Open investigation accepts a UUID. A saved link uses `/#/investigations/<uuid>`. Reopening or refreshing reads the saved status. If submission is uncertain, check the returned ID before considering a new submission. A completed execution can leave a complaint unresolved.

Select an assessment reference to inspect its banking evidence. Expand policy references for guidance paraphrases and source details. Earlier investigations may lack routing or policy guidance. Expand Complaint context for the submitted information. Banking evidence expands where there are linked events or assessment relationships. Employee recommendations do not execute actions.

From `frontend/`, run `npm run typecheck`, `npm run lint`, `npm run build` and `node --test tests/*.test.mjs` with Node 24. The Node tests mock fetch and require no database or provider credentials.

## Database setup for integration tests

Use a local PostgreSQL server with pgvector installed. The verified setup runs PostgreSQL 16.16 on `127.0.0.1:5432` with pgvector 0.6.0.

1. Have a database administrator provision the `disputeiq` database and a restricted login role named `disputeiq_app`. The role must be able to connect without superuser privileges.
2. Enable the `vector` extension in that database and allow the application role to use it. The development connectivity tests perform only reads.
3. Set `DATABASE_URL` in the ignored repository-root `.env` using SQLAlchemy's `postgresql+psycopg` driver. Use `.env.example` for the variable names. Keep the file owner-only (`chmod 600 .env` from the repository root) and leave provider keys blank.

An exported environment variable takes precedence over the file. The backend reads settings on the first call to `get_engine()` and reuses the engine within the process. Restart the process after changing connection settings.

### Check connectivity

From `backend/` with the virtual environment active, run this read-only check. Expect `1`, the installed vector extension version and a distance of `5.0`. The context manager returns the connection to the pool.

```bash
python - <<'PY'
from sqlalchemy import text

from app.db.session import get_engine

check = text("""
    SELECT 1, extversion, '[1,2,3]'::vector <-> '[4,6,3]'::vector
    FROM pg_extension WHERE extname = 'vector'
""")
try:
    with get_engine().connect() as connection:
        print(connection.execute(check).one())
except Exception:
    raise SystemExit("Check the database settings, server and vector extension.") from None
PY
```

## Database migrations

The backend lockfile includes Alembic. Revision `716314628ebb` defines ten banking tables. It grants `disputeiq_app` only `SELECT` on those tables. Its downgrade revokes that grant before dropping the tables. PostgreSQL extension management stays with the administrator.

Revision `bad661726a74` adds only `investigations`. The runtime role can read rows, insert the ID, customer, employee, snapshot and complaint, and update only execution status, completion time, financial summaries, outcome and failure code. Omit all other fields on insert. PostgreSQL sets the creation time and initial running status. No banking grants change.

From the repository root, inspect the revisions and render both directions without a database or credentials. Keep `--sql` on every upgrade and downgrade command in this block to prevent execution.

```bash
cd backend
source .venv/bin/activate
python -m alembic history
python -m alembic heads
python -m alembic upgrade head --sql
python -m alembic downgrade head:716314628ebb --sql
python -m alembic downgrade 716314628ebb:base --sql
```

For online schema comparison, have an administrator provision a separate `disputeiq_migrator` login with `CONNECT` on `disputeiq` and `USAGE` and `CREATE` on the `public` schema. Use `public` as its current schema. This role will own migration-managed objects. Keep the runtime role separate and restricted.

Set `MIGRATION_DATABASE_URL=` in the ignored repository-root `.env.migrations` file (mode `600`). Supply the migrator's SQLAlchemy URL using the `postgresql+psycopg` driver and percent-encode special characters in credentials. An exported `MIGRATION_DATABASE_URL` takes precedence. Alembic never falls back to the application's `DATABASE_URL`.

The initial revision already exists. For a **future model change**, use an isolated development database at the existing migration head. From `backend/` with the virtual environment active, generate a candidate revision with a descriptive message.

```bash
PGOPTIONS='-c default_transaction_read_only=on' python -m alembic revision --autogenerate -m "describe the schema change"
```

Review both directions and the offline SQL before applying any revision. Autogeneration filters out tables absent from the model metadata. Review renames and removals manually, and add explicit table grants and matching revocations where required.

### Isolated banking tests

Have the administrator provision an empty `disputeiq_test` database on the same local PostgreSQL 16 server with pgvector enabled (verified with 0.6.0). Both logins need `CONNECT` on the test database and `USAGE` on its `public` schema. Give `CREATE` on that schema only to the migrator among these two roles. Keep the application role separate from the migrator, with no database or schema creation privileges, ownership or inherited write access.

Use the two existing settings above with database name `disputeiq`, explicit host `127.0.0.1`, port `5432` and no URL query parameters. Test mode changes only the parsed database name to `disputeiq_test`. It checks the connected database, login, effective role, schema and server address before use. No separate test passwords are needed.

First confirm the test database has no unrelated tables or data. From `backend/` with the virtual environment active, run the following commands. **Keep `-x target=test` on every test migration command.** Omitting it selects development for upgrades.

```bash
python -m alembic -x target=test upgrade head
python -m alembic -x target=test current
python -m alembic -x target=test check
python -W error -m pytest -q -m banking
```

Expect `b62caf1106b2 (head)`. The tests require empty business and checkpoint data tables (checkpoint_migrations contains the adapter versions) and exclusive use of the test database. Most fixtures roll back. To exercise a real runtime insert across two separate logins, the ORM permission test commits one synthetic customer with a fresh UUID, rolls back the investigation rows and removes only its own customer in cleanup. The API acceptance tests also commit a development-only fixture and investigations across real connections and remove their fixture records on exit. Inspect the test database if the process is interrupted. Pytest never runs migrations.

For a separate **destructive round-trip** on the empty, dedicated test database only, stop other test runs and verify the schema and data first. The online CLI downgrade locks and checks every application table at the installed revision for rows. Use `python -m alembic -x target=test downgrade 7be19f04c2ad` to roll back the approval function and checkpoint storage. At base, check that only the empty Alembic tracking table remains and pgvector is still installed before reapplying.

```bash
python -m alembic -x target=test downgrade base
python -m alembic -x target=test current
# Inspect the test database at base before continuing.
python -m alembic -x target=test upgrade head
python -W error -m pytest -q -m banking
```

## M5.1 internal registration foundations

Revision `7be19f04c2ad` adds operational records separate from the synthetic banking snapshot. The internal proposal function accepts a database connection and an investigation UUID. It requires a validated completed V4 or V5 duplicate result, explicit recognition, one evidenced purchase with two posted debits, a full uncorrected duplicate amount, financial review routing, validated policy selection and clear dispute history. It rechecks the customer’s banking evidence at the approved cutoff and checks registrations without a cutoff. A fallback recommendation preserves the investigation finding but cannot create a proposal.

The caller owns the transaction. Identical pending requests return the existing proposal. Changed evidence requires invalidation and a new proposal identity. The runtime role can insert pending proposals and their audit events. M5.2 restricts decision, status and registration writes to a scoped PostgreSQL function. No money moves.

After the isolated migration above, run the following from `backend/` to exercise the offline rules and rollback-only operational fixtures. The integration fixtures use mocked providers and commit temporary investigation and banking rows in `disputeiq_test` with cleanup.

```bash
python -W error -m pytest -q tests/unit/test_registration.py
python -W error -m pytest -q -m banking tests/integration/test_action_proposals.py
```

## M5.2 durable approval workflow

Install the pinned backend requirements. Use the existing application URL and separate migrator credentials. No additional service or checkpoint URL is needed. With the isolated database configured as above, run from `backend/` in the activated environment.

```bash
python -m alembic -x target=test upgrade head
python -m alembic -x target=test check
HF_HUB_OFFLINE=1 python -W error -m pytest -q -m banking tests/integration/test_approval.py
```

Revision `af52c7ea1012` initializes the four PostgreSQL tables for `langgraph-checkpoint-postgres==3.3.1` in public, separately from business tables. The migration applies the adapter setup through version 9 with transactional indexes. Review future adapter migrations before upgrading the pin. Keep setup out of runtime startup. The runtime can read and write graph progress and invoke the bounded transition function. It cannot migrate, directly edit decisions or registrations, write payment claims or change banking data. The test downgrade guard refuses populated business or checkpoint data. Development migration is a separate operator step.

A completed financial POST commits before eligibility evaluation. An eligible result returns a pending `action` containing its UUID, investigation ID, version, kind, status, exact INR amount, creation time, nullable decision and nullable receipt. A receipt contains a registration reference and timestamp. Registration keeps the complaint unresolved and never moves funds. The frozen dispute evidence stays unchanged. An overlapping operational registration prevents another registration.

Each proposal has its own thread, `registration:{action UUID}:{version}`. The separate graph interrupts with only the proposal UUID and version as application state. The request releases all connections before employee deliberation. A decision commits first. Resume wakes the graph to inspect the authoritative decision and revalidate the exact proposal under lock. A second business transaction commits the receipt, all payment claims, status and audit together. Checkpoint progress cannot grant permission. Recovery does not run the financial graph or call models or retrieval.

**Recovery.** If `approval_unavailable` is true, the financial result remains saved. After a lost response, read the investigation and timeline first. Use the run endpoint to initialize missing approval work, restore the interrupt or finish an approved action. Saved reads never create actions or drive checkpoints. A pending action still requires an explicit employee decision. Repeat the same decision only with the same action ID and version. A conflicting decision or stale version returns 409, an inaccessible record 404, invalid input 422 and temporary unavailability 503. A terminal action cannot be replaced through run. An invalidated or failed action requires manual review. Never repeat the financial POST for approval recovery.

### M5.3 employee dashboard

For a pending proposal, review the debit evidence, exact disputed amount and proposal version in **Employee action** beneath Recommended next step. Approve registration or reject, then confirm. The dashboard reads the latest case before sending the decision. A changed proposal requires a new review. Registration records a simulated internal dispute only. It does not reimburse the customer, settle the payment or resolve the complaint.

Open **Action history** for the saved timeline in IST. After an uncertain acknowledgement the dashboard reads the saved case once. If that read fails, use **Check saved action** before continuing. **Resume registration** advances a recorded approval. **Recover action** is shown for reported initialization problems. Opening a saved case or refreshing the page only reads state. If the initialization warning has disappeared, use **Check for proposal** on a financial review with validated guidance and no saved proposal. This explicitly calls the recovery endpoint, which rechecks eligibility and may finish an already approved registration. A case without a proposal does not establish why registration was withheld. Historical banking evidence does not include later operational registrations.

**Development initialization after separate authorization.** Back up the database, verify the local development target and restricted roles and use the existing ignored configuration. From `backend/` with the project virtual environment active, install the locked requirements and run the following commands once for the development upgrade.

```bash
python -m pip install -r requirements.txt
python -m alembic current
python -m alembic upgrade head
python -m alembic current
python -m alembic check
```

Expect `b62caf1106b2`. This revision extends the existing proposal trigger to eligible V5 duplicates after checkpoint setup at `af52c7ea1012`. No separate saver setup or additional runtime permissions are required. Keep the development server stopped until migration completes. These commands target development. Use the explicit `-x target=test` commands above for isolated testing.

## Synthetic banking data

The ten tables model domestic INR purchases on synthetic Visa debit cards. Each transaction represents one payment attempt. The schema preserves repeated processing and separate corrective postings.

| Tables | What they record |
| --- | --- |
| `customers`, `cards`, `merchants` | Synthetic identities, masked card suffixes and a shared merchant catalog |
| `transactions`, `authorizations`, `clearing_records` | Attempts, authorization holds and capture evidence |
| `ledger_entries`, `reversals`, `refunds` | Actual postings, hold releases, debit corrections and merchant refunds |
| `disputes` | Existing formal disputes linked to payment attempts |

Count each posting once by entry ID. Holds stay separate from debits. Follow refund credits through the refund record. An unmatched card credit leaves purchase attribution unknown. Partial refund calculations use the verified entitlement. The 24-hour recovery and 12-hour refund processing windows are synthetic test inputs only.

### Generate and validate 500 primary cases

From the repository root, run the offline validator using the backend environment. It builds the dataset in memory, checks each case, prints aggregate counts and resource measurements, and exits without writing files or opening a database connection.

```bash
PYTHONPATH=backend backend/.venv/bin/python -W error -m scripts.generation.validate \
    --seed 42 --reference-time 2026-01-10T12:30:00+00:00 \
    --cases-per-scenario 20 --history-min 3 --history-max 10
```

| Complaint family | Scenarios | Development | Held out | Total |
| --- | ---: | ---: | ---: | ---: |
| Duplicate deductions | 8 | 128 | 32 | 160 |
| Failed payments | 8 | 128 | 32 | 160 |
| Missing or partial refunds | 9 | 144 | 36 | 180 |
| **Total** | **25** | **400** | **100** | **500** |

Each scenario contributes 16 development and four held-out cases. The full dataset contains 16,860 banking records. Development includes 488 primary payment attempts and 2,563 background purchases. Only merchants are shared across partitions. Keep related variations in the same partition and reserve held-out answers for evaluation. A further 100 supporting and safety cases are planned.

The validator checks financial totals, timestamps, references and case isolation. Limited names, merchants, wording, evidence formats, timing and five-paise refund purchase increments can provide shortcuts. Both partitions come from the same simulator. They cannot establish real-world performance.

After completing the isolated database setup above, use this separate optional command to verify all 500 cases in one rollback-only savepoint. The regular integration test uses two cases per scenario. Both require empty test tables and verify that they are empty again after rollback.

```bash
DISPUTEIQ_TEST_CASES_PER_SCENARIO=20 backend/.venv/bin/python -W error -m pytest \
    -q -m banking backend/tests/integration/test_scaled_dataset.py
```

### Populate and verify local development banking data

Use the locked Python 3.12 environment and the local database settings above. Both URLs must specify `127.0.0.1:5432`, database `disputeiq` and no query parameters. The loader requires the ten banking tables in `public`. Development may use `716314628ebb` without investigations or `bad661726a74` with investigations. Revision `e493a27b19df` includes policy storage. Test provisioning requires `b62caf1106b2`. Investigation, policy and operational action rows are excluded from banking comparisons and writes. On a freshly provisioned empty development database, first run `python -m alembic upgrade head` from `backend/` with its environment active. This applies the schema permanently. Test migrations use the separate test selector described above.

From the repository root, run the read-only checks below. On a populated baseline both should report an exact match. On an empty database the preflight reports ten empty tables and verification fails until provisioned.

```bash
# Read-only preflight as disputeiq_migrator
PYTHONPATH=backend backend/.venv/bin/python -W error -m scripts.generation.load

# Separate read-only comparison as disputeiq_app
PYTHONPATH=backend backend/.venv/bin/python -W error -m scripts.generation.load --verify
```

**One-time population.** Only after checking the empty development database, run the following command to commit the development partition. Then rerun `--verify`.

```bash
PYTHONPATH=backend backend/.venv/bin/python -W error -m scripts.generation.load --apply
```

The migrator uses `MIGRATION_DATABASE_URL` and owns the tables. The verifier uses `DATABASE_URL` and needs only runtime read access. It compares every mapped value and checks ledger and hold totals. Only the migrator checks the Alembic version because the runtime role has no version-table access.

The loader validates the full 500-case baseline from the generation command above and pins its fingerprint. It persists only development banking rows. The loader takes nonblocking table locks before checking for existing rows in apply mode. It inserts into completely empty tables in one transaction. An exact match skips insertion. Partial or conflicting data, a busy writer or baseline drift stops the load. Inspect discrepancies before retrying. There is no reset or overwrite mode.

To reconstruct associations offline, call `generate_dataset(seed=42, **OPTIONS)` with `OPTIONS` from `scripts.generation.load` and the same generator version. Check the fingerprint against `BASELINE`. For each development key in `data.private`, use `data.complaints[key].customer_id` to find the persisted customer. The same key retrieves external evidence on the complaint and optional `data.policies.get(key)`. Keep private answers, partition membership and target IDs outside runtime inputs. Never pass the complete dataset to a model or banking tool. Only mapped banking fields are inserted.

For the isolated loader tests, run `backend/.venv/bin/python -W error -m pytest -q -m banking backend/tests/integration/test_load.py` from the root. They require empty migrated test tables and roll back every fixture.

## Local policy corpus

Revision `e493a27b19df` adds policy documents, sections, citation locators and 384-dimensional child vectors. The database administrator must already have enabled pgvector. The runtime role gets SELECT only. The ingestion command uses the migrator role and one local transaction. Each source ID and version is immutable through this importer. A rerun verifies existing rows and fails on drift.

Use the locked Linux x86-64 Python 3.12 environment. Place the two independently approved private PDFs under `data/policies/rbi/` at the paths specified in `backend/app/retrieval/corpus.py`. Keep the approved simulated SOP in `data/policies/internal/`. Run from the repository root.

```bash
PYTHONPATH=backend backend/.venv/bin/python -m scripts.ingestion.policies --validate
```

Validation checks the closed manifest, file digests, source boundaries and citation locators offline. A missing or changed source stops the batch. Once per installation, explicitly provision the BGE CPU weights in ignored `models/`. Only this setup step needs model-host access.

```bash
HF_HUB_DISABLE_XET=1 HF_HUB_DOWNLOAD_TIMEOUT=120 PYTHONPATH=backend backend/.venv/bin/python -m scripts.ingestion.setup_model
PYTHONPATH=backend backend/.venv/bin/python -m scripts.ingestion.policies --encode
```

The second command checks local embeddings without database writes. After separate development migration and ingestion approval, `--apply` in place of `--encode` persists the corpus. Keep PDFs, extracted spans and database backups private. Offsets address the pinned extractor's page strings or the original Markdown. Consult the original for visual layout. Search text collapses whitespace and is unsuitable for verbatim quotation. RBI citations acknowledge the Reserve Bank of India. Attribution implies no endorsement. The DisputeIQ SOP is fictional.

## Local retrieval and frozen development evaluation

`backend/app/retrieval/search.py` exposes `Retriever(engine).search(Query(...), method)`. Supply verified purchase scope and timestamps through `Applicability`. Use the restricted runtime engine. Event rules require a dated event, while the procedure uses the review instant. The reviewed snapshot caps both. The commercial-bank provision additionally requires confirmed institution type. Retrieval returns candidate passages for review. Scores alone cannot establish answerability.

Methods are `metadata` (ascending stable parent ID), `bm25`, `dense` and `rrf`. Lexical and dense lists each admit ten children. Ties use ascending child ID. RRF adds reciprocal ranks with constant 60 per child. A parent's strongest child determines its position among up to five parents. Each result includes the complete normalized section, attribution, locator, source offsets and matched child ranks. Consult original spans for quotations.

The 40 independently reviewed questions in `evaluation/benchmarks/policy_reviewed.csv` are pinned by SHA-256. The full required and supporting IDs are space-separated. Readable labels use C for circular paragraphs, A for Annex General Instructions, Cards for the shared purchase rows, D for Chapter IV D and decimal numbers for SOP headings. Scope identifies the SOP preamble. Only required IDs count for recall. Unsupported questions are reported separately, including whether any candidates were returned.

With the approved development corpus installed and the pinned CPU model provisioned, run from the repository root using the read-only runtime role. The local JSON contains IDs, ranks, counts and timings. Keep results out of version control.

```bash
mkdir -p evaluation/results
PYTHONPATH=backend HF_HUB_OFFLINE=1 backend/.venv/bin/python -W error -m evaluation.benchmarks.policy > evaluation/results/policy_m42_rerun.json
```

The harness verifies the reviewed digest before ranking. Each method runs in a fresh process. First load includes local encoder initialization where applicable and the first search. Three full passes after warm-up supply median and nearest-rank P95 latency over all 40 questions. Only the 34 answerable questions enter macro parent Recall@1/3/5, MRR@5 and complete required coverage@5. Multi-section and mixed-authority subsets have six and three questions respectively. Full and returned context estimates count BGE WordPieces for normalized sections with attribution and locators. Generation budgets and answer quality remain untested.

In the original untuned development run, the top five parents contained every required provision for 8/34 questions with metadata, 30/34 with BM25, 30/34 with dense retrieval and 31/34 with RRF. On the six multi-section questions, the corresponding counts were 1, 4, 2 and 3. All four methods returned candidates for five of the six unsupported questions. This small benchmark measures retrieval coverage only. It does not establish reliable abstention or a general advantage for hybrid retrieval.

## Investigation API

Use only the local synthetic environment. A fixed simulated employee can access the development customers at the approved banking cutoff of 2026-01-10 12:30 UTC. There is no employee login. Keep the server on loopback.

| Request | Behavior |
| --- | --- |
| `GET /customers?limit=25&offset=0` | Optional `search` matches a case-insensitive name substring or an exact UUID before pagination. Blank search returns all eligible customers in stable name and ID order. Limit is 1–100 and offset is 0–10000. |
| `POST /investigations` | Accepts only `customer_id` and `complaint`. Commits a running row, executes the graph once and saves the terminal state. |
| `GET /investigations/{id}` | Reads the saved employee-scoped view without running the graph. |
| `POST /evidence/pdf` | Send a raw `application/pdf` body for local preview. No customer ID, database or model call. |
| `POST /investigations/{id}/clarifications` | Add structured evidence to an authorized pending question. Produces a linked investigation with its own ID. |
| `POST /actions/{id}/decision` | Send only `{"decision":"approved","version":1}` or `{"decision":"rejected","version":1}` using the displayed version. Returns the saved action and any receipt. |
| `POST /investigations/{id}/run` | No body. Recovers approval work and returns the current action or null if ineligible. |
| `GET /investigations/{id}/timeline` | Returns ordered action events with action ID, version, event and creation time. |

A normal POST **writes to the configured database and can call Gemini** when a key is configured. Use the restricted runtime login at revision `b62caf1106b2` for V4 and V5 approval support. Each initial investigation POST creates a new case. Read the returned `Location` to check state instead of repeating a submission. A 201 response can include a controlled fallback or an indeterminate finding. Execution completion leaves the complaint unresolved. Monetary strings preserve exact INR amounts and JSON null means unknown.

The complaint accepts an optional `payment_recognition` value of `recognized`, `unrecognized` or `unsure`. New completed investigations include `routing.action`, an employee instruction and the statuses of relevant disputes. Historical V1 and V2 investigations return `routing: null`. Financial balances remain in `result`.

POST and GET return the same read-only `context` projection from the saved row, including for running and failed cases. It contains `customer_id`, `complaint_text`, nullable `payment_recognition` and `receipts[]` with `merchant_name`, `order_reference`, `issued_at`, `amount` and `currency`. These are submitted details. No customer name was snapshotted. Common credential patterns and card-like numbers are masked for display. Use synthetic inputs only and never submit secrets.

Banking `citations[].events[]` expose `kind`, `amount`, `occurred_at`, nullable `status`, `merchant_name` and `order_reference` from saved citation sources. Debit, reversal and refund events use posting time. Paired snapshots can also include authorization request and release initiation times on the hold citation, with statuses as of the cutoff. Single-payment postings lack banking merchant and order metadata. The same posting may support both its category and the balance. Do not total events across citations. An empty list means there are no projected details for that citation. GET does not consult current banking records.

Invalid requests return 422 and missing or inaccessible records return 404. A persisted execution failure returns 500 with a case ID and controlled failure code. Storage failures return 503. If an ID is available, check it with GET. An interrupted write can leave a running case that needs manual review.

### M6.2 structured payment and refund review

To investigate a lead without a normal receipt, supply structured clues in the existing complaint. For example, a synthetic complaint object could contain

```json
{
  "text": "Checkout failed and the shop later sent a refund notice.",
  "clues": {"merchant_name": "Example Shop", "amount": "250.00", "purchase_date": "2026-01-08",
            "order_reference": "demo-order", "refund_reference": "demo-advice-1", "promised_amount": "100.00"},
  "observations": [{"source": "merchant", "kind": "refund_approved",
                    "order_reference": "demo-order", "currency": "INR",
                    "observed_at": "2026-01-09T10:00:00+05:30", "amount": "100.00"}]
}
```

Receipts and clues can coexist. Search requires a receipt, an order reference or a full merchant name and amount. Dates narrow candidates by India calendar day. A submitted refund reference enables tracing. A merchant and amount match alone leaves purchase identity unresolved. A dated merchant or processor observation can supply a matching order reference after a unique scoped search. Enter `purchase_date` as the India calendar date (`YYYY-MM-DD`). The example illustrates the request shape and uses fictitious references.

V5 separates the planner's optional `interpretation`, the saved `discovery` summary, the safe `evidence` timeline and the deterministic `result`. For payment and refund reviews, `financial` includes candidate or linked status, gross debit, hold, posted corrections, allocation, timing and missing information. A submitted merchant decision tied to the purchase can support comparison with actual credits. Its provenance is reported by the submitter. The service cannot authenticate documents or establish legal entitlement. Promises, processing states and unallocated credits never count as posted recovery for a purchase.

For qualifying domestic failed purchases, the timing check requires a posted debit, affirmative channel-specific evidence and a processor record of non-customer failure. The transaction calendar date in India starts T+5. Missing confirmation history leaves the clock unresolved. Merchant refunds have no assumed deadline. A late customer posting alone cannot establish the issuer receipt date.

Use `routing` and `policy` for next steps. Urgent handling takes precedence. Only eligible duplicate findings can enter M5, including verified retries. Missing identity or incomplete searches can still produce an unresolved `discovery_v1` response. GET reads saved outcomes including historical V1–V4 without replay. The separate `submitted` projection shows submitted observations and reviewed document provenance.

Run the development-case checks from the repository root with the isolated test database above. This uses synthetic development fixtures, mocked Gemini and simulated policy candidates.

```bash
HF_HUB_OFFLINE=1 DISPUTEIQ_COMPARE_C1=0 DISPUTEIQ_TEST_CASES_PER_SCENARIO=2 \
  backend/.venv/bin/python -W error -m pytest -q -m banking \
  backend/tests/integration/test_investigation_api.py -k test_financial_development
```

### M6.3 employee workflow

Choose a synthetic customer and enter the complaint. Use **Payment & refund details** for leads and **Add observation** for dated evidence. Record unknown merchant confirmation separately from affirmative non-receipt. Use the India calendar day and IST times through 10 January 2026 at 18:00. A UTC transaction can fall on the following India date. No complaint category is required.

**Review PDF** accepts text-based digital evidence up to 2 MiB and five pages. Use one labelled field per line, for example:

```text
Merchant: Demo Books
Order reference: SHOP-283
Refund amount: INR 200.15
Refund reference: DEMO-REF-2
Status: Refund approved
Observed at: 2026-01-09T07:00:00Z
```

Receipts use `Amount` and `Issued at`. Include a timezone (Z, numeric offset or IST) on timestamps. Check the selected page and correct the proposed fields before confirming. The Linux backend uses the locked pypdf dependency in a time- and memory-limited local process. It discards the raw upload. The employee-submitted SHA-256, page and reviewed values are retained with the observation or receipt. These references do not authenticate a document. For scans, encrypted files or unsupported layouts, enter independently checked details manually or refer to operations. Never submit real credentials or card data.

**Add clarification** accepts only new `clues`, `observations`, `receipts` and/or explicit `payment_recognition`. The server retains the original complaint, customer, employee and snapshot. Previously submitted evidence remains accessible in the parent. A corrected unmatched refund reference can replace the active search lead. A second unmatched trace or a purchase without a bank order may need operations review. A bank-side reference alone does not prove that an unallocated credit belongs to the purchase.

Each step permits one successor. Identical resubmissions return the same investigation without running the graph again. Conflicting or stale submissions return HTTP 409. Follow the saved links or refresh the parent after an uncertain response. Approval history stays with the original investigation. Clarification never approves or executes a prior proposal. M6.3 uses the existing JSONB columns at the M6.2 head and adds no migration.

**Interrupted clarification.** Read the original investigation and follow `continuation_id`. If no child is visible after an uncertain response, resubmit only the identical additional evidence against the same parent. A concurrent request can return a running child. Refresh its saved ID. If it remains running or failed, refer both IDs to operations for manual review. The successor slot stays reserved. There is no automated restart, replacement or financial execution through clarification. The `/run` endpoint recovers M5 approval work only.

### Opt-in browser acceptance

Use the empty, migrated `disputeiq_test` database exclusively, the existing frontend installation, Node 24, locally installed Playwright and its Chromium browser. The example below uses the local Playwright CLI installation. If Playwright is already resolvable by Node, omit `NODE_PATH`. Set `CHROMIUM_PATH` to the installed headless shell if the browser revision differs. From the repository root run

```bash
NODE_PATH="$(npm root -g)/@playwright/cli/node_modules" PYTHONPATH=backend/tests/unit \
  HF_HUB_OFFLINE=1 DISPUTEIQ_COMPARE_C1=0 backend/.venv/bin/python -W error -m pytest \
  -q -m banking backend/tests/integration/browser_acceptance.py
```

Pytest starts loopback FastAPI and Vite with the guarded test engine, mock provider and synthetic policy candidates. It exercises one development example per scenario, checks routing, and includes registration, mobile layout and a separate reviewed-PDF continuation. The test fixture removes only its own rows and checks for empty application tables. After an interruption inspect the isolated database before another run. No screenshots are written. This is a representative UI check. Financial assertions and recovery tests also run separately in the backend suite.

### Policy guidance

V4 and V5 responses include `policy` with the verified or provisional finding, employee instruction, missing evidence, limitations, source, failure state and citations. Each citation includes a local guidance summary, authority, version, locator, stable section ID and source SHA-256. Guidance summaries are paraphrases. V1–V3 return `policy: null`. GET uses the stored decision and requires no encoder, policy lookup or Gemini call.

For verified payments the service constructs a query from controlled findings and checks the event and review dates. It combines hybrid candidates with mandatory provisions, restricting passage text to simulated procedures and using reviewed summaries for applicable regulatory timing provisions. One additional structured Gemini call can prioritize supported reasons and select optional references. Server code controls financial values and actions. The policy request has a 512-output-token cap and no retries. A denial bypasses model calls and search for policy passages. Pinned intake safeguards remain available without a verified event. Missing evidence and failures preserve the financial findings and routing. No filing, regulatory award or other sensitive action is executed.

For the opt-in comparison, provision the local CPU model, approved development policies and an empty migrated test database. The following uses mocked Gemini and reads the development corpus through the restricted role. All API writes use isolated test fixtures.

```bash
DISPUTEIQ_COMPARE_C1=1 HF_HUB_OFFLINE=1 backend/.venv/bin/python -W error -m pytest -q -s -m banking \
  backend/tests/integration/test_investigation_api.py -k 'duplicate_development or development_routing'
```

The run writes local measurements and six private synthetic smoke inputs under ignored `evaluation/results/`. Keep them local. The comparison uses a separate C1 checklist and excludes cases without trusted payment context from the ranking denominator. Repeated fixture shapes limit generalization. A successful mock cannot verify real model quality.

Of the 128 C1 cases, 96 had trusted payment context across six normalized questions. Hybrid retrieval alone covered every required provision in 16/96 cases. Both mandatory-only evidence and hybrid retrieval with mandatory provisions covered 96/96. Incremental semantic benefit remains unproven.

The V4 reader checks the original evidence, applicability, source identities, model selection and rendering against a frozen contract. The model orders reasons by returning the exact route, finding alias `F1` and unique citation aliases. The request restricts these choices to the current case. The application checks mandatory coverage independently and rejects unsupported choices. The CLI reports fixed rejection categories, known field names and counts. Rejected model text stays out of reports and saved outcomes.

From the repository root, run the six pinned cases with mocked SDK transport, a dummy credential, read-only development access and the pinned local model.

```bash
PYTHONPATH=backend HF_HUB_OFFLINE=1 GEMINI_API_KEY=offline-dummy backend/.venv/bin/python -W error -m scripts.policy_smoke --offline-sdk
```

Add `--duplicate` for the confirmed duplicate or `--policy-only` to mock planning and assessment, check the scoped banking findings and exercise just the policy request. With neither mode nor scope specified, the CLI only checks inputs and configuration.

Only after separate authorization, use the configured credential and default Gemini model, omit the dummy override and replace `--offline-sdk` with `--live`. The physical ceilings are one request with `--policy-only`, three with `--duplicate` and eleven for all six cases. Retries are disabled and unexpected results stop the run.

### Offline example with the approved development receipt

Follow the isolated database setup above. From the repository root, with exclusive access to an empty migrated `disputeiq_test`, run

```bash
backend/.venv/bin/python -W error -m pytest -q -m banking \
  backend/tests/integration/test_investigation_api.py::test_offline_development_case
```

This executable example uses FastAPI TestClient, mocked Gemini, and the development-only Copper Kite Cafe fixture. It exercises customer selection, POST and GET with real PostgreSQL commits and cleanup. No Uvicorn process or provider key is needed. The request inside the test uses the approved synthetic complaint and receipt.

```python
response = client.post("/investigations", json={
    "customer_id": str(case.context.customer_id),
    "complaint": case.complaint.model_dump(mode="json"),
})
assert response.status_code == 201
saved = client.get(response.headers["location"]).json()
assert saved == response.json()
assert saved["result"] == {
    "status": "unresolved", "net_deduction": "672.63", "outstanding_excess": "0.00",
}
```

The two historical debits and corrective reversal appear in the evidence. Match assessment references to `citations[].ref` within this investigation. Internal posting and dispute IDs stay on the server.

## Backend tests

Activate the virtual environment with `source backend/.venv/bin/activate` from the repository root or `source .venv/bin/activate` from `backend/`. Both directories use the same `pytest.ini`.

| Selection | Command with warnings treated as errors |
| --- | --- |
| Unit tests (default) | `python -W error -m pytest -q` |
| Development connectivity only | `python -W error -m pytest -q -m "integration and not banking"` |
| Isolated banking schema and permissions | `python -W error -m pytest -q -m banking` |
| All integration tests (both databases) | `python -W error -m pytest -q -m integration` |
| All unit and integration tests | `python -W error -m pytest -q -m ""` |

The default selection excludes the `integration` marker. An explicit `-m` overrides that selection. The empty expression selects all tests. Runs that include integration tests fail if the database configuration is missing or PostgreSQL is unavailable.

### Development-only regression

On a stable clock with exclusive use of the isolated test database, run from the repository root

```bash
HF_HUB_OFFLINE=1 DISPUTEIQ_COMPARE_C1=0 DISPUTEIQ_TEST_CASES_PER_SCENARIO=2 \
  backend/.venv/bin/python -W error -m pytest -q -m 'banking or not integration' \
  --ignore=backend/tests/unit/test_development_input.py \
  --ignore=backend/tests/integration/test_load.py \
  --deselect=backend/tests/unit/test_dataset.py::test_reproducibility_and_partition_stability \
  --deselect=backend/tests/unit/test_dataset.py::test_distribution_variation_and_reconciliation
```

The exclusions avoid mixed partitions. Run the six development connectivity checks separately with `PGOPTIONS='-c default_transaction_read_only=on' backend/.venv/bin/python -W error -m pytest -q -m 'integration and not banking' backend/tests/integration/test_database.py`. The opt-in browser harness is separate.

### Optional live Gemini check

The offline tests use mocked Gemini responses. For a separate live check, configure `GEMINI_API_KEY` in the environment or ignored root `.env` and use the default `gemini-3.5-flash-lite` model. From the repository root run

```bash
PYTHONPATH=backend backend/.venv/bin/python -m scripts.gemini_smoke --live
```

This consumes provider quota. It sends up to three single-attempt requests with synthetic data, reports sanitized tool selections and structured extraction, and prints elapsed time and available token counts. It supplies a fictional search result only for a matching search. It never executes banking tools or connects to PostgreSQL.

### Optional live investigation check

For the separate six-case development smoke, see [live Gemini results and reproduction instructions](evaluation/benchmarks/live_gemini.md). It consumes live quota and requires separate authorization.

Run only for an authorized live experiment. This command sends synthetic complaint and evidence data to Gemini and consumes quota. It requires the configured default Gemini model and key, the existing populated local development database and restricted application login. Run from the repository root in a separate process.

```bash
PYTHONPATH=backend backend/.venv/bin/python -m scripts.investigation_smoke --live
```

The command obtains one trusted input through the offline adapter's `--development-only` mode, which skips evaluation groups before generation. It runs the investigation graph once with read-only banking transactions and at most two provider attempts, one for planning and one for assessment. Retries are disabled. The report omits internal banking identifiers. Exit 1 can include a valid financial result with a fallback explanation. Inspect the report before considering another run.

### Maintaining backend dependencies

Declare runtime and development dependencies in `backend/pyproject.toml`. After editing them, regenerate the combined lockfile from `backend/` with the virtual environment active.

```bash
python -m piptools compile --extra dev --allow-unsafe --strip-extras --no-emit-index-url --no-emit-trusted-host --output-file requirements.txt pyproject.toml
```

To update an existing `backend/.venv`, activate it and run `python -m piptools sync requirements.txt` from `backend/`. This also removes packages that are no longer in the lockfile.

## Investigation workflows

A customer sees two deductions for one purchase. An employee needs to check whether both amounts posted, whether a hold was released and whether someone already opened a dispute. A matching amount and merchant alone cannot answer those questions. DisputeIQ assembles the relevant records, cites available policy and explains the next permitted step.

### Complaint types

| Complaint | What the employee sees |
| --- | --- |
| Duplicate deduction | Related purchases, holds, postings, reversals and evidence for or against duplicate processing |
| Failed payment with a deduction | Payment and ledger status, reversal evidence and any follow-up due |
| Missing or partial refund | Expected refund, matched credits, remaining amount and missing evidence |

Reported non-recognition triggers urgent review. Existing cases support status checks, applicable due-date checks and duplicate prevention. Simulated duplicate registration requires employee approval and server-side validation. The simulator cannot move money.

### Architecture

```mermaid
flowchart TD
  UI[Employee dashboard] --> API[FastAPI]
  API --> S[Investigation service]
  S --> G[Single LangGraph agent]
  G --> T[Banking and evidence tools]
  S --> R[Policy retrieval]
  T --> DB[(PostgreSQL)]
  R --> DB
  G --> P[Findings and guidance]
  P --> V[Rules and approval checks]
  API -->|Employee decision| V
  V --> A[Permitted simulated actions]
  A --> DB
```

The investigation service coordinates evidence gathering and persistence. A bounded LangGraph agent selects evidence requests. Python rules determine eligibility and the registration handler rechecks approval before execution.

M2 uses the Gemini SDK directly. Groq integration and a shared provider interface are deferred until M7, subject to reliability and quota needs. The standalone policy evaluator compares metadata, BM25, local BGE with pgvector and reciprocal rank fusion. Payment reviews use hybrid retrieval with mandatory provisions and deterministic controls.

### Roadmap and evaluation

M1 provides linked synthetic banking records. M2–M4 provide the investigation API, duplicate-deduction workflow and policy guidance. M5 adds simulated internal registration with employee approval and durable recovery. Integrated browser checks use isolated PostgreSQL and mocked external dependencies. M6 covers expanded workflows. M7 and M8 will focus on reliability, evaluation and a reproducible demo.

The evaluation plan covers 25 scenarios plus safety and fallback cases. Planned measures include task success, retrieval Recall@5 and MRR, and counts of unsafe or duplicate writes.

## Limits

Use synthetic data only. DisputeIQ has no live banking integration and cannot move money. Digital PDF review supports labelled text only. Document authentication, OCR and employee authentication are unavailable. The simulator provides no compliance guarantee.

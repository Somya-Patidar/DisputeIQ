# DisputeIQ

DisputeIQ is a simulated tool for issuing-bank employees investigating domestic Indian Visa debit card purchases at points of sale and online.

**M0 complete. M1 in progress.** The frontend and backend run independently. The investigation dashboard and case workflows are planned.

## What works today

| Component | Implemented and verified |
| --- | --- |
| Frontend | A responsive React and TypeScript shell built with Vite, Tailwind CSS and shadcn/ui. It makes no backend requests. |
| Backend | FastAPI serves `GET /health` independently of database configuration and availability. |
| Database | SQLAlchemy and Psycopg 3 provide pooled PostgreSQL connections. Opt-in tests verify the development database, application role, pgvector and connection release. |
| Banking models | Ten SQLAlchemy mappings and an initial Alembic migration. PostgreSQL constraints, runtime permissions and a migration round-trip were verified on `disputeiq_test`. Both local databases were verified at revision `716314628ebb`. |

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

Open [http://127.0.0.1:5173](http://127.0.0.1:5173). Expect **DisputeIQ** and **Banking Dispute Investigation** in a responsive card. The shell runs independently of the backend and requires no credentials. Press Ctrl+C to stop Vite.

From `frontend/`, run `npm run typecheck`, `npm run lint` and `npm run build` to check TypeScript, lint the source and generate a production build in `dist/`.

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

## Banking migrations

The backend lockfile includes Alembic. Revision `716314628ebb` defines ten banking tables. It grants `disputeiq_app` only `SELECT` on those tables. Its downgrade revokes that grant before dropping the tables. PostgreSQL extension management stays with the administrator.

From the repository root, inspect the revision and render both directions without a database or credentials. Keep `--sql` on both commands to prevent execution.

```bash
cd backend
source .venv/bin/activate
python -m alembic history
python -m alembic heads
python -m alembic upgrade head --sql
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
python -W error -m pytest -q -m banking
```

Expect `716314628ebb (head)`. The banking tests require empty tables. They use the migrator for transactional fixtures and the application role for permission checks. Savepoints isolate cases and closing the outer connection rolls back the fixtures. Pytest never runs migrations.

For a separate **destructive round-trip** on the empty, dedicated test database only, stop other test runs and verify the schema and data first. The online CLI downgrade locks and checks the banking tables for rows before dropping them. At base, check that only the empty Alembic tracking table remains and pgvector is still installed before reapplying.

```bash
python -m alembic -x target=test downgrade base
python -m alembic -x target=test current
# Inspect the test database at base before continuing.
python -m alembic -x target=test upgrade head
python -W error -m pytest -q -m banking
```

## Synthetic purchase examples

The offline generators create 25 cases per group across duplicate deductions (8), failed payments (8) and missing or partial refunds (9). The duplicate cases cover an open hold, duplicate processing, separate purchases, completed reversals and refunds, an unrecognized purchase, conflicting accounts and an existing dispute. Run this example from the repository root after installing the backend dependencies. It creates transient SQLAlchemy objects in memory and requires no database credentials.

```bash
PYTHONPATH=backend backend/.venv/bin/python - <<'PY'
from datetime import UTC, datetime
from scripts.generation import duplicates, failed_payments, refunds

cutoff = datetime(2026, 1, 10, 12, 30, tzinfo=UTC)
for family in (duplicates, failed_payments, refunds):
    data = family.generate_group(seed=42, reference_time=cutoff)
    print(family.__name__, len(data.banking), sum(len(b.entries) for b in data.banking.values()))
PY
```

The example prints case and ledger entry counts for each family. Replay a set using the same seed, timezone-aware reference time and group number. Increment `group` for an independent set. The families use separate random streams. Opaque case IDs link banking records to external evidence. Keep the answer mapping and the complete generator output private to offline evaluation.

Both corrected cases preserve the two original debits. One credit follows a clearing reversal and the other follows a refund. Net deduction subtracts each posted credit once. Holds remain separate. When the customer denies a purchase or gives conflicting accounts without receipts, the total purchase obligation and excess remain unknown. The existing dispute has an active status and no assumed deadline.

The failed-payment generator separates `banking`, `evidence`, `policies` and private `answers`. Its fixtures cover uncaptured holds, a terminal timeout after approval, a debit without merchant confirmation, completed and pending reversals, overdue recovery, failed fulfilment after payment and a successful retry of one order. Only posted credits restore funds. A merchant fulfilment failure and an unavailable confirmation are distinct observations.

**Synthetic timing convention.** For recovery tests only, the clock starts at the original debit posting and runs for 24 elapsed hours. The fixture is overdue strictly after that instant. This exercises cases before, at and after the boundary. It makes no claim about RBI, Visa or bank requirements.

Refund fixtures keep receipts, merchant messages and customer statements separate from banking records, synthetic policy inputs and private answers. A merchant promise can exist without a bank refund. Processing, failure and issuer receipt can all occur before any ledger credit. The processing fixture uses a **synthetic 12-hour window** from initiation, inclusive at both ends, solely for boundary tests.

For partial refunds, subtract distinct attributable ledger credits from the approved refund amount. Two equal credits with different entry IDs both count. A repeated observation of one entry counts once. The unmatched case keeps a posted card credit separate from the purchase until its reference can be resolved. Conflicting claims leave entitlement unknown. A full reversal restores the debit without creating a merchant refund.

The rollback-only test exercises all 25 cases on `disputeiq_test`. From the repository root with the backend environment active, run `python -W error -m pytest -q -m banking backend/tests/integration/test_generated_records.py`.

### Generate and validate 500 primary cases

From the repository root, run the offline validator using the backend environment. It builds the dataset in memory, checks each case, prints aggregate counts and resource measurements, and exits without writing files or opening a database connection.

```bash
PYTHONPATH=backend backend/.venv/bin/python -W error -m scripts.generation.validate \
    --seed 42 --reference-time 2026-01-10T12:30:00+00:00 \
    --cases-per-scenario 20 --history-min 3 --history-max 10
```

The default run creates 160 duplicate cases, 160 failed payments and 180 refund cases. Each scenario contributes 16 development and four held-out cases. These synthetic partitions support development and future evaluation only. Reserve held-out answers for evaluation. The 100 supporting and safety cases are deferred.

Use `scripts.generation.dataset.generate_dataset` with the same named arguments (using underscores and an aware Python datetime) for in-memory access. Each group represents one independent underlying case. Separate random streams assign groups to partitions before varying the records or complaint. Resizing preserves the assignment of retained groups. For other sizes, the held-out count per scenario is the nearest integer to one fifth, with the remainder in development. Keep any future paraphrases with their original group.

The `banking` tables mix primary and ordinary purchase history in shuffled order. The two partitions share a merchant catalog. They have distinct customers, cards and financial events. The `complaints` collection holds customer text and external evidence. Synthetic timing inputs live in `policies`. Only offline evaluation should see `private`, which contains group membership, target transaction IDs and expected outcomes. Never pass the whole dataset to a model or expose it through a banking tool.

The validator checks identifier uniqueness, linked records, time ordering, monetary precision and target totals separately from history. Synthetic patterns remain possible shortcuts. Examples include the small merchant and name pools, limited complaint wording, required evidence shapes, and five-paise purchase increments in refund fixtures. The split tests new cases from the same generators. It cannot measure performance on real complaints.

After completing the isolated database setup above, use this separate optional command to verify all 500 cases in one rollback-only savepoint. The regular integration test uses two cases per scenario. Both require empty test tables and verify that they are empty again after rollback.

```bash
DISPUTEIQ_TEST_CASES_PER_SCENARIO=20 backend/.venv/bin/python -W error -m pytest \
    -q -m banking backend/tests/integration/test_scaled_dataset.py
```

### Populate and verify local development banking data

Use the locked Python 3.12 environment and the local database settings above. Both URLs must specify `127.0.0.1:5432`, database `disputeiq` and no query parameters. The loader requires the ten banking tables in `public` at revision `716314628ebb`. On a freshly provisioned empty development database, first run `python -m alembic upgrade head` from `backend/` with its environment active. This applies the schema permanently. Test migrations use the separate test selector described above.

Run these commands from the repository root, one at a time. Check the dry run before making a permanent change.

```bash
# Read-only preflight as disputeiq_migrator
PYTHONPATH=backend backend/.venv/bin/python -W error -m scripts.generation.load

# Explicit permanent development load as disputeiq_migrator
PYTHONPATH=backend backend/.venv/bin/python -W error -m scripts.generation.load --apply

# Separate read-only comparison as disputeiq_app
PYTHONPATH=backend backend/.venv/bin/python -W error -m scripts.generation.load --verify
```

The migrator uses `MIGRATION_DATABASE_URL` and owns the tables. The verifier uses `DATABASE_URL` and needs only runtime read access. It compares every mapped value and checks ledger and hold totals. Only the migrator checks the Alembic version because the runtime role has no version-table access.

The loader validates the full 500-case baseline from the generation command above and pins its fingerprint. Expect 400 development customers (128 duplicate, 128 failed payment and 144 refund cases) and 13,414 banking rows including history and the shared merchant catalog. All 100 held-out customers and their records stay offline. The loader takes nonblocking table locks before checking for existing rows in apply mode. It inserts into completely empty tables in one transaction. An exact match skips insertion. Partial or conflicting data, a busy writer or baseline drift stops the load. Inspect discrepancies before retrying. There is no reset or overwrite mode.

To reconstruct associations offline, call `generate_dataset(seed=42, **OPTIONS)` with `OPTIONS` from `scripts.generation.load` and the same generator version. Check the fingerprint against `BASELINE`. For each development key in `data.private`, use `data.complaints[key].customer_id` to find the persisted customer. The same key retrieves external evidence on the complaint and optional `data.policies.get(key)`. Keep private answers, partition membership and target IDs outside runtime inputs. Only mapped banking fields are inserted.

For the isolated loader tests, run `backend/.venv/bin/python -W error -m pytest -q -m banking backend/tests/integration/test_load.py` from the root. They require empty migrated test tables and roll back every fixture.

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

### Maintaining backend dependencies

Declare runtime and development dependencies in `backend/pyproject.toml`. After editing them, regenerate the combined lockfile from `backend/` with the virtual environment active.

```bash
python -m piptools compile --extra dev --allow-unsafe --strip-extras --no-emit-index-url --no-emit-trusted-host --output-file requirements.txt pyproject.toml
```

To update an existing `backend/.venv`, activate it and run `python -m piptools sync requirements.txt` from `backend/`. This also removes packages that are no longer in the lockfile.

## Planned investigation workflows

A customer sees two deductions for one purchase. An employee needs to check whether both amounts posted, whether a hold was released and whether someone already opened a dispute. A matching amount and merchant alone cannot answer those questions. DisputeIQ will assemble the relevant records, cite policy and explain the next permitted step.

### Complaint types

| Complaint | What the employee will see |
| --- | --- |
| Duplicate deduction | Related purchases, holds, postings, reversals and evidence for or against duplicate processing |
| Failed payment with a deduction | Payment and ledger status, reversal evidence and any follow-up due |
| Missing or partial refund | Expected refund, matched credits, remaining amount and missing evidence |

Unauthorized activity will trigger urgent escalation. Existing cases will support status checks, overdue detection and duplicate prevention. Sensitive actions such as registering a dispute will require employee approval and server-side validation. The simulator cannot move money.

### Planned architecture

```mermaid
flowchart TD
  UI[Employee dashboard] --> API[FastAPI]
  API --> S[Investigation service]
  S --> G[Single LangGraph agent]
  G --> T[Banking and evidence tools]
  G --> R[Policy retrieval]
  T --> DB[(PostgreSQL)]
  R --> DB
  G --> P[Findings and proposed actions]
  P --> V[Rules and approval checks]
  API -->|Employee decision| V
  V --> A[Permitted simulated actions]
  A --> DB
```

The investigation service will coordinate evidence gathering and persistence. A bounded LangGraph agent will select evidence requests. Python rules will determine eligibility, and authorized handlers will recheck approvals before executing simulated actions.

The planned stack includes LangChain integrations for Gemini and Groq and hybrid retrieval using pypdf, local BGE embeddings, pgvector, BM25 and reciprocal rank fusion.

### Roadmap and evaluation

M1 provides linked synthetic banking records. M2 will connect the dashboard and backend for one end-to-end investigation. M3–M6 will extend scenario coverage, policy retrieval and approval handling. M7 and M8 will focus on reliability, evaluation and a reproducible demo.

The evaluation plan covers 25 scenarios plus safety and fallback cases. Planned measures include task success, retrieval Recall@5 and MRR, and counts of unsafe or duplicate writes.

## Limits

Use synthetic data only. DisputeIQ has no live banking integration and cannot move money. Document processing and hosted model calls are future work. The simulator provides no compliance guarantee.

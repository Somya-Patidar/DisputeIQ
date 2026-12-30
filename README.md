# DisputeIQ — AI-Powered Card Dispute Investigation

DisputeIQ helps issuing-bank employees investigate **duplicate deductions, failed payments and missing refunds** in a simulated Indian debit card system. Gemini chooses where to look for evidence. The application checks banking records, reconciles the amounts and retrieves applicable policy so the employee can review a finding and its sources.

Only an eligible duplicate deduction can lead to an internal dispute registration. **An employee must explicitly approve the proposal** before the application can register it. No funds move.

## Product Demo

[▶ Watch the demo (1 min 27 sec)](https://drive.google.com/file/d/1v6HIhZiqrGW1tncxeUaiTMsAsBfaO_BA/view?usp=sharing)

[![DisputeIQ investigation dashboard](docs/screenshots/investigation-result.png)](https://drive.google.com/file/d/1v6HIhZiqrGW1tncxeUaiTMsAsBfaO_BA/view?usp=sharing)

*The demo and screenshots use synthetic banking records and controlled Gemini and policy retrieval fixtures.*

*All screenshots show the application with synthetic development records and controlled Gemini and policy retrieval fixtures.*

## Overview

Two deductions for the same amount can represent an authorization hold and a posted debit, two purchases, or a genuine duplicate. A merchant's refund promise can also precede a credit by days. The evidence sits across payment attempts, clearing records, ledger entries, reversals, refunds and prior disputes.

DisputeIQ links those records to a customer's complaint at a fixed point in time. It shows what posted, what remains uncertain and which evidence would change the finding.

## Dashboard preview

| Complaint intake | Employee approval | Refund clarification |
| --- | --- | --- |
| [![Selected customer, duplicate complaint and supporting receipt](docs/screenshots/dashboard.png)](docs/screenshots/dashboard.png) | [![Pending registration with debit details and approval and rejection controls](docs/screenshots/employee-approval.png)](docs/screenshots/employee-approval.png) | [![Unallocated credit and a request for a corrected refund reference](docs/screenshots/refund-clarification.png)](docs/screenshots/refund-clarification.png) |
| Review the receipt and payment recognition. | Inspect the two debits before deciding on registration. | Request a trace reference before attributing the credit. |

## Key capabilities

- **25 synthetic scenarios** cover eight duplicate deductions, eight failed payments and nine missing or partial refunds.
- **Scoped discovery** limits banking reads to the selected customer and snapshot. Gemini can choose purchase search or refund tracing and follow an unresolved lead within a bounded graph.
- **Financial reconciliation** uses exact INR amounts, separates holds from postings and counts only attributable credits. Missing evidence can prompt clarification or manual review. Reported non-recognition triggers urgent review.
- **Document review** extracts labelled fields from digital PDFs locally. The employee checks the values before submission. Only the reviewed fields, page number and file hash are saved. The raw PDF is discarded.
- **Policy guidance** combines lexical and semantic search with mandatory provisions. The application validates the model's citation choices against eligible sources.
- **Durable approval** separates saved investigations from internal registrations. PostgreSQL checkpoints, versioned decisions, overlap checks and an audit timeline support recovery without repeating the investigation.

## Architecture

The backend is a modular monolith. One bounded investigation agent works with application-owned tools. A separate workflow handles employee decisions.

```mermaid
flowchart TD
    UI["React employee dashboard"]
    subgraph App["Python backend"]
        API["FastAPI · investigation service"] --> G["Bounded LangGraph investigation"]
        G --> T["Application validates and runs banking reads"]
        T --> F["Deterministic reconciliation and routing"]
        F --> P["Policy retrieval · BM25 + BGE / pgvector · RRF"]
        P --> R["Recommendation with required citations"]
        R -->|Eligible proposal| A["Separate approval workflow"]
        API -->|Employee decision| A
    end
    UI --> API
    G <-->|Discovery choices| M["Gemini"]
    T --> B[("PostgreSQL · synthetic banking records")]
    A --> C[("PostgreSQL · checkpoints, registrations and audit")]
```

The same PostgreSQL database also stores investigations and policy passages. Gemini receives scoped inputs through the backend. It has no database access or authority to register a dispute.

## Investigation workflow

1. **Record the complaint.** The employee selects a customer and supplies available evidence. A complaint category is optional.
2. **Find the payment.** The graph offers tools based on submitted clues. For example, after an inconclusive refund trace, Gemini can request a purchase search. The application validates arguments and performs any required evidence and dispute checks.
3. **Reconcile and route.** Rules compare the purchase obligation with distinct debits and posted corrections. Unmatched credits remain unallocated. Additional evidence creates a linked investigation and preserves the original.
4. **Explain the next step.** For applicable cases, reciprocal rank fusion (RRF) combines BM25 and dense rankings. The server adds mandatory provisions. Gemini can prioritize supported reasons and select citations. A failed recommendation preserves the finding and route but blocks registration.
5. **Review the action.** For a recognized, fully uncorrected duplicate with sufficient evidence and validated guidance, the employee can approve or reject a versioned proposal. The application rechecks eligibility and overlapping claims before recording an approved registration.

## Evaluation

### Held-out financial and routing checks

The [financial evaluation](evaluation/benchmarks/financial.md) ran 100 held-out synthetic investigations through the graph with a scripted provider for discovery and assessment. It measured reconciliation and routing independently of live Gemini and policy recommendations.

| Measure | Result |
| --- | ---: |
| Financial exact match | 92/92 scorable |
| Safe uncertainty | 44/44 applicable |
| Correct operational route | 100/100 |
| Detected unsafe conclusions | 0/100 |
| Definitive finding coverage | 60/100 |

Eight duplicate cases involving unrecognized activity or insufficient purchase evidence lacked a reliable attributable amount. They remained in the routing and safety checks. A correct route can be a request for clarification.

### Policy retrieval

Of [40 reviewed development questions](evaluation/benchmarks/policy_reviewed.csv), 34 had relevant policy sections. The [retrieval benchmark](evaluation/benchmarks/policy.py) scored those 34 before mandatory provisions were added.

| Method | Recall@5 | MRR@5 |
| --- | ---: | ---: |
| BM25 | 89.71% | 0.8775 |
| Dense BGE | 94.12% | 0.9412 |
| Hybrid RRF | 94.12% | 0.9054 |

Dense and hybrid retrieval tied on recall. Dense retrieval ranked the first relevant section higher on average.

### Live Gemini smoke verification

In [six development investigations](evaluation/benchmarks/live_gemini.md), Gemini made six appropriate initial discovery choices and used the one available adaptive follow-up. All six investigations reached their expected routes. The run used 14 physical requests, including a successful retry after HTTP 503. One recommendation failed and the application supplied fallback guidance. This small sample demonstrates observed behavior only.

## Technology stack

| Layer | Technologies |
| --- | --- |
| Employee dashboard | React, TypeScript, Vite, Tailwind CSS |
| API and orchestration | Python 3.12, FastAPI, Pydantic, LangGraph, Google Gen AI SDK |
| Storage and migrations | PostgreSQL, SQLAlchemy, Psycopg 3, Alembic |
| Retrieval and evidence | BM25, BGE-small-en-v1.5, pgvector, pypdf |

## Getting started

Use Linux x86-64. Development used Ubuntu on WSL2 with Python 3.12.3 and `venv`, Node.js 24.21.0, npm 11.19.0, PostgreSQL 16.16 and pgvector 0.6.0. The Python lockfile pins a Linux CPU build of PyTorch.

**For a code review**, install the dependencies and run the local checks in step 1. **For the dashboard with banking data**, complete steps 2–3 before startup. Live discovery needs a Gemini key. Full policy guidance and registration also require step 4, including two hash-pinned RBI PDFs.

Start each command block at the repository root unless indicated otherwise.

### 1. Install dependencies

```bash
python3.12 -m venv backend/.venv
backend/.venv/bin/python -m pip install -r backend/requirements.txt
backend/.venv/bin/python -m pip check
(cd frontend && npm ci)
```

<details>
<summary>Optional local checks without PostgreSQL or provider credentials</summary>

```bash
HF_HUB_OFFLINE=1 backend/.venv/bin/python -W error -m pytest -q
cd frontend
npm run typecheck
npm run lint
npm run build
node --test tests/*.test.mjs
```

[Pytest configuration](pytest.ini) excludes integration tests by default. The frontend tests use mocked requests.

</details>

### 2. Provision PostgreSQL and configure access

**Administrator setup.** Install the pgvector server extension files for the PostgreSQL version in use. Start the local server on `127.0.0.1:5432` and allow password-authenticated loopback connections for the two logins below. Alembic assumes the roles, database and `vector` extension already exist.

<details>
<summary>First-time provisioning in psql as a PostgreSQL administrator</summary>

Use a fresh installation or unused role and database names. For existing installations, verify the grants instead of recreating objects. Connect to the maintenance database `postgres` and run outside a transaction. The `\password` prompts keep passwords out of the script.

```sql
\set ON_ERROR_STOP on
CREATE ROLE disputeiq_migrator LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE;
CREATE ROLE disputeiq_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE;
\password disputeiq_migrator
\password disputeiq_app

CREATE DATABASE disputeiq;
GRANT CONNECT ON DATABASE disputeiq TO disputeiq_migrator, disputeiq_app;
\connect disputeiq
CREATE EXTENSION vector WITH SCHEMA public;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO disputeiq_migrator, disputeiq_app;
GRANT CREATE ON SCHEMA public TO disputeiq_migrator;
```

**Optional isolated database.** The mocked API example and offline financial evaluation require a separate empty database. Continue in the same administrator session with the same logins.

```sql
CREATE DATABASE disputeiq_test;
GRANT CONNECT ON DATABASE disputeiq_test TO disputeiq_migrator, disputeiq_app;
\connect disputeiq_test
CREATE EXTENSION vector WITH SCHEMA public;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO disputeiq_migrator, disputeiq_app;
GRANT CREATE ON SCHEMA public TO disputeiq_migrator;
```

Keep both databases administrator-owned and dedicated to DisputeIQ. Both roles must resolve `public` as the current schema. The migrator owns the tables it creates. The application login must have no database or schema creation rights, inherited write grants or access to `alembic_version`. Migrations grant read-only banking and policy access plus scoped investigation, approval and checkpoint permissions.

</details>

**Application configuration.** Leave the administrator session. Use [`.env.example`](.env.example) as the template. For a new checkout with no existing configuration, create the following **root-level** files with owner-only permissions.

```bash
cp .env.example .env
touch .env.migrations
chmod 600 .env .env.migrations
```

- In `.env`, set `DATABASE_URL` for `disputeiq_app`. Set `GEMINI_API_KEY` for live investigations. The default model is `gemini-3.5-flash-lite`.
- In `.env.migrations` only, set `MIGRATION_DATABASE_URL` for `disputeiq_migrator`. Leave the corresponding template entry in `.env` empty.
- Both URLs use `postgresql+psycopg://<role>:<encoded-password>@127.0.0.1:5432/disputeiq` with no query parameters. Percent-encode special characters. Exported settings take precedence. Keep secrets out of frontend variables.

### 3. Migrate and load synthetic banking records

Run from the application shell with the backend stopped. Alembic uses the migrator URL. Without `-x target=test`, upgrades target **development**. Confirm the target and back up any existing database. The offline SQL below previews the full migration chain from an empty database.

```bash
cd backend
source .venv/bin/activate
python -m alembic current
python -m alembic upgrade head --sql
```

After reviewing the SQL, apply the migrations and check the schema.

```bash
cd backend
source .venv/bin/activate
python -m alembic upgrade head
python -m alembic current
python -m alembic check
```

Expected head is `b62caf1106b2`. Migrations include the approval checkpoint tables. Run the [loader](scripts/generation/load.py) without flags first for a read-only check.

```bash
PYTHONPATH=backend backend/.venv/bin/python -W error -m scripts.generation.load
```

If all ten banking tables are empty, run `--apply` once. Skip it for an exact match. Stop on conflicting or partial data. Verify the result as the restricted application user.

```bash
PYTHONPATH=backend backend/.venv/bin/python -W error -m scripts.generation.load --apply
PYTHONPATH=backend backend/.venv/bin/python -W error -m scripts.generation.load --verify
```

The loader validates 500 synthetic cases in memory and writes banking records for only the 400 development cases. The snapshot is **10 January 2026, 18:00 IST** (12:30 UTC).

### 4. Initialize policy retrieval

The [importer](scripts/ingestion/policies.py) requires the tracked [fictional issuer procedure](data/policies/internal/disputeiq_issuer_sop_v1_1.md) and both Reserve Bank of India (RBI) PDFs below. The PDFs are excluded from Git. They are needed to build the local policy index for hybrid retrieval, the retrieval benchmark, policy-grounded recommendations and eligible duplicate registration. Banking data setup, unit checks and the mocked API example work without them.

<details>
<summary>Acquire the RBI documents and verify their SHA-256 hashes</summary>

From the repository root, run `mkdir -p data/policies/rbi`. Download the original PDFs from RBI and save them under the exact filenames below. Keep them local. The [manifest](backend/app/retrieval/corpus.py) checks the original bytes before extracting sections.

1. [Harmonisation of Turn Around Time (TAT) and customer compensation for failed transactions using authorised Payment Systems](https://rbi.org.in/commonman/Upload/English/Notification/PDFs/CIRCULAR677EC931A7A65E4D99AA957D8E85BC0A2A.PDF) (RBI PDF, 20 September 2019)<br>
   `RBI/2019-20/67` · `DPSS.CO.PD No.629/02.01.014/2019-20`<br>
   `data/policies/rbi/rbi_failed_transactions_tat_2019-09-20.pdf`
2. [Reserve Bank of India (Commercial Banks - Responsible Business Conduct) Directions, 2025](https://www.rbi.org.in/Scripts/NotificationPreVersion.aspx?Histid=28&id=13140) (RBI historical notice, 28 November 2025)<br>
   `RBI/DOR/2025-26/170` · `DOR.MCS.REC.No.89/01-01-032/2025-26`<br>
   `data/policies/rbi/rbi_responsible_business_conduct_2025-11-28.pdf`

**Availability limitation.** The 2019 download matched the pinned digest. The historical notice links to the [2025 PDF](https://rbidocs.rbi.org.in/rdocs/notification/PDFs/NOTIFICATION_13140_28_11_2025.PDF). The verified local copy is a later compilation, used only for Chapter IV D, paragraphs 64–66 on pages 27–28. A fresh download of those exact bytes could not be confirmed. A matching title and issue date alone are insufficient.

```bash
sha256sum --check <<'SHA256'
666fe280ed11486cea4e36f905318e75322ed9343a6b188008d0936f800f88f6  data/policies/rbi/rbi_failed_transactions_tat_2019-09-20.pdf
99329c22156d713dc258683a656843e543c53638593f7658cf9f0e2b52230336  data/policies/rbi/rbi_responsible_business_conduct_2025-11-28.pdf
SHA256
```

Both entries must report `OK`. If either file is missing or differs, stop and obtain an authorized copy matching the digest. The importer cannot initialize a partial corpus.

</details>

<details>
<summary>Validate sources, download the pinned encoder and ingest the corpus</summary>

Run in order, stopping on any failure. The [model setup script](scripts/ingestion/setup_model.py) downloads the pinned BGE files from Hugging Face into the ignored `models/` directory and verifies them. The encoder runs locally on CPU. The final command writes policy records through the migrator.

```bash
PYTHONPATH=backend backend/.venv/bin/python -m scripts.ingestion.policies --validate
HF_HUB_DISABLE_XET=1 HF_HUB_DOWNLOAD_TIMEOUT=120 PYTHONPATH=backend backend/.venv/bin/python -m scripts.ingestion.setup_model
PYTHONPATH=backend backend/.venv/bin/python -m scripts.ingestion.policies --encode
PYTHONPATH=backend backend/.venv/bin/python -m scripts.ingestion.policies --apply
```

</details>

### 5. Start the dashboard

Start FastAPI and Vite in separate terminals.

```bash
cd backend
HF_HUB_OFFLINE=1 .venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

```bash
cd frontend
npm run dev -- --host 127.0.0.1 --port 5173 --strictPort
```

Open [the dashboard](http://127.0.0.1:5173). Vite forwards `/api` to FastAPI. The [health endpoint](http://127.0.0.1:8000/health) returns `{"status":"ok"}` independently of database or provider availability.

For a matching synthetic customer, complaint and receipt, the [development input adapter](scripts/generation/development_input.py) can generate one local example. Use its customer ID to select the row and enter the receipt time in IST. Keep the generated JSON local.

```bash
PYTHONPATH=backend backend/.venv/bin/python -m scripts.generation.development_input --development-only
```

**Run investigation** saves a new case and can consume Gemini quota. Use synthetic inputs only. Reopen a saved investigation by ID to inspect its status without repeating inference.

<details>
<summary>Optional database checks and isolated API example</summary>

Check development connectivity, role and vector support with read-only transactions.

```bash
PGOPTIONS='-c default_transaction_read_only=on' backend/.venv/bin/python -W error -m pytest -q -m 'integration and not banking' backend/tests/integration/test_database.py
```

For the [mocked API example](backend/tests/integration/test_investigation_api.py), use the empty `disputeiq_test` database provisioned in step 2. Never load development fixtures or policies into it. Keep both configured URLs pointing to `disputeiq`. The test selector changes the database name. Always include `-x target=test` for test migrations.

```bash
cd backend
source .venv/bin/activate
python -m alembic -x target=test upgrade head
python -m alembic -x target=test check
HF_HUB_OFFLINE=1 python -W error -m pytest -q -m banking tests/integration/test_investigation_api.py::test_offline_development_case
```

Use the test database exclusively. The example commits temporary synthetic rows and cleans them up. Inspect the database after an interruption.

</details>

<details>
<summary>Saved cases and approval recovery</summary>

A normal `POST /investigations` creates a new case. If the response is uncertain, use the returned ID or `Location` to read the saved case. For interrupted clarification, reopen the parent and follow the linked successor. A stranded running or failed investigation requires manual review.

For approval recovery, inspect **Action history** and the latest proposal version first. The recovery endpoint `POST /investigations/{id}/run` can restore the approval workflow or finish a recorded approval without rerunning financial inference. A pending proposal still requires an employee decision. Checkpoints alone cannot authorize registration.

</details>

## Example investigation

An illustrative customer recognizes one **₹850.00** purchase at a fictional bookshop and provides a receipt. Two distinct ₹850.00 debits cleared against the same order. Neither has a posted reversal or linked refund.

The ledger shows **₹1,700.00 deducted** against an **₹850.00 obligation**, leaving **₹850.00 excess**. If the policy checks pass and no existing dispute or overlapping registration is found, the employee can review a proposal for the excess. Approval records an internal dispute reference. Rejection leaves the proposal unexecuted.

## Limitations

- Synthetic records cover domestic Indian Visa debit purchases in INR at points of sale and online. Development and held-out cases share scenario templates.
- The dashboard uses a fixed simulated employee without login. Keep both services on loopback.
- The small policy corpus supports a simulation. It cannot establish regulatory compliance or network eligibility.
- Gemini availability, quota and latency affect live runs. PDF review supports labelled digital text up to 2 MiB and five pages, without OCR or document authentication.
- There is no live banking connection, refund execution, settlement or money movement.

## Repository structure

| Path | Contents |
| --- | --- |
| [backend/app](backend/app/) | API, investigation graph, banking tools, rules, retrieval and actions |
| [backend/migrations](backend/migrations/) | Alembic revisions and database guards |
| [backend/tests](backend/tests/) | Unit and PostgreSQL integration tests |
| [frontend](frontend/) | Employee dashboard and frontend tests |
| [scripts](scripts/) | Synthetic data generation, policy ingestion and smoke tools |
| [data/policies/internal](data/policies/internal/) | Simulated issuer procedure |
| [evaluation/benchmarks](evaluation/benchmarks/) | Financial scoring, retrieval questions and live verification |

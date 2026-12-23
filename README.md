# DisputeIQ

An investigation assistant for issuing-bank employees handling domestic Indian Visa debit card purchases at points of sale and online.

**Status — M0 in progress.** The FastAPI backend serves a health check. The investigation workflows, database and dashboard are planned.

## Why investigate a complaint?

A customer sees two deductions for one purchase. An employee needs to check whether both amounts posted, whether a hold was released and whether someone already opened a dispute. A matching amount and merchant alone cannot answer those questions. DisputeIQ will assemble the relevant records, cite policy and explain the next permitted step.

## Planned capabilities

| Complaint | What the employee will see |
| --- | --- |
| Duplicate deduction | Related purchases, holds, postings, reversals and evidence for or against duplicate processing |
| Failed payment with a deduction | Payment and ledger status, reversal evidence and any follow-up due |
| Missing or partial refund | Expected refund, matched credits, remaining amount and missing evidence |

Unauthorized activity will trigger urgent escalation. Existing cases will support status checks, overdue detection and duplicate prevention. Sensitive actions such as registering a dispute will require employee approval and server-side validation. The simulator cannot move money.

## How it will work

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

The modular monolith keeps the workflow and transaction boundaries in one backend. The agent chooses which evidence to request. Python rules check eligibility and the action service controls writes.

| Layer | Planned technology |
| --- | --- |
| Dashboard | React, TypeScript, Vite, Tailwind CSS, shadcn/ui |
| API and persistence | Python, FastAPI, Pydantic, SQLAlchemy, Alembic, PostgreSQL |
| Investigation | LangGraph, LangChain, Gemini with Groq fallback |
| Retrieval | pypdf, local BGE embeddings, pgvector, BM25, reciprocal rank fusion |
| Verification | pytest and scenario-based evaluation |

## Development setup

Use VS Code connected to WSL2 Ubuntu with Python 3.12 and venv support. From the repository root, run the following commands to set up, test and start the backend.

```bash
cd backend
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m pip check
python -m pytest -q
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

In another WSL terminal, run `curl -i http://127.0.0.1:8000/health`. Expect HTTP 200 and `{"status":"ok"}`. Press Ctrl+C in the server terminal to stop Uvicorn. The health check needs no database, credentials or external services.

Declare runtime and development dependencies in `backend/pyproject.toml`. After editing them, regenerate the combined lockfile from `backend/` with the virtual environment active.

```bash
python -m piptools compile --extra dev --allow-unsafe --strip-extras --no-emit-index-url --no-emit-trusted-host --output-file requirements.txt pyproject.toml
```

To update an existing `backend/.venv`, activate it and run `python -m piptools sync requirements.txt` from `backend/`. This also removes packages that are no longer in the lockfile.

Keep credentials in ignored local configuration. Use synthetic data only.

## Roadmap and evaluation

M0–M2 establish the environment, linked banking records and one end-to-end investigation. M3–M6 add the scenario workflows, policy retrieval and approval handling. M7 measures reliability. M8 documents the demo and limitations.

The evaluation plan covers 25 scenarios plus safety and fallback cases. Measure task success against expected database outcomes, retrieval Recall@5 and MRR, and count unsafe or duplicate writes separately.

## Limits

This is a simulated employee workflow. It provides no live banking integration, settlement or compliance guarantee. Evidence support is limited to text and digital PDFs. Hosted model availability and the coverage of versioned policy sources can affect outcomes.

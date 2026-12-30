from typing import Annotated, Literal
from uuid import UUID

from fastapi import HTTPException, Depends, FastAPI, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

from starlette.concurrency import run_in_threadpool
from app.evidence.pdf import MAX_BYTES, Preview, preview
from app.investigations.clarification import Addition
from app.actions import business, workflow
from app.actions.contracts import Action, Conflict, Decision, Event, Unavailable
from app.db.session import get_engine
from app.investigations import service
from app.investigations.contracts import Complaint

app = FastAPI(title="DisputeIQ")
Database = Annotated[Engine, Depends(get_engine)]


class HealthResponse(BaseModel):
    status: Literal["ok"]


class InvestigationRequest(BaseModel, extra="forbid"):
    customer_id: UUID
    complaint: Complaint


@app.exception_handler(RequestValidationError)
@app.exception_handler(service.InvalidComplaint)
async def invalid_request(request: Request, error: Exception) -> JSONResponse:
    # Default validation errors can echo untrusted complaint text and extra fields.
    return JSONResponse({"detail": "Invalid request."}, status_code=422)


@app.exception_handler(service.NotFound)
async def not_found(request: Request, error: Exception) -> JSONResponse:
    return JSONResponse({"detail": "Record not found."}, status_code=404)


@app.exception_handler(Unavailable)
@app.exception_handler(SQLAlchemyError)
@app.exception_handler(ValidationError)
@app.exception_handler(service.PersistenceError)
async def unavailable(request: Request, error: Exception) -> JSONResponse:
    detail = {"detail": "Investigation data unavailable."}
    if isinstance(error, service.PersistenceError):
        detail["id"] = str(error.investigation_id)
    return JSONResponse(detail, status_code=503)


@app.get("/health")
def health() -> HealthResponse:
    return HealthResponse(status="ok")


@app.get("/customers")
def customers(db: Database, limit: int = Query(25, ge=1, le=100),
              offset: int = Query(0, ge=0, le=10000), search: str = "") -> list[service.CustomerOption]:
    return service.customers(db, limit, offset, search)


@app.post("/investigations", status_code=201, responses={500: {"model": service.InvestigationView}})
def investigate(body: InvestigationRequest, db: Database, response: Response) -> service.InvestigationView:
    if body.complaint.parent_id is not None:
        raise service.InvalidComplaint
    view = service.start_investigation(db, body.customer_id, body.complaint)
    response.headers["Location"] = f"/investigations/{view.id}"
    if view.execution_status == "failed":
        response.status_code = 500
    return view


@app.get("/investigations/{id}")
def investigation(id: UUID, db: Database) -> service.InvestigationView:
    return service.get_investigation(db, id)


@app.exception_handler(Conflict)
async def conflict(request: Request, error: Conflict) -> JSONResponse:
    return JSONResponse({"detail": "Action is stale or conflicts with the saved state."}, status_code=409)


@app.post("/actions/{id}/decision")
def decision(id: UUID, body: Decision, db: Database) -> Action:
    return workflow.decision(db, id, body)


@app.post("/investigations/{id}/run")
def recover(id: UUID, db: Database) -> Action | None:
    return workflow.run(db, id)


@app.get("/investigations/{id}/timeline")
def timeline(id: UUID, db: Database) -> list[Event]:
    return business.timeline(db, id)


@app.post("/investigations/{id}/clarifications", status_code=201)
def clarify(id: UUID, body: Addition, db: Database, response: Response) -> service.InvestigationView:
    view = service.continue_investigation(db, id, body)
    response.headers["Location"] = f"/investigations/{view.id}"
    if view.execution_status == "failed":
        response.status_code = 500
    return view


@app.post("/evidence/pdf")
async def pdf_preview(request: Request) -> Preview:
    if request.headers.get("content-type") != "application/pdf":
        raise HTTPException(415, "Expected a digital PDF.")
    data = bytearray()
    async for part in request.stream():
        if len(data) + len(part) > MAX_BYTES:
            raise HTTPException(413, "PDF exceeds 2 MiB.")
        data.extend(part)
    try:
        return await run_in_threadpool(preview, bytes(data))
    except ValueError:
        raise HTTPException(422, "Use a readable, unencrypted digital PDF of up to five pages with labelled fields.") from None

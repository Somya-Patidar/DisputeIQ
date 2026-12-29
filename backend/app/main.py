from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, FastAPI, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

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
              offset: int = Query(0, ge=0, le=10000)) -> list[service.CustomerOption]:
    return service.customers(db, limit, offset)


@app.post("/investigations", status_code=201, responses={500: {"model": service.InvestigationView}})
def investigate(body: InvestigationRequest, db: Database, response: Response) -> service.InvestigationView:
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

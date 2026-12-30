"""Exercise the picker SQL on a read-only PostgreSQL VALUES relation."""

from datetime import timedelta
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import DateTime, String, Uuid, column, values

from app.db.session import get_engine
from app.investigations import service
from app.main import app
from migrations.database import APP, guarded_connection

pytestmark = [pytest.mark.integration, pytest.mark.banking]


def key(i):
    return UUID(int=i)


@pytest.fixture
def client(monkeypatch):
    cutoff = service.M2_SNAPSHOT
    rows = [(key(i), "Asha Rao", cutoff) for i in range(14, 0, -1)]
    rows.extend([(key(15), "Zara O'Neil", cutoff), (key(16), "Asha Rao", cutoff + timedelta(seconds=1)),
                 (key(17), "Shop 50%_A/B", cutoff)])
    relation = values(column("customer_id", Uuid), column("full_name", String),
                      column("created_at", DateTime(timezone=True)), name="eligible").data(rows)
    monkeypatch.setattr(service, "Customer", relation.c)
    with guarded_connection(APP, test=True) as db:
        engine = db.engine.execution_options(postgresql_readonly=True)
        monkeypatch.setitem(app.dependency_overrides, get_engine, lambda: engine)
        with TestClient(app) as http:
            yield http


def test_search_before_pagination(client):
    first = client.get("/customers?limit=10").json()
    assert first == client.get("/customers?search=&limit=10").json()
    assert first == client.get("/customers?search=%20%20&limit=10").json()
    assert all(row["full_name"] == "Asha Rao" for row in first)
    for term in ("  aShA rAo ", "HA r"):
        results = client.get("/customers", params={"search": term, "limit": 10, "offset": 10}).json()
        assert results == [{"customer_id": str(key(i)), "full_name": "Asha Rao"} for i in range(11, 15)]
    for term in ("O'Neil", "  " + str(key(15)).upper() + "  "):
        assert client.get("/customers", params={"search": term}).json() == [
            {"customer_id": str(key(15)), "full_name": "Zara O'Neil"}]
    for term in ("%", "_", "A/B"):
        assert client.get("/customers", params={"search": term}).json() == [
            {"customer_id": str(key(17)), "full_name": "Shop 50%_A/B"}]


@pytest.mark.parametrize("term", ["absent", str(key(16)), str(key(999)), "00000000-0000",
                                  str(key(15)) + "-", "' OR 1=1 --", "\x00"])
def test_no_match_or_ineligible(client, term):
    response = client.get("/customers", params={"search": term})
    assert response.status_code == 200 and response.json() == []

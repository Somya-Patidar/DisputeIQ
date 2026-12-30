from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import UUID

import pytest
from alembic.script import ScriptDirectory
from alembic.util import CommandError
from sqlalchemy import DateTime, Numeric
from sqlalchemy.dialects.postgresql import JSONB

from app.db.base import Base
from app.db.models import BANKING_MODELS, BANKING_TABLES, SORTED_BANKING_TABLES, Investigation
from migrations.database import MIGRATOR, DatabaseGuardError
from migrations.schema import ACTION_REVISION, POLICY_TABLES, check_test_schema
from scripts.generation import load


def test_action_revision_requires_policy_tables_in_loader() -> None:
    db = Mock()
    result = db.exec_driver_sql.return_value
    result.one.return_value = ("127.0.0.1", 5432)
    names = (set(Base.metadata.tables) - POLICY_TABLES) | {"alembic_version"}
    result.all.return_value = [(name, MIGRATOR) for name in names]
    result.scalars.return_value.all.return_value = [ACTION_REVISION]
    db.scalar.return_value = False
    with patch.object(load, "verify_identity"), pytest.raises(DatabaseGuardError, match="Missing policy"):
        load._guard(db, MIGRATOR, test=False)


def test_investigation_mapping() -> None:
    table = Investigation.__table__
    assert len(Base.metadata.tables) == 20
    assert Base.metadata.tables["investigations"] is table
    assert Investigation not in BANKING_MODELS
    assert table.name not in BANKING_TABLES and table not in SORTED_BANKING_TABLES
    assert table.primary_key.columns.keys() == ["id"] and table.c.id.default.is_callable
    assert set(table.c.keys()) == {
        "id", "customer_id", "employee_id", "effective_at", "created_at", "completed_at",
        "execution_status", "complaint", "net_deduction", "outstanding_excess", "outcome", "failure_code",
    }
    assert {c.name for c in table.c if c.nullable} == {
        "completed_at", "net_deduction", "outstanding_excess", "outcome", "failure_code",
    }
    fk, = table.foreign_keys
    assert fk.parent.name == "customer_id" and fk.target_fullname == "customers.customer_id"
    assert fk.ondelete == "RESTRICT"
    for col in (table.c.id, table.c.customer_id, table.c.employee_id):
        assert col.type.python_type is UUID
    for col in (table.c.created_at, table.c.completed_at, table.c.effective_at):
        assert isinstance(col.type, DateTime) and col.type.timezone
    for col in (table.c.complaint, table.c.outcome):
        assert isinstance(col.type, JSONB) and col.type.none_as_null
    for col in (table.c.net_deduction, table.c.outstanding_excess):
        assert isinstance(col.type, Numeric) and col.type.python_type is Decimal
        assert col.type.precision is None and col.type.scale is None


def test_revision_chain() -> None:
    scripts = ScriptDirectory(str(Path(__file__).resolve().parents[2] / "migrations"))
    assert scripts.get_heads() == ["b62caf1106b2"]
    assert scripts.get_revision("b62caf1106b2").down_revision == "af52c7ea1012"
    assert scripts.get_revision("af52c7ea1012").down_revision == "7be19f04c2ad"
    assert scripts.get_revision("7be19f04c2ad").down_revision == "e493a27b19df"
    assert scripts.get_revision("e493a27b19df").down_revision == "bad661726a74"
    assert scripts.get_revision("bad661726a74").down_revision == "716314628ebb"


@pytest.mark.parametrize("revision, extra", [
    ("7be19f04c2ad", set(Base.metadata.tables) - set(BANKING_TABLES)),
    ("e493a27b19df", {"investigations", "policy_documents", "policy_sections", "policy_citations", "policy_chunks"}),
    (None, set()), ("716314628ebb", set()), ("bad661726a74", {"investigations"}),
])
def test_installed_schema_guard(revision: str | None, extra: set[str]) -> None:
    db = Mock()
    names = (set(BANKING_TABLES) | extra) if revision else set()
    result = db.exec_driver_sql.return_value
    result.all.return_value = [(name, MIGRATOR) for name in names | {"alembic_version"}]
    result.scalars.return_value = [revision] if revision else []
    db.scalar.return_value = None
    check_test_schema(db, downgrade=False)
    if revision:
        check_test_schema(db, downgrade=True)
        assert db.scalar.call_count == len(names)
        for name in names:
            db.exec_driver_sql.assert_any_call(
                f"LOCK TABLE public.{name} IN ACCESS EXCLUSIVE MODE NOWAIT"
            )


@pytest.mark.parametrize("change", ["extra", "missing", "owner", "unknown", "multiple", "mismatch"])
@pytest.mark.parametrize("downgrade", [True, False])
def test_refuse_schema_drift(change: str, downgrade: bool) -> None:
    db = Mock()
    owners = dict.fromkeys([*Base.metadata.tables, "alembic_version"], MIGRATOR)
    revisions = ["7be19f04c2ad"]
    if change == "extra":
        owners["extra_table"] = MIGRATOR
    elif change == "missing":
        owners.pop("customers")
    elif change == "owner":
        owners["investigations"] = "wrong_owner"
    elif change == "unknown":
        revisions = ["unknown"]
    elif change == "multiple":
        revisions.append("716314628ebb")
    else:
        revisions = ["716314628ebb"]
    db.exec_driver_sql.return_value.all.return_value = list(owners.items())
    db.exec_driver_sql.return_value.scalars.return_value = revisions
    with pytest.raises(CommandError):
        check_test_schema(db, downgrade=downgrade)

import subprocess
import sys
from decimal import Decimal
from pathlib import Path
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, Numeric, UniqueConstraint
from sqlalchemy.dialects.postgresql import dialect
from sqlalchemy.orm import configure_mappers
from sqlalchemy.schema import CreateIndex, CreateTable

from app.db import models
from app.db.base import Base

# First field is the primary key. A question mark denotes a nullable column.
COLUMNS = {
    "customers": "customer_id full_name created_at",
    "cards": "card_id customer_id last_four network card_type status issued_at",
    "merchants": "merchant_id merchant_name merchant_category_code? country_code",
    "transactions": (
        "transaction_id card_id merchant_id merchant_order_reference? amount currency "
        "channel processing_status response_code? initiated_at"
    ),
    "authorizations": (
        "authorization_id transaction_id authorization_code? amount status authorized_at? "
        "requested_at expires_at? released_at?"
    ),
    "clearing_records": (
        "clearing_id transaction_id authorization_id? network_reference? amount status "
        "received_at processed_at?"
    ),
    "reversals": (
        "reversal_id transaction_id authorization_id? clearing_id? amount status "
        "reason_code? initiated_at completed_at? failed_at?"
    ),
    "refunds": (
        "refund_id card_id transaction_id? refund_reference? amount currency status "
        "observed_at initiated_at? issuer_received_at? failed_at? failure_reason?"
    ),
    "ledger_entries": (
        "entry_id transaction_id? clearing_id? reversal_id? refund_id? direction amount posted_at"
    ),
    "disputes": (
        "dispute_id transaction_id dispute_reference category disputed_amount status "
        "opened_at due_at? closed_at?"
    ),
}


def test_application_registration() -> None:
    configure_mappers()
    # Complete application schema for revision 7be19f04c2ad.
    assert set(Base.metadata.tables) == set(COLUMNS) | {"action_proposals", "action_decisions", "action_audit_events",
        "registered_payments", "dispute_registrations", "investigations", "policy_documents", "policy_sections", "policy_citations", "policy_chunks"}
    assert {mapper.class_ for mapper in Base.registry.mappers} == {
        getattr(models, name) for name in models.__all__
    }


def test_model_registration_and_columns() -> None:
    tables = models.BANKING_TABLES
    assert set(tables) == set(COLUMNS)
    assert len(models.BANKING_MODELS) == len(tables) == 10
    assert sum(len(table.columns) for table in tables.values()) == 80
    assert {model.__table__ for model in models.BANKING_MODELS} == set(tables.values())
    assert set(models.BANKING_MODELS) <= {mapper.class_ for mapper in Base.registry.mappers}
    for name, spec in COLUMNS.items():
        table = tables[name]
        fields = spec.split()
        assert table.primary_key.columns.keys() == [fields[0]]
        assert table.c[fields[0]].default.is_callable
        assert {c.name: c.nullable for c in table.c} == {
            field.rstrip("?"): field.endswith("?") for field in fields
        }
        for column in table.c:
            if column.name.endswith("_id"):
                assert column.type.python_type is UUID
            elif column.name.endswith("_at"):
                assert isinstance(column.type, DateTime) and column.type.timezone
            elif column.name in {"amount", "disputed_amount"}:
                assert isinstance(column.type, Numeric)
                assert (column.type.precision, column.type.scale) == (14, 2)
                assert column.type.python_type is Decimal


def test_banking_order() -> None:
    ordered = models.SORTED_BANKING_TABLES
    assert [table.name for table in ordered] == [
        "customers", "merchants", "cards", "transactions", "authorizations",
        "disputes", "refunds", "clearing_records", "reversals", "ledger_entries",
    ]
    for index, table in enumerate(ordered):
        for fk in table.foreign_key_constraints:
            assert fk.referred_table in ordered[:index]


def test_operational_table_excluded() -> None:
    # Register before the model package and loader initialize their module constants.
    # A fresh interpreter keeps the extra table out of other tests and Alembic.
    root = Path(__file__).resolve().parents[3]
    code = """
import sys
from unittest.mock import Mock
from sqlalchemy import Column, ForeignKey, Table
sys.path.insert(0, "backend")
from app.db.base import Base
extra = Table("operational_probe", Base.metadata,
              Column("customer_id", ForeignKey("customers.customer_id"), primary_key=True))

from scripts.generation import load
from scripts.generation.dataset import generate_dataset
from scripts.generation.validate import fingerprint, validate

expected = set(sys.argv[1:])
assert set(Base.metadata.tables) == expected | {"action_proposals", "action_decisions", "action_audit_events",
        "registered_payments", "dispute_registrations", "investigations", "policy_documents", "policy_sections", "policy_citations", "policy_chunks", extra.name}
data = generate_dataset(seed=42, reference_time=load.CUTOFF, cases_per_scenario=1,
                        development_only=True)
assert set(data.banking) == expected
validate(data, reference_time=load.CUTOFF, cases_per_scenario=1)
fingerprint(data)
assert {table.name for table in load.TABLES} == expected
db = Mock()
db.scalar.return_value = 0
assert load.compare(db, {}) is False
assert {call.args[0].get_final_froms()[0].name for call in db.scalar.call_args_list} == expected

data.banking[extra.name] = []
for check in (fingerprint, lambda d: validate(d, reference_time=load.CUTOFF, cases_per_scenario=1)):
    try:
        check(data)
    except (ValueError, AssertionError):
        continue
    raise AssertionError("Unexpected operational table accepted")
"""
    subprocess.run([sys.executable, "-W", "error", "-c", code, *COLUMNS], cwd=root, check=True)


def test_foreign_keys_and_scope() -> None:
    links = set()
    for table in models.BANKING_TABLES.values():
        for fk in table.foreign_key_constraints:
            assert fk.ondelete == "RESTRICT"
            assert fk.match in (None, "SIMPLE")
            columns = tuple(fk.column_keys)
            assert columns == tuple(element.column.name for element in fk.elements)
            links.add((table.name, fk.referred_table.name, columns))

    auth = ("transaction_id", "authorization_id")
    clearing = ("transaction_id", "clearing_id")
    assert links == {
        ("cards", "customers", ("customer_id",)),
        ("transactions", "cards", ("card_id",)),
        ("transactions", "merchants", ("merchant_id",)),
        ("authorizations", "transactions", ("transaction_id",)),
        ("clearing_records", "transactions", ("transaction_id",)),
        ("clearing_records", "authorizations", auth),
        ("reversals", "transactions", ("transaction_id",)),
        ("reversals", "authorizations", auth),
        ("reversals", "clearing_records", clearing),
        ("refunds", "cards", ("card_id",)),
        ("refunds", "transactions", ("card_id", "transaction_id")),
        ("ledger_entries", "transactions", ("transaction_id",)),
        ("ledger_entries", "clearing_records", clearing),
        ("ledger_entries", "reversals", ("transaction_id", "reversal_id")),
        ("ledger_entries", "refunds", ("refund_id",)),
        ("disputes", "transactions", ("transaction_id",)),
    }


def test_unique_keys_and_indexes() -> None:
    tables = models.BANKING_TABLES.values()
    assert {
        (table.name, *constraint.columns.keys())
        for table in tables
        for constraint in table.constraints
        if isinstance(constraint, UniqueConstraint)
    } == {
        ("transactions", "card_id", "transaction_id"),
        ("authorizations", "transaction_id", "authorization_id"),
        ("clearing_records", "transaction_id", "clearing_id"),
        ("reversals", "transaction_id", "reversal_id"),
        ("disputes", "dispute_reference"),
    }
    indexes = [index for table in tables for index in table.indexes]
    assert len(indexes) == 7
    assert not any(index.unique for index in indexes)
    assert {(index.table.name, *index.columns.keys()) for index in indexes} == {
        ("cards", "customer_id"),
        ("transactions", "card_id", "initiated_at"),
        ("ledger_entries", "transaction_id"),
        ("ledger_entries", "refund_id"),
        ("refunds", "transaction_id"),
        ("refunds", "card_id", "refund_reference"),
        ("disputes", "transaction_id"),
    }


def test_postgresql_ddl_compiles_offline() -> None:
    postgres = dialect()
    names = set()
    for table in Base.metadata.sorted_tables:
        ddl = str(CreateTable(table).compile(dialect=postgres))
        assert f"CREATE TABLE {table.name}" in ddl
        for constraint in table.constraints:
            assert constraint.name and constraint.name not in names
            names.add(constraint.name)
            assert f"CONSTRAINT {constraint.name} " in ddl
        for index in table.indexes:
            sql = str(CreateIndex(index).compile(dialect=postgres))
            keyword = "CREATE UNIQUE INDEX" if index.unique else "CREATE INDEX"
            assert index.name and f"{keyword} {index.name} " in sql
            if index.name == "ix_action_proposals_current":
                assert index.unique and "WHERE status <> 'invalidated'" in sql


def test_money_and_source_checks() -> None:
    checks = {
        constraint.name: str(constraint.sqltext)
        for table in models.BANKING_TABLES.values()
        for constraint in table.constraints
        if isinstance(constraint, CheckConstraint)
    }
    assert len(checks) == 36
    for table in COLUMNS.keys() - {"customers", "merchants", "cards"}:
        field = "disputed_amount" if table == "disputes" else "amount"
        assert checks[f"ck_{table}_{field}"] == f"{field} > 0 AND {field} < 1000000000000"
    assert checks["ck_reversals_target"] == "num_nonnulls(authorization_id, clearing_id) = 1"
    assert checks["ck_ledger_entries_source"] == (
        "num_nonnulls(clearing_id, reversal_id, refund_id) = 1"
    )
    rules = checks["ck_ledger_entries_source_direction"]
    assert set(rules.split(" OR ")) == {
        "(clearing_id IS NOT NULL AND transaction_id IS NOT NULL AND direction = 'DEBIT')",
        "(reversal_id IS NOT NULL AND transaction_id IS NOT NULL AND direction = 'CREDIT')",
        "(refund_id IS NOT NULL AND transaction_id IS NULL AND direction = 'CREDIT')",
    }

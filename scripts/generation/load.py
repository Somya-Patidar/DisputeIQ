"""Provision the fixed development partition locally. Default to a read-only check."""

import argparse
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import Connection, create_engine, func, make_url, select, text
from sqlalchemy.pool import NullPool

from app.config import Settings
from app.db.models import SORTED_BANKING_TABLES
from migrations.database import APP, MIGRATOR, DatabaseGuardError, MigrationSettings, verify_identity
from migrations.schema import (
    M5_REVISION, APPROVAL_REVISION, CHECKPOINT_TABLES, ACTION_REVISION, ACTION_TABLES, BANKING_REVISION, INVESTIGATION_REVISION, POLICY_REVISION, POLICY_TABLES,
)

from .dataset import Dataset, generate_dataset
from .validate import fingerprint, validate

CUTOFF = datetime(2026, 1, 10, 12, 30, tzinfo=UTC)
OPTIONS = dict(reference_time=CUTOFF, cases_per_scenario=20, history_min=3, history_max=10)
# Pin the approved generator output, including partition membership and associations.
BASELINE = "0118b8be4a08b97f17a064a3bb97b979819a6e4f628aa3c0f21838b4c0ec7898"
TABLES = SORTED_BANKING_TABLES
Rows = dict[str, list[dict[str, object]]]


def approved_dataset() -> Dataset:
    """Offline only. Verify the complete baseline before selecting development data."""
    data = generate_dataset(seed=42, **OPTIONS)
    validate(data, **OPTIONS)
    if fingerprint(data) != BASELINE:
        raise DatabaseGuardError("Generated dataset differs from the reviewed baseline.")
    return data


def development_rows() -> Rows:
    data = approved_dataset()
    cases = {k: v for k, v in data.private.items() if v.partition == "development"}
    families = Counter(v.answer.scenario[0] for v in cases.values())
    if families != {"S": 128, "F": 128, "R": 144}:
        raise DatabaseGuardError("Unexpected development distribution.")

    bank = data.banking
    customers = {data.complaints[k].customer_id for k in cases}
    cards = {c.card_id for c in bank["cards"] if c.customer_id in customers}
    attempts = [t for t in bank["transactions"] if t.card_id in cards]
    transactions = {t.transaction_id for t in attempts}
    merchants = {t.merchant_id for t in attempts}
    refunds = {r.refund_id for r in bank["refunds"] if r.card_id in cards}
    # Refund postings have no direct transaction, even for matched purchases.
    selected = {
        "customers": [c for c in bank["customers"] if c.customer_id in customers],
        "cards": [c for c in bank["cards"] if c.card_id in cards],
        "merchants": [m for m in bank["merchants"] if m.merchant_id in merchants],
        "transactions": attempts,
        "refunds": [r for r in bank["refunds"] if r.refund_id in refunds],
        "ledger_entries": [e for e in bank["ledger_entries"]
                           if e.transaction_id in transactions or e.refund_id in refunds],
    }
    for name in ("authorizations", "clearing_records", "reversals", "disputes"):
        selected[name] = [r for r in bank[name] if r.transaction_id in transactions]
    expected = {
        "customers": 400, "cards": 400, "merchants": 12, "transactions": 3051,
        "authorizations": 3051, "clearing_records": 3059, "reversals": 80,
        "refunds": 143, "ledger_entries": 3202, "disputes": 16,
    }
    if {name: len(items) for name, items in selected.items()} != expected:
        raise DatabaseGuardError("Development counts differ from baseline.")
    return {
        table.name: [{c.key: getattr(row, c.key) for c in table.columns}
                     for row in selected[table.name]]
        for table in TABLES
    }


def _guard(db: Connection, role: str, *, test: bool) -> None:
    verify_identity(db, role, test=test)
    if db.exec_driver_sql("SELECT host(inet_server_addr()), inet_server_port()").one() != (
        "127.0.0.1", 5432
    ):
        raise DatabaseGuardError("Unexpected server.")
    db.execution_options(schema_translate_map={None: "public"})
    owners = dict(db.exec_driver_sql(
        "SELECT tablename, tableowner FROM pg_catalog.pg_tables WHERE schemaname='public'"
    ).all())
    required = {t.name for t in TABLES} | {"alembic_version"}
    if len(required) != 11 or any(owners.get(name) != MIGRATOR for name in required):
        raise DatabaseGuardError("Missing banking schema or unexpected owner.")
    if role == MIGRATOR:
        # Development may still be on the banking revision until its separate upgrade.
        expected = INVESTIGATION_REVISION if "investigations" in owners else BANKING_REVISION
        if test or (POLICY_TABLES | ACTION_TABLES).intersection(owners):
            expected = POLICY_REVISION
            if any(owners.get(name) != MIGRATOR for name in POLICY_TABLES):
                raise DatabaseGuardError("Missing policy tables or unexpected owner.")
        if test or ACTION_TABLES.intersection(owners):
            expected = ACTION_REVISION
            if any(owners.get(name) != MIGRATOR for name in ACTION_TABLES):
                raise DatabaseGuardError("Missing operational tables or unexpected owner.")
        if test or CHECKPOINT_TABLES.intersection(owners):
            if expected != ACTION_REVISION or any(owners.get(name) != MIGRATOR for name in CHECKPOINT_TABLES):
                raise DatabaseGuardError("Missing action or checkpoint tables or unexpected owner.")
            expected = APPROVAL_REVISION
        installed = db.exec_driver_sql("SELECT version_num FROM public.alembic_version").scalars().all()
        if expected == APPROVAL_REVISION and not test and installed == [M5_REVISION]:
            expected = M5_REVISION
        if installed != [expected]:
            raise DatabaseGuardError("Expected revision " + expected)
        if expected != BANKING_REVISION and owners.get("investigations") != MIGRATOR:
            raise DatabaseGuardError("Missing investigations table or unexpected owner.")
    if db.scalar(text("""
        SELECT has_schema_privilege('disputeiq_app', 'public', 'CREATE')
            OR has_table_privilege('disputeiq_app', 'public.alembic_version', 'SELECT')
            OR EXISTS (
                SELECT FROM pg_catalog.pg_class WHERE relnamespace = 'public'::regnamespace
                AND relname = ANY(:names) AND (
                    NOT has_table_privilege('disputeiq_app', oid, 'SELECT')
                    OR has_table_privilege('disputeiq_app', oid, 'INSERT,UPDATE,DELETE,TRUNCATE')
                )
            )
    """), {"names": [t.name for t in TABLES]}):
        raise DatabaseGuardError("Unexpected runtime privileges.")


def compare(db: Connection, rows: Rows) -> bool:
    """Return False only for a completely empty database. Reject all other drift."""
    counts = {t.name: db.scalar(select(func.count()).select_from(t)) for t in TABLES}
    if not any(counts.values()):
        return False
    for table in TABLES:
        name = table.name
        expected = rows[name]
        if counts[name] != len(expected):
            raise DatabaseGuardError(f"{name} has {counts[name]} rows, expected {len(expected)}.")
        pk, = table.primary_key.columns
        by_id = {row[pk.key]: row for row in expected}
        for actual in db.execute(select(table)).mappings():
            if by_id.get(actual[pk.key]) != dict(actual):
                raise DatabaseGuardError(f"Conflicting row in {name}.")
    return True


def verify_contents(db: Connection, rows: Rows) -> None:
    if not compare(db, rows):
        raise DatabaseGuardError("Banking tables are empty.")
    # Independent baseline from target expectations plus ordinary purchase amounts.
    totals = db.exec_driver_sql("""
        SELECT sum(e.amount) FILTER (WHERE e.direction='DEBIT'),
               sum(e.amount) FILTER (WHERE e.reversal_id IS NOT NULL),
               sum(e.amount) FILTER (WHERE e.refund_id IS NOT NULL),
               sum(e.amount) FILTER (WHERE e.refund_id IS NOT NULL AND r.transaction_id IS NULL),
               (SELECT sum(amount) FROM public.authorizations WHERE status='APPROVED')
        FROM public.ledger_entries e LEFT JOIN public.refunds r USING (refund_id)
    """).one()
    if totals != tuple(map(Decimal, ("7742165.40", "112428.68", "127516.49", "39496.90", "122732.57"))):
        raise DatabaseGuardError("Financial totals differ from baseline.")
    print("INR debits, reversal credits, refund credits, unmatched subset, holds:", *totals)


def provision(db: Connection, rows: Rows, *, test: bool, apply: bool) -> str:
    """Caller owns the transaction. Serialize writers while allowing ordinary reads."""
    _guard(db, MIGRATOR, test=test)
    if apply:
        names = ", ".join("public." + t.name for t in TABLES)
        db.exec_driver_sql("LOCK TABLE public.alembic_version IN SHARE MODE NOWAIT")
        db.exec_driver_sql(f"LOCK TABLE {names} IN SHARE ROW EXCLUSIVE MODE NOWAIT")
        _guard(db, MIGRATOR, test=test)
    if compare(db, rows):
        return "Exact match, no writes."
    if not apply:
        return "Dry run, all ten tables empty."
    for table in TABLES:
        db.execute(table.insert(), rows[table.name])
    verify_contents(db, rows)
    return "Inserted and verified development records."


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="Commit development banking rows")
    mode.add_argument("--verify", action="store_true", help="Require an exact match as disputeiq_app")
    args = parser.parse_args()
    role = APP if args.verify else MIGRATOR
    try:
        rows = development_rows()
        print("Seed 42,", CUTOFF.isoformat(), "20 per scenario, history 3–10")
        print("Validated 500 cases, selected 400 development (128 S, 128 F, 144 R).")
        print({name: len(items) for name, items in rows.items()})
        secret = Settings().database_url if args.verify else MigrationSettings().migration_database_url
        url = make_url(secret.get_secret_value())
        if (url.drivername != "postgresql+psycopg" or url.database != "disputeiq"
                or url.username != role or url.host != "127.0.0.1" or url.port != 5432 or url.query):
            raise DatabaseGuardError("Expected local development configuration for " + role)
        engine = create_engine(url, poolclass=NullPool, hide_parameters=True,
                               connect_args={"hostaddr": "127.0.0.1", "connect_timeout": 5})
        with engine.begin() as db:
            if not args.apply:
                db.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            if args.verify:
                _guard(db, APP, test=False)
                verify_contents(db, rows)
                result = "Exact match verified as disputeiq_app."
            else:
                result = provision(db, rows, test=False, apply=args.apply)
        print(result)
    except DatabaseGuardError as exc:
        raise SystemExit(str(exc)) from None
    except Exception as exc:
        raise SystemExit(f"Provisioning failed ({type(exc).__name__}). Check baseline, "
                         "configuration and database access or contention.") from None


if __name__ == "__main__":
    main()

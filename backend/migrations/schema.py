"""Check the installed test revision before Alembic changes any tables."""

from alembic.util import CommandError
from sqlalchemy import Connection, select

from app.db.base import Base
from app.db.models import BANKING_TABLES
from migrations.database import MIGRATOR

BANKING_REVISION = "716314628ebb"
INVESTIGATION_REVISION = "bad661726a74"
POLICY_REVISION = "e493a27b19df"
M5_REVISION = "af52c7ea1012"
APPROVAL_REVISION = "b62caf1106b2"
CHECKPOINT_TABLES = {"checkpoints", "checkpoint_migrations", "checkpoint_blobs", "checkpoint_writes"}
ACTION_REVISION = "7be19f04c2ad"
ACTION_TABLES = {"action_proposals", "action_decisions", "action_audit_events",
                 "dispute_registrations", "registered_payments"}
POLICY_TABLES = {"policy_documents", "policy_sections", "policy_chunks", "policy_citations"}


def check_test_schema(connection: Connection, *, downgrade: bool) -> None:
    owners = dict(connection.exec_driver_sql(
        "SELECT tablename, tableowner FROM pg_catalog.pg_tables WHERE schemaname = 'public'"
    ).all())
    if not owners and not downgrade:
        return  # Fresh test database.
    if owners.get("alembic_version") != MIGRATOR or set(owners.values()) != {MIGRATOR}:
        raise CommandError("Missing version table or unexpected test table owner.")
    connection.exec_driver_sql("LOCK TABLE public.alembic_version IN EXCLUSIVE MODE NOWAIT")
    revisions = tuple(connection.exec_driver_sql(
        "SELECT version_num FROM public.alembic_version"
    ).scalars())
    expected = {
        (): set(),
        (BANKING_REVISION,): set(BANKING_TABLES),
        (M5_REVISION,): set(Base.metadata.tables) | CHECKPOINT_TABLES,
        (APPROVAL_REVISION,): set(Base.metadata.tables) | CHECKPOINT_TABLES,
        (ACTION_REVISION,): set(BANKING_TABLES) | {"investigations"} | POLICY_TABLES | ACTION_TABLES,
        (POLICY_REVISION,): set(BANKING_TABLES) | {"investigations"} | POLICY_TABLES,
        (INVESTIGATION_REVISION,): set(BANKING_TABLES) | {"investigations"},
    }.get(revisions)
    if expected is None or set(owners) != expected | {"alembic_version"}:
        raise CommandError("Unexpected test revision or missing or unexpected tables.")
    if not downgrade:
        return
    if not expected:
        raise CommandError("No installed test revision to downgrade.")

    # Hold the locks through the DDL, including on tables retained by a partial downgrade.
    for name in sorted(expected & CHECKPOINT_TABLES):
        connection.exec_driver_sql(f"LOCK TABLE public.{name} IN ACCESS EXCLUSIVE MODE NOWAIT")
        if name != "checkpoint_migrations" and connection.exec_driver_sql(
            f"SELECT 1 FROM public.{name} LIMIT 1"
        ).first():
            raise CommandError("Refusing to downgrade stored checkpoints.")
    for table in Base.metadata.sorted_tables:
        if table.name not in expected:
            continue
        connection.exec_driver_sql(
            f"LOCK TABLE public.{table.name} IN ACCESS EXCLUSIVE MODE NOWAIT"
        )
        if connection.scalar(select(1).select_from(table).limit(1)):
            raise CommandError("Refusing to downgrade a populated test database.")

from pathlib import Path

from alembic import context
from alembic.util import CommandError
from pydantic import SecretStr, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import Connection, create_engine, make_url, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import NullPool

from app.db import models  # Register every banking table before comparison.
from app.db.base import Base

target_metadata = Base.metadata


class MigrationSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=Path(__file__).resolve().parents[2] / ".env.migrations",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )
    migration_database_url: SecretStr


def connect() -> Connection:
    try:
        url = make_url(MigrationSettings().migration_database_url.get_secret_value())
        if (
            url.drivername != "postgresql+psycopg"
            or url.database != "disputeiq"
            or url.username != "disputeiq_migrator"
        ):
            raise CommandError("Expected the DisputeIQ PostgreSQL migration identity.")
        return create_engine(
            url, poolclass=NullPool, connect_args={"connect_timeout": 5}
        ).connect()
    except (ValidationError, ValueError, SQLAlchemyError, OSError):
        raise CommandError("Check MIGRATION_DATABASE_URL and PostgreSQL access.") from None


def run_online() -> None:
    with connect() as connection, connection.begin():
        identity = connection.execute(
            text("SELECT current_database(), session_user, current_user, current_schema()")
        ).one()
        role = "disputeiq_migrator"
        if tuple(identity) != ("disputeiq", role, role, "public"):
            raise CommandError("Unexpected migration database, login, role or schema.")

        # On an empty database, compare without initializing alembic_version.
        options = {}
        if getattr(context.config.cmd_opts, "autogenerate", False):
            options["dont_mutate"] = True

        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            include_name=lambda name, kind, parents: (
                kind != "table" or name in target_metadata.tables
            ),
            **options,
        )
        context.run_migrations()


if context.is_offline_mode():
    context.configure(
        dialect_name="postgresql", target_metadata=target_metadata, literal_binds=True
    )
    with context.begin_transaction():
        context.run_migrations()
else:
    run_online()

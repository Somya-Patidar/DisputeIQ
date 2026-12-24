"""Guard connections used by Alembic and isolated PostgreSQL tests."""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from pydantic import SecretStr, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import Connection, URL, create_engine, make_url, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import NullPool

from app.config import Settings

MIGRATOR = "disputeiq_migrator"
APP = "disputeiq_app"
TEST_DATABASE = "disputeiq_test"


class MigrationSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=Path(__file__).resolve().parents[2] / ".env.migrations",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )
    migration_database_url: SecretStr


class DatabaseGuardError(RuntimeError):
    """A safe diagnostic without connection details."""


def target_url(source: URL, role: str, *, test: bool) -> URL:
    if (
        source.drivername != "postgresql+psycopg"
        or source.database != "disputeiq"
        or source.username != role
        or role not in (MIGRATOR, APP)
    ):
        raise DatabaseGuardError("Unexpected database, role or driver in configuration.")
    if not test:
        if role != MIGRATOR:
            raise DatabaseGuardError("Development migrations require the migrator.")
        return source
    # Reject alternate hosts, services and database overrides in URL parameters.
    if source.host != "127.0.0.1" or source.port != 5432 or source.query:
        raise DatabaseGuardError("Tests require local PostgreSQL on 127.0.0.1:5432.")
    return source.set(database=TEST_DATABASE)


def verify_identity(connection: Connection, role: str, *, test: bool) -> None:
    database = TEST_DATABASE if test else "disputeiq"
    identity = connection.execute(text("""
        SELECT current_database(), session_user, current_user, current_schema(),
               host(inet_server_addr()), inet_server_port()
    """)).one()
    if identity[:4] != (database, role, role, "public"):
        raise DatabaseGuardError("Unexpected database, login, role or schema.")
    if test and identity[4:] != ("127.0.0.1", 5432):
        raise DatabaseGuardError("Unexpected PostgreSQL test server.")


@contextmanager
def guarded_connection(role: str, *, test: bool) -> Iterator[Connection]:
    """Verify the same connection and transaction that will perform the work."""
    setting = "MIGRATION_DATABASE_URL" if role == MIGRATOR else "DATABASE_URL"
    database = TEST_DATABASE if test else "disputeiq"
    try:
        secret = (
            MigrationSettings().migration_database_url
            if role == MIGRATOR else Settings().database_url
        )
        url = target_url(make_url(secret.get_secret_value()), role, test=test)
        if url.database != database:
            raise DatabaseGuardError("Unexpected configured database.")
        # Pin the address even if libpq has a host address in the environment.
        options = {"hostaddr": "127.0.0.1"} if test else {}
        connection = create_engine(
            url, poolclass=NullPool, connect_args={"connect_timeout": 5, **options}
        ).connect()
    except (ValidationError, ValueError, SQLAlchemyError, OSError):
        raise DatabaseGuardError(f"Check {setting} and access to {database}.") from None

    with connection:
        verify_identity(connection, role, test=test)
        yield connection
        # Closing rolls back unless Alembic explicitly committed its work.

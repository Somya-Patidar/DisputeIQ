from alembic import command, context
from alembic.util import CommandError

from app.db import models  # Register all application mappings before comparison.
from app.db.base import Base
from migrations.database import MIGRATOR, DatabaseGuardError, guarded_connection
from migrations.schema import check_test_schema

target_metadata = Base.metadata


def run_online() -> None:
    args = context.get_x_argument()
    if args not in ([], ["target=test"]):
        raise CommandError("Unsupported target. Use -x target=test for disputeiq_test.")

    test = args == ["target=test"]
    cli = context.config.cmd_opts
    operation = cli.cmd[0] if cli and getattr(cli, "cmd", None) else None
    if operation is command.downgrade and not test:
        raise CommandError("Online downgrade requires -x target=test.")
    with guarded_connection(MIGRATOR, test=test) as connection:
        if test and operation in (command.upgrade, command.downgrade):
            check_test_schema(connection, downgrade=operation is command.downgrade)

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
        connection.commit()


if context.is_offline_mode():
    context.configure(
        dialect_name="postgresql", target_metadata=target_metadata, literal_binds=True
    )
    with context.begin_transaction():
        context.run_migrations()
else:
    try:
        run_online()
    except DatabaseGuardError as error:
        raise CommandError(str(error)) from None

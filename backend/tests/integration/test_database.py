from collections.abc import Iterator
from contextlib import contextmanager, nullcontext

import pytest
from pydantic import ValidationError
from sqlalchemy import Connection, text
from sqlalchemy.exc import SQLAlchemyError

from app.db.session import get_engine

pytestmark = pytest.mark.integration


@contextmanager
def database_connection() -> Iterator[Connection]:
    try:
        with get_engine().connect() as connection:
            yield connection
    except ValidationError:
        message = "Missing or invalid database configuration."
    except SQLAlchemyError as error:
        message = (
            f"PostgreSQL connection or query failed ({type(error).__name__}). "
            "Check the server, application credentials and pgvector installation."
        )
    else:
        return

    # Fail outside the handler so pytest cannot print the original driver exception.
    pytest.fail(message, pytrace=False)


def test_select_one() -> None:
    with database_connection() as connection:
        assert connection.scalar(text("SELECT 1")) == 1


def test_development_database_and_role() -> None:
    query = text("""
        SELECT current_database() = 'disputeiq',
               current_user = 'disputeiq_app',
               NOT rolsuper
        FROM pg_roles WHERE rolname = current_user
    """)
    with database_connection() as connection:
        database_ok, role_ok, restricted = connection.execute(query).one()
        assert database_ok, "Expected the disputeiq development database"
        assert role_ok, "Expected the disputeiq_app application role"
        assert restricted, "The application role must not be a superuser"


def test_vector_extension_installed() -> None:
    query = text("SELECT extversion FROM pg_extension WHERE extname = 'vector'")
    with database_connection() as connection:
        assert connection.scalar(query), "The vector extension is missing"


def test_vector_distance() -> None:
    query = text("SELECT '[1,2,3]'::vector <-> '[4,6,3]'::vector")
    with database_connection() as connection:
        assert connection.scalar(query) == 5.0


@pytest.mark.parametrize("exceptional_exit", [False, True], ids=["normal", "exception"])
def test_connection_returned_to_pool(exceptional_exit: bool) -> None:
    expected = (
        pytest.raises(RuntimeError, match="test exit")
        if exceptional_exit
        else nullcontext()
    )
    with expected:
        with database_connection() as connection:
            pool = connection.engine.pool
            checked_out = pool.checkedout()
            if exceptional_exit:
                raise RuntimeError("test exit")

    assert pool.checkedout() == checked_out - 1

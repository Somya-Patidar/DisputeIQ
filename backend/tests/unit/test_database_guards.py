from unittest.mock import Mock

import pytest
from sqlalchemy import URL, Connection

from migrations.database import APP, MIGRATOR, DatabaseGuardError, target_url, verify_identity

SOURCE = URL.create(
    "postgresql+psycopg", username=MIGRATOR, password="dummy@%value",
    host="127.0.0.1", port=5432, database="disputeiq",
)


def test_test_target_changes_only_database() -> None:
    assert target_url(SOURCE, MIGRATOR, test=False) == SOURCE
    for role in (MIGRATOR, APP):
        source = SOURCE.set(username=role)
        assert target_url(source, role, test=True) == source.set(database="disputeiq_test")


@pytest.mark.parametrize("source", [
    SOURCE.set(database="other"),
    SOURCE.set(username=APP),
    SOURCE.set(host="192.0.2.1"),
    SOURCE.set(port=5433),
    SOURCE.set(query={"host": "192.0.2.1"}),
    SOURCE.set(query={"dbname": "disputeiq"}),
])
def test_unsafe_source_rejected(source: URL) -> None:
    with pytest.raises(DatabaseGuardError):
        target_url(source, MIGRATOR, test=True)


@pytest.mark.parametrize(("index", "wrong"), [
    (0, "disputeiq"), (1, APP), (2, APP), (3, "other"), (4, "192.0.2.1"), (5, 5433),
])
def test_wrong_live_identity_rejected(index: int, wrong: str | int) -> None:
    connection = Mock(spec=Connection)
    identity = ["disputeiq_test", MIGRATOR, MIGRATOR, "public", "127.0.0.1", 5432]
    identity[index] = wrong
    connection.execute.return_value.one.return_value = tuple(identity)
    with pytest.raises(DatabaseGuardError):
        verify_identity(connection, MIGRATOR, test=True)

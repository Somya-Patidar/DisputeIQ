from pathlib import Path

import pytest
from pydantic import ValidationError

from app.config import Settings


def test_database_environment_overrides_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "DATABASE_URL=postgresql+psycopg://localhost/from_file\nFUTURE_KEY=unused\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("DATABASE_URL", raising=False)
    settings = Settings(_env_file=env_file)
    assert settings.database_url.get_secret_value().endswith("/from_file")

    url = "postgresql+psycopg://tester:dummy_marker@localhost/from_env"
    monkeypatch.setenv("DATABASE_URL", url)
    settings = Settings(_env_file=env_file)
    assert settings.database_url.get_secret_value() == url
    assert "dummy_marker" not in repr(settings)
    assert "dummy_marker" not in settings.model_dump_json()


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://tester:dummy_marker@localhost/db",
        "postgresql+psycopg2://tester:dummy_marker@localhost/db",
        "postgresql+psycopg://tester:dummy_marker@localhost:bad/db",
        "malformed-dummy_marker",
    ],
)
def test_invalid_database_url_is_redacted(
    url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATABASE_URL", url)
    with pytest.raises(ValidationError) as error:
        Settings(_env_file=None)

    assert "dummy_marker" not in str(error.value)
    assert "dummy_marker" not in repr(error.value.errors())
    assert "dummy_marker" not in error.value.json()

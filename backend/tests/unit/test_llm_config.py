import os
from pathlib import Path

import pytest
from pydantic import SecretStr, ValidationError

from app.config import LLMSettings


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "environ", {})


def test_defaults_without_credentials_or_database() -> None:
    root = Path(__file__).resolve().parents[3]
    assert LLMSettings.model_config["env_file"] == root / ".env"
    settings = LLMSettings(_env_file=None)
    assert settings.gemini_api_key is None
    assert settings.groq_api_key is None
    assert settings.model_dump() == {
        "gemini_model": "gemini-3.5-flash-lite",
        "groq_model": "openai/gpt-oss-20b",
        "llm_timeout_seconds": 30,
        "llm_max_retries": 1,
    }


def test_environment_overrides_file_and_ignores_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "DATABASE_URL=invalid\nGEMINI_API_KEY=file_dummy\nGROQ_API_KEY=file_dummy\n"
        "GEMINI_MODEL=file-model\nLLM_TIMEOUT_SECONDS=60\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GEMINI_API_KEY", "  env_dummy  ")
    monkeypatch.setenv("GROQ_API_KEY", "  ")
    monkeypatch.setenv("GEMINI_MODEL", " env-model ")
    settings = LLMSettings(_env_file=env_file)
    assert settings.gemini_api_key == SecretStr("env_dummy")
    assert settings.groq_api_key is None
    assert settings.gemini_model == "env-model"
    assert settings.llm_timeout_seconds == 60


@pytest.mark.parametrize("blank", ["", "  \t"])
def test_blank_credentials(blank: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", blank)
    monkeypatch.setenv("GROQ_API_KEY", blank)
    settings = LLMSettings(_env_file=None)
    assert settings.gemini_api_key is None
    assert settings.groq_api_key is None


def test_credentials_excluded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "dummy_google")
    monkeypatch.setenv("GROQ_API_KEY", "dummy_groq")
    settings = LLMSettings(_env_file=None)
    assert settings.gemini_api_key == SecretStr("dummy_google")
    assert settings.groq_api_key == SecretStr("dummy_groq")
    outputs = (
        repr(settings),
        str(settings),
        repr(settings.model_dump()),
        settings.model_dump_json(),
    )
    for output in outputs:
        assert "dummy_" not in output
        assert "api_key" not in output


@pytest.mark.parametrize(("timeout", "retries"), [(1, 0), (120, 3)])
def test_limits(timeout: int, retries: int, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", str(timeout))
    monkeypatch.setenv("LLM_MAX_RETRIES", str(retries))
    settings = LLMSettings(_env_file=None)
    assert settings.llm_timeout_seconds == timeout
    assert settings.llm_max_retries == retries


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("GEMINI_MODEL", ""),
        ("GEMINI_MODEL", "  "),
        ("GROQ_MODEL", ""),
        ("GROQ_MODEL", "  "),
        ("LLM_TIMEOUT_SECONDS", "0"),
        ("LLM_TIMEOUT_SECONDS", "121"),
        ("LLM_MAX_RETRIES", "-1"),
        ("LLM_MAX_RETRIES", "4"),
        ("LLM_MAX_RETRIES", "1.5"),
    ],
)
def test_invalid_settings_redact_credentials(
    name: str, value: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "dummy_google")
    monkeypatch.setenv("GROQ_API_KEY", "dummy_groq")
    monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError) as error:
        LLMSettings(_env_file=None)
    assert [item["loc"] for item in error.value.errors()] == [(name.lower(),)]
    assert "dummy_" not in str(error.value)
    assert "dummy_" not in repr(error.value.errors())
    assert "dummy_" not in error.value.json()


def test_malformed_credentials_are_redacted() -> None:
    with pytest.raises(ValidationError) as error:
        LLMSettings(
            _env_file=None,
            gemini_api_key=["dummy_google"],
            groq_api_key={"key": "dummy_groq"},
        )
    assert {item["loc"] for item in error.value.errors()} == {
        ("gemini_api_key",),
        ("groq_api_key",),
    }
    assert "dummy_" not in str(error.value)
    assert "dummy_" not in repr(error.value.errors())
    assert "dummy_" not in error.value.json()

from pathlib import Path

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError


class _RootSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=Path(__file__).resolve().parents[2] / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )


class LLMSettings(_RootSettings):
    gemini_api_key: SecretStr | None = Field(default=None, repr=False, exclude=True)
    groq_api_key: SecretStr | None = Field(default=None, repr=False, exclude=True)
    gemini_model: str = "gemini-3.5-flash-lite"
    groq_model: str = "openai/gpt-oss-20b"
    llm_timeout_seconds: int = Field(default=30, ge=1, le=120)
    llm_max_retries: int = Field(default=1, ge=0, le=3)

    @field_validator("gemini_api_key", "groq_api_key", mode="before")
    @classmethod
    def normalize_credential(cls, value: object) -> object:
        if isinstance(value, SecretStr):
            value = value.get_secret_value()
        if value is None or isinstance(value, str):
            return SecretStr(value.strip()) if value and value.strip() else None
        # Retain a type error without exposing the input in structured errors.
        return {"error": "Expected a string"}

    @field_validator("gemini_model", "groq_model")
    @classmethod
    def validate_model_name(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Model name cannot be blank")
        return value.strip()


class Settings(_RootSettings):
    database_url: SecretStr = Field(repr=False, exclude=True)

    @model_validator(mode="before")
    @classmethod
    def mask_database_url(cls, values: object) -> object:
        # Structured validation errors retain the field's original input.
        if isinstance(values, dict) and isinstance(values.get("database_url"), str):
            return {**values, "database_url": SecretStr(values["database_url"])}
        return values

    @field_validator("database_url")
    @classmethod
    def validate_database_url(cls, value: SecretStr) -> SecretStr:
        try:
            url = make_url(value.get_secret_value())
        except (ArgumentError, ValueError):
            raise ValueError("Invalid database URL") from None
        if url.drivername != "postgresql+psycopg":
            raise ValueError("The database driver must be postgresql+psycopg")
        return value

"""Typed application settings, read from the environment or a ``.env`` file.

Every setting is declared here and documented in ``.env.example``; the two are
kept in sync by ``tests/test_config.py``. Secrets are ``SecretStr`` values so a
stray ``print(settings)`` or log line cannot leak them (NFR-3).

Manual check::

    uv run python -m app.config

Prints the Python version and a table of every setting, with secrets shown as
``***``. A missing or invalid setting exits with status 2 and names it.
"""

from __future__ import annotations

import platform
import sys
from typing import Annotated, Any

from pydantic import Field, SecretStr, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

ENV_FILE = ".env"

# USD per 1M tokens (input, output) for the default models (FR-29).
# MODEL_PRICES entries are merged over these.
DEFAULT_MODEL_PRICES: dict[str, tuple[float, float]] = {
    "openai:gpt-4o-mini": (0.15, 0.60),
    "openai:text-embedding-3-large": (0.13, 0.0),
}


class ConfigError(RuntimeError):
    """Settings could not be loaded; the message names the offending fields."""


class Settings(BaseSettings):
    """All runtime configuration. Environment variables win over ``.env``."""

    model_config = SettingsConfigDict(
        env_file=ENV_FILE,
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # GitLab (FR-2, FR-3, FR-7, FR-23)
    gitlab_url: str
    gitlab_token: SecretStr
    gitlab_webhook_secret: SecretStr
    gitlab_project_allowlist: Annotated[list[str], NoDecode] = []
    webhook_tolerance_seconds: int = Field(300, gt=0)

    # Infrastructure (FR-25)
    database_url: SecretStr
    redis_url: str = "redis://localhost:56379/0"

    # Models (FR-23, FR-29)
    chat_model: str = "openai:gpt-4o-mini"
    chat_api_key: SecretStr | None = None
    chat_base_url: str | None = None
    embedding_model: str = "openai:text-embedding-3-large"
    embedding_api_key: SecretStr | None = None
    embedding_base_url: str | None = None
    embedding_dimensions: int = Field(256, gt=0)
    embedding_request_dimensions: bool = True
    # JSON: {"provider:model": [usd_per_1m_input, usd_per_1m_output]}; 0 is valid.
    model_prices: dict[str, tuple[float, float]] = DEFAULT_MODEL_PRICES
    # One specialist attempt (FR-11); long answers on a big context take minutes.
    llm_timeout_seconds: float = Field(300, gt=0)

    # Review behaviour (FR-8, FR-12, FR-14, FR-17, FR-22)
    max_diff_lines: int = Field(2000, gt=0)
    min_finding_confidence: float = Field(0.5, ge=0, le=1)
    hitl_confidence_threshold: float = Field(0.7, ge=0, le=1)
    auto_publish: bool = False
    # False: the bot writes nothing on MRs (FR-38): no findings, summaries or status notes.
    publish_enabled: bool = True
    daily_budget_usd: float = Field(10.0, ge=0)
    retrieval_top_k: int = Field(8, gt=0)

    # Code graph (FR-18, FR-37)
    grode_timeout_seconds: int = Field(300, gt=0)
    archive_max_bytes: int = Field(200 * 1024 * 1024, gt=0)

    # Review context (FR-17, FR-34)
    max_context_tokens: int = Field(32000, gt=0)
    context_max_callers: int = Field(5, ge=0)
    context_file_max_bytes: int = Field(20000, ge=0)

    @field_validator("gitlab_url")
    @classmethod
    def _gitlab_url_has_scheme(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        if not value.startswith(("http://", "https://")):
            raise ValueError("must start with http:// or https://")
        return value

    @field_validator("database_url", mode="before")
    @classmethod
    def _database_url_has_scheme(cls, value: Any) -> Any:
        raw = value.get_secret_value() if isinstance(value, SecretStr) else str(value)
        if not raw.startswith(("postgres://", "postgresql://")):
            raise ValueError("must start with postgres:// or postgresql://")
        return value

    @field_validator("gitlab_project_allowlist", mode="before")
    @classmethod
    def _split_allowlist(cls, value: Any) -> Any:
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        return value

    @field_validator("chat_api_key", "embedding_api_key", mode="before")
    @classmethod
    def _empty_secret_is_unset(cls, value: Any) -> Any:
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("chat_base_url", "embedding_base_url", mode="before")
    @classmethod
    def _empty_url_is_unset(cls, value: Any) -> Any:
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("model_prices", mode="before")
    @classmethod
    def _merge_default_prices(cls, value: Any) -> Any:
        if isinstance(value, dict):
            return {**DEFAULT_MODEL_PRICES, **value}
        return value

    @field_validator("model_prices")
    @classmethod
    def _prices_not_negative(
        cls, value: dict[str, tuple[float, float]]
    ) -> dict[str, tuple[float, float]]:
        negative = [model for model, price in value.items() if min(price) < 0]
        if negative:
            raise ValueError(f"negative price for {', '.join(negative)}")
        return value

    @model_validator(mode="after")
    def _configured_models_are_priced(self) -> "Settings":
        # Refuse to start rather than run an unmetered model (FR-29, AC-23).
        unpriced = [
            model
            for model in (self.chat_model, self.embedding_model)
            if model not in self.model_prices
        ]
        if unpriced:
            raise ValueError(
                f"no price in MODEL_PRICES for {', '.join(unpriced)}"
                " (add it, 0 is valid for self-hosted models)"
            )
        return self

    def redacted(self) -> list[tuple[str, str]]:
        """``(ENV_NAME, display_value)`` pairs safe to print or log."""
        rows: list[tuple[str, str]] = []
        for name in type(self).model_fields:
            value = getattr(self, name)
            if isinstance(value, SecretStr):
                shown = "***" if value.get_secret_value() else "(unset)"
            elif value is None:
                shown = "(unset)"
            elif isinstance(value, bool):
                shown = "true" if value else "false"
            elif isinstance(value, list):
                shown = ", ".join(value) if value else "(empty)"
            elif isinstance(value, dict):
                shown = ", ".join(f"{k}={list(v)}" for k, v in value.items())
            else:
                shown = str(value)
            rows.append((name.upper(), shown))
        return rows


def load_settings(**overrides: Any) -> Settings:
    """Build :class:`Settings`, turning validation errors into ``ConfigError``."""
    try:
        return Settings(**overrides)
    except ValidationError as exc:
        missing: list[str] = []
        problems: list[str] = []
        for error in exc.errors():
            field = str(error["loc"][0]).upper() if error["loc"] else "MODEL_PRICES"
            if error["type"] == "missing":
                missing.append(field)
            else:
                problems.append(f"{field}: {error['msg']}")
        lines = ["configuration error:"]
        if missing:
            lines.append(f"  missing required setting(s): {', '.join(missing)}")
            lines.append("  copy .env.example to .env and fill them in, or export them.")
        lines.extend(f"  {problem}" for problem in problems)
        raise ConfigError("\n".join(lines)) from None


def format_settings(settings: Settings) -> str:
    rows = settings.redacted()
    width = max(len(name) for name, _ in rows)
    return "\n".join(f"{name:<{width}}  {value}" for name, value in rows)


def main() -> int:
    print(f"Python {platform.python_version()} ({platform.python_implementation()})")
    try:
        settings = load_settings()
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return 2
    print(format_settings(settings))
    return 0


if __name__ == "__main__":
    sys.exit(main())

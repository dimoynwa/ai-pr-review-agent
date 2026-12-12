"""Shared offline fixtures. Nothing here touches the network or a real ``.env``."""

from __future__ import annotations

import pytest

from app.config import Settings
from tests.fakes import FakeGitLab, FakeLLM

REQUIRED_SETTINGS = {
    "gitlab_url": "https://gitlab.example.com",
    "gitlab_token": "test-token",
    "gitlab_webhook_secret": "whsec_test-secret",
    "database_url": "postgresql://postgres:postgres@localhost:55432/test",
}


@pytest.fixture(autouse=True)
def _clear_settings_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep ambient shell variables from changing test results."""
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)


@pytest.fixture
def settings() -> Settings:
    return Settings(_env_file=None, **REQUIRED_SETTINGS)


@pytest.fixture
def fake_llm() -> FakeLLM:
    return FakeLLM()


@pytest.fixture
def fake_gitlab() -> FakeGitLab:
    return FakeGitLab()

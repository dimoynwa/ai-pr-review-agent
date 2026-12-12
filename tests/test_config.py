"""Configuration contract: defaults, env/.env loading, redaction, docs parity."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from app.config import ConfigError, Settings, format_settings, load_settings, main
from tests.conftest import REQUIRED_SETTINGS

ROOT = Path(__file__).resolve().parents[1]


def make_settings(**overrides: object) -> Settings:
    return Settings(_env_file=None, **{**REQUIRED_SETTINGS, **overrides})


def example_keys() -> set[str]:
    keys = set()
    for line in (ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            keys.add(line.split("=", 1)[0].strip())
    return keys


def test_defaults_match_spec() -> None:
    settings = make_settings()
    assert settings.webhook_tolerance_seconds == 300
    assert settings.embedding_dimensions == 256
    assert settings.embedding_request_dimensions is True
    assert settings.max_diff_lines == 2000
    assert settings.min_finding_confidence == 0.5
    assert settings.hitl_confidence_threshold == 0.7
    assert settings.auto_publish is False
    assert settings.daily_budget_usd == 10.0
    assert settings.retrieval_top_k == 8
    assert settings.gitlab_project_allowlist == []
    assert settings.redis_url == "redis://localhost:56379/0"


def test_allowlist_parses_comma_separated_values() -> None:
    settings = make_settings(gitlab_project_allowlist=" group/a , 123 ,, group/b ")
    assert settings.gitlab_project_allowlist == ["group/a", "123", "group/b"]


def test_environment_overrides_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMBEDDING_DIMENSIONS", "768")
    monkeypatch.setenv("AUTO_PUBLISH", "true")
    monkeypatch.setenv("GITLAB_PROJECT_ALLOWLIST", "group/a,group/b")
    settings = Settings(_env_file=None, **REQUIRED_SETTINGS)
    assert settings.embedding_dimensions == 768
    assert settings.auto_publish is True
    assert settings.gitlab_project_allowlist == ["group/a", "group/b"]


def test_dotenv_file_is_read(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "GITLAB_URL=https://gitlab.internal\n"
        "GITLAB_TOKEN=from-dotenv\n"
        "GITLAB_WEBHOOK_SECRET=whsec_from-dotenv\n"
        "DATABASE_URL=postgresql://postgres:postgres@db:5432/app\n"
        "AUTO_PUBLISH=true\n",
        encoding="utf-8",
    )
    settings = Settings(_env_file=env_file)
    assert settings.gitlab_url == "https://gitlab.internal"
    assert settings.auto_publish is True


def test_secrets_are_redacted_in_table_and_repr() -> None:
    settings = make_settings(
        gitlab_token="super-secret-token",
        gitlab_webhook_secret="whsec_super-secret",
        database_url="postgresql://user:db-password@db:5432/app",
        chat_api_key="sk-chat-secret",
    )
    table = format_settings(settings)
    assert "***" in table
    assert "GITLAB_TOKEN" in table
    for secret in (
        "super-secret-token",
        "whsec_super-secret",
        "db-password",
        "sk-chat-secret",
    ):
        assert secret not in table
        assert secret not in repr(settings)


def test_missing_required_settings_are_named() -> None:
    with pytest.raises(ConfigError) as error:
        load_settings(_env_file=None)
    message = str(error.value)
    for field in ("GITLAB_URL", "GITLAB_TOKEN", "GITLAB_WEBHOOK_SECRET", "DATABASE_URL"):
        assert field in message
    assert ".env.example" in message


def test_invalid_setting_is_named() -> None:
    with pytest.raises(ConfigError) as error:
        load_settings(_env_file=None, **{**REQUIRED_SETTINGS, "embedding_dimensions": 0})
    assert "EMBEDDING_DIMENSIONS" in str(error.value)


def test_module_exits_2_and_names_missing_variable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)  # no .env here
    assert main() == 2
    assert "GITLAB_TOKEN" in capsys.readouterr().err


def test_env_example_documents_every_setting() -> None:
    documented = example_keys()
    declared = {name.upper() for name in Settings.model_fields}
    assert documented == declared


def test_env_example_is_loadable(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text((ROOT / ".env.example").read_text(encoding="utf-8"), encoding="utf-8")
    settings = Settings(_env_file=env_file)
    assert settings.chat_api_key is None
    assert settings.chat_base_url is None


def test_dotenv_is_gitignored_and_example_is_not() -> None:
    ignored = subprocess.run(
        ["git", "check-ignore", "--quiet", ".env"], cwd=ROOT, check=False
    )
    committed = subprocess.run(
        ["git", "check-ignore", "--quiet", ".env.example"], cwd=ROOT, check=False
    )
    assert ignored.returncode == 0, ".env must be gitignored (NFR-3)"
    assert committed.returncode == 1, ".env.example must stay committed"


def test_fake_llm_and_gitlab_run_offline(fake_llm, fake_gitlab) -> None:
    reply = fake_llm.invoke([{"role": "user", "content": "review this diff"}])
    assert reply.content == "fake response"
    assert fake_llm.calls == [[{"role": "user", "content": "review this diff"}]]
    assert fake_gitlab.get("/projects/1/merge_requests/2") == {}
    assert fake_gitlab.calls == [("GET", "/projects/1/merge_requests/2", {})]

"""Tests for the settings: where the secrets come from, and that they never show."""

from __future__ import annotations

import os
from decimal import Decimal
from pathlib import Path

import pytest

from ci_agent.settings import SettingsError, load_settings

GITHUB_TOKEN = "github_pat_settings_test_0123456789"
ANTHROPIC_KEY = "sk-ant-settings-test-0123456789"


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for variable in ("CI_AGENT_GITHUB_TOKEN", "CI_AGENT_ANTHROPIC_API_KEY"):
        monkeypatch.delenv(variable, raising=False)


def write_env(tmp_path: Path, text: str) -> Path:
    env_file = tmp_path / ".env"
    env_file.write_bytes(text.encode("utf-8"))
    return env_file


def test_secrets_are_read_from_the_env_file(tmp_path: Path) -> None:
    env_file = write_env(
        tmp_path,
        f"CI_AGENT_GITHUB_TOKEN={GITHUB_TOKEN}\nCI_AGENT_ANTHROPIC_API_KEY={ANTHROPIC_KEY}\n",
    )
    settings = load_settings(env_file)
    assert settings.github_token().get_secret_value() == GITHUB_TOKEN
    assert settings.anthropic_api_key().get_secret_value() == ANTHROPIC_KEY


def test_the_env_file_is_not_exported_to_child_processes(tmp_path: Path) -> None:
    load_settings(write_env(tmp_path, f"CI_AGENT_GITHUB_TOKEN={GITHUB_TOKEN}\n"))
    assert "CI_AGENT_GITHUB_TOKEN" not in os.environ


def test_the_environment_is_read_too(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CI_AGENT_GITHUB_TOKEN", GITHUB_TOKEN)
    assert load_settings(None).github_token().get_secret_value() == GITHUB_TOKEN
    assert load_settings(tmp_path / "missing.env").github_token().get_secret_value() == GITHUB_TOKEN


def test_the_generic_variables_are_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    # Other programs (the Anthropic SDK by default, gh) read these: the agent must never take its
    # secrets from them.
    monkeypatch.setenv("ANTHROPIC_API_KEY", ANTHROPIC_KEY)
    monkeypatch.setenv("GITHUB_TOKEN", GITHUB_TOKEN)
    monkeypatch.setenv("GH_TOKEN", GITHUB_TOKEN)
    settings = load_settings(None)
    with pytest.raises(SettingsError, match="CI_AGENT_ANTHROPIC_API_KEY is missing"):
        settings.anthropic_api_key()
    with pytest.raises(SettingsError, match="CI_AGENT_GITHUB_TOKEN is missing"):
        settings.github_token()


def test_a_blank_secret_counts_as_missing(tmp_path: Path) -> None:
    settings = load_settings(write_env(tmp_path, "CI_AGENT_GITHUB_TOKEN=   \n"))
    with pytest.raises(SettingsError, match=r"set it in \.env"):
        settings.github_token()


def test_other_variables_in_the_env_file_are_ignored(tmp_path: Path) -> None:
    env_file = write_env(tmp_path, f"SOMETHING_ELSE=1\nCI_AGENT_GITHUB_TOKEN={GITHUB_TOKEN}\n")
    assert load_settings(env_file).github_token().get_secret_value() == GITHUB_TOKEN


def test_the_secrets_never_show(tmp_path: Path) -> None:
    env_file = write_env(
        tmp_path,
        f"CI_AGENT_GITHUB_TOKEN={GITHUB_TOKEN}\nCI_AGENT_ANTHROPIC_API_KEY={ANTHROPIC_KEY}\n",
    )
    settings = load_settings(env_file)
    for shown in (repr(settings), str(settings), settings.model_dump_json()):
        assert GITHUB_TOKEN not in shown
        assert ANTHROPIC_KEY not in shown


@pytest.mark.parametrize("value", ["lots-of-money", "0.000", "-5.25"])
def test_an_invalid_value_is_reported_without_it(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("CI_AGENT_BUDGET_USD", value)
    with pytest.raises(SettingsError, match="CI_AGENT_BUDGET_USD") as caught:
        load_settings(None)
    assert value not in str(caught.value)


def test_the_settings_cannot_be_changed() -> None:
    settings = load_settings(None)
    with pytest.raises(ValueError, match="frozen"):
        settings.ci_agent_github_token = settings.ci_agent_anthropic_api_key


def test_the_example_env_file_caps_the_budget_at_10_dollars(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CI_AGENT_BUDGET_USD", raising=False)
    example = Path(__file__).parent.parent / ".env.example"
    assert load_settings(example).ci_agent_budget_usd == Decimal(10)

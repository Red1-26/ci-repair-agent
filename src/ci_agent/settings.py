"""Settings: the one place where the agent reads its configuration and its secrets.

Values come from environment variables and from the git-ignored ``.env`` file. pydantic-settings
reads ``.env`` without exporting it to ``os.environ``, so the secrets never reach child processes:
neither the Docker containers of ADR-0002 nor any other command. Secrets are ``SecretStr``:
printing or logging the settings shows ``**********`` instead of their value.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from pydantic import Field, SecretStr, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_ENV_FILE = Path(".env")


class SettingsError(Exception):
    """The configuration is missing or invalid. The message never contains a secret value."""


class Settings(BaseSettings):
    """Configuration read from the environment and ``.env``. Build it with ``load_settings``."""

    model_config = SettingsConfigDict(
        env_file=DEFAULT_ENV_FILE,
        env_file_encoding="utf-8",
        # Other tools' variables, in the environment or in .env, are none of the agent's business.
        extra="ignore",
        frozen=True,
        # Never echo raw values, secrets included, in validation errors.
        hide_input_in_errors=True,
    )

    # The agent's own key, passed explicitly to the Anthropic client: never ANTHROPIC_API_KEY,
    # the generic variable that other programs read by default (project rules).
    ci_agent_anthropic_api_key: SecretStr = SecretStr("")
    # A fine-grained personal access token, read-only: Actions and Contents (project rules, rule 3).
    # Not GITHUB_TOKEN or GH_TOKEN, which the gh command reads.
    ci_agent_github_token: SecretStr = SecretStr("")
    # The total the agent may spend on Claude, all repairs together, in US dollars (spend.py).
    ci_agent_budget_usd: Decimal = Field(default=Decimal(20), gt=0)

    def github_token(self) -> SecretStr:
        """The GitHub token, or ``SettingsError`` if it is missing."""
        return _required(self.ci_agent_github_token, "CI_AGENT_GITHUB_TOKEN")

    def anthropic_api_key(self) -> SecretStr:
        """The agent's Anthropic key, or ``SettingsError`` if it is missing."""
        return _required(self.ci_agent_anthropic_api_key, "CI_AGENT_ANTHROPIC_API_KEY")


def _required(secret: SecretStr, variable: str) -> SecretStr:
    if not secret.get_secret_value().strip():
        raise SettingsError(f"{variable} is missing or empty: set it in .env (see .env.example)")
    return secret


def load_settings(env_file: Path | None = DEFAULT_ENV_FILE) -> Settings:
    """Read the settings, or raise ``SettingsError`` with a message that shows no secret.

    ``env_file=None`` reads the environment only.
    """
    try:
        # _env_file is a documented pydantic-settings option that the generated signature lacks.
        return Settings(_env_file=env_file)  # pyright: ignore[reportCallIssue]
    except ValidationError as error:
        # ``from None``: the original error must not be chained into tracebacks or logs.
        raise SettingsError(_describe(error)) from None


def _describe(error: ValidationError) -> str:
    lines = ["Invalid settings (see .env.example):"]
    for detail in error.errors(include_url=False, include_input=False):
        variable = "_".join(str(part) for part in detail["loc"]).upper()
        lines.append(f"- {variable}: {detail['msg']}" if variable else f"- {detail['msg']}")
    return "\n".join(lines)

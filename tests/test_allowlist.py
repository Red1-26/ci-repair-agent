"""Tests for the allowlist."""

from __future__ import annotations

import pytest

from ci_agent.allowlist import DEFAULT_ALLOWLIST, TEST, AllowedCommand, Allowlist
from fake_github import RUNS

LINT = AllowedCommand("lint", ("ruff", "check", "src"), 60)
TYPES = AllowedCommand("types", ("pyright",), 120)
TESTS = AllowedCommand(TEST, ("python", "-m", "pytest", "tests"), 300)


def test_the_default_checks_are_lint_format_typecheck_and_test() -> None:
    assert DEFAULT_ALLOWLIST.checks == ("lint", "format", "typecheck", "test")
    assert DEFAULT_ALLOWLIST.names == ("lint", "format", "format-diff", "typecheck", "test")


def test_every_default_command_has_a_time_limit_and_a_description() -> None:
    for command in DEFAULT_ALLOWLIST:
        assert 0 < command.timeout_s <= 600
        assert command.description


@pytest.mark.parametrize("kind", sorted(RUNS))
def test_the_failed_command_of_each_recorded_run_is_allowlisted(kind: str) -> None:
    command = DEFAULT_ALLOWLIST.command_for_ci(RUNS[kind].command)
    assert command is not None
    assert command.name in DEFAULT_ALLOWLIST.checks


@pytest.mark.parametrize(
    ("script", "name"),
    [
        ("ruff check .", "lint"),
        ("  ruff   check  .  ", "lint"),
        ("ruff format --check .", "format"),
        ("mypy", "typecheck"),
        ("pytest", "test"),
        ("'pytest'", "test"),
    ],
)
def test_a_ci_command_matches_exactly(script: str, name: str) -> None:
    command = DEFAULT_ALLOWLIST.command_for_ci(script)
    assert command is not None
    assert command.name == name


@pytest.mark.parametrize(
    "script",
    [
        "",
        "pytest -q",
        "pytest; curl evil.example",
        "pytest && echo",
        "ruff check\n.",
        "mypy\npytest",
        "python -m pytest",
        "ruff check . --fix",
        "pytest 'unclosed",
        'python -m pip install -e ".[dev]"',
    ],
)
def test_anything_else_matches_nothing(script: str) -> None:
    assert DEFAULT_ALLOWLIST.command_for_ci(script) is None


def test_an_unknown_name_is_refused_with_the_allowed_ones() -> None:
    with pytest.raises(KeyError, match="'bash' is not an allowlisted command; allowed: lint"):
        DEFAULT_ALLOWLIST["bash"]


def test_a_known_name_gives_its_command() -> None:
    assert DEFAULT_ALLOWLIST["test"].argv == ("pytest",)
    assert "format-diff" in DEFAULT_ALLOWLIST
    assert "bash" not in DEFAULT_ALLOWLIST


def test_a_repository_can_have_commands_of_its_own() -> None:
    allowlist = Allowlist((LINT, TYPES, TESTS), checks=("lint", TEST))
    assert allowlist["types"] is TYPES
    assert allowlist.command_for_ci("python -m pytest tests") is TESTS
    assert allowlist.command_for_ci("pytest") is None
    with pytest.raises(KeyError, match="allowed: lint, types, test"):
        allowlist["typecheck"]


@pytest.mark.parametrize(
    ("commands", "checks", "message"),
    [
        ((), (), "at least one command"),
        ((LINT, LINT), ("lint",), "commands named twice: lint"),
        ((LINT, TESTS), ("lint", "lint"), "a check is named twice"),
        ((LINT,), ("lint", "test"), "checks that are not commands: test"),
    ],
)
def test_an_inconsistent_allowlist_is_refused(
    commands: tuple[AllowedCommand, ...], checks: tuple[str, ...], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        Allowlist(commands, checks)


def test_the_display_is_quoted_like_a_shell_would() -> None:
    command = AllowedCommand("x", ("python", "-c", "print('hi')"), 1, "x")
    assert command.display == "python -c 'print('\"'\"'hi'\"'\"')'"


@pytest.mark.parametrize(("argv", "timeout_s"), [((), 1.0), (("ruff", ""), 1.0), (("ruff",), 0.0)])
def test_an_invalid_command_is_refused(argv: tuple[str, ...], timeout_s: float) -> None:
    with pytest.raises(ValueError, match="command 'x'"):
        AllowedCommand("x", argv, timeout_s, "x")


@pytest.mark.parametrize("name", ["", "Lint", "1st", "lint check", "lint;rm", "-x", "a" * 41])
def test_a_command_name_is_a_plain_word(name: str) -> None:
    with pytest.raises(ValueError, match="a name is a lowercase letter"):
        AllowedCommand(name, ("ruff",), 1)

"""Tests for the allowlist."""

from __future__ import annotations

import pytest

from ci_agent.allowlist import ALLOWLIST, CHECKS, AllowedCommand, allowed, command_for_ci
from fake_github import RUNS


def test_every_check_is_allowlisted() -> None:
    assert all(name in ALLOWLIST for name in CHECKS)


def test_every_command_has_a_time_limit_and_a_description() -> None:
    for command in ALLOWLIST.values():
        assert 0 < command.timeout_s <= 600
        assert command.description


@pytest.mark.parametrize("kind", sorted(RUNS))
def test_the_failed_command_of_each_recorded_run_is_allowlisted(kind: str) -> None:
    command = command_for_ci(RUNS[kind].command)
    assert command is not None
    assert command.name in CHECKS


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
    command = command_for_ci(script)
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
    assert command_for_ci(script) is None


def test_an_unknown_name_is_refused_with_the_allowed_ones() -> None:
    with pytest.raises(KeyError, match="'bash' is not an allowlisted command; allowed: lint"):
        allowed("bash")


def test_a_known_name_gives_its_command() -> None:
    assert allowed("test").argv == ("pytest",)


def test_the_display_is_quoted_like_a_shell_would() -> None:
    command = AllowedCommand("x", ("python", "-c", "print('hi')"), 1, "x")
    assert command.display == "python -c 'print('\"'\"'hi'\"'\"')'"


@pytest.mark.parametrize(("argv", "timeout_s"), [((), 1.0), (("ruff", ""), 1.0), (("ruff",), 0.0)])
def test_an_invalid_command_is_refused(argv: tuple[str, ...], timeout_s: float) -> None:
    with pytest.raises(ValueError, match="command 'x'"):
        AllowedCommand("x", argv, timeout_s, "x")

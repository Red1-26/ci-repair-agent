"""Tests for reading the benchmark's cases: references and commands, nothing else."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ci_agent.bench.cases import CaseError, Install, load_cases

FAILING = "4c1d2e9" + "0" * 33
FIX = "9a8b7c6" + "1" * 33
#: A valid case, each key with its TOML value.
CASE: dict[str, str] = {
    "id": '"upath-4c1d2e9"',
    "repository": '"fsspec/universal_pathlib"',
    "run": "47012345678",
    "failed_at": "2026-08-14T10:22:31Z",
    "failing_commit": f'"{FAILING}"',
    "fix_commit": f'"{FIX}"',
    "fix_files": '["upath/core.py"]',
    "python": '"3.12"',
    "install.dependencies": "true",
    "install.extras": '["tests"]',
    "commands.lint": '["ruff", "check", "."]',
    "commands.test": '["pytest", "-x"]',
    "timeouts.test": "900",
    "failing": '"lint"',
    "checks": '["lint", "test"]',
}


def case(changes: dict[str, str | None] | None = None) -> dict[str, str]:
    """``CASE`` with ``changes``: a new value, or None to leave the key out."""
    changed: dict[str, str | None] = {**CASE, **(changes or {})}
    return {key: value for key, value in changed.items() if value is not None}


def write_cases(path: Path, *cases: dict[str, str]) -> Path:
    blocks = ["\n".join(["[[case]]", *(f"{k} = {v}" for k, v in c.items())]) for c in cases]
    path.write_bytes(("\n\n".join(blocks) + "\n").encode())
    return path


def test_a_case_holds_references_and_its_commands(tmp_path: Path) -> None:
    [loaded] = load_cases(write_cases(tmp_path / "cases.toml", case()))
    assert loaded.id == "upath-4c1d2e9"
    assert loaded.repository == "fsspec/universal_pathlib"
    assert loaded.run_url == "https://github.com/fsspec/universal_pathlib/actions/runs/47012345678"
    assert loaded.failed_at == datetime(2026, 8, 14, 10, 22, 31, tzinfo=UTC)
    assert (loaded.failing_commit, loaded.fix_commit) == (FAILING, FIX)
    assert loaded.fix_files == ("upath/core.py",)
    assert loaded.python == "3.12"
    assert loaded.install == Install(dependencies=True, extras=("tests",))
    assert loaded.allowlist.names == ("lint", "test")
    assert loaded.allowlist.checks == ("lint", "test")
    assert loaded.failing_command.argv == ("ruff", "check", ".")
    assert loaded.allowlist["lint"].timeout_s == 600
    assert loaded.allowlist["test"].timeout_s == 900


def test_a_date_with_another_offset_is_kept_in_utc(tmp_path: Path) -> None:
    path = write_cases(tmp_path / "cases.toml", case({"failed_at": "2026-08-14T12:22:31+02:00"}))
    assert load_cases(path)[0].failed_at == datetime(2026, 8, 14, 10, 22, 31, tzinfo=UTC)


def test_a_case_installs_nothing_it_does_not_name(tmp_path: Path) -> None:
    changes: dict[str, str | None] = {"install.dependencies": None, "install.extras": None}
    path = write_cases(tmp_path / "cases.toml", case(changes))
    assert load_cases(path)[0].install == Install()


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"colour": '"red"'}, "unknown keys: colour"),
        ({"id": '"A"'}, "id 'A': lowercase letters, digits and dashes"),
        ({"repository": '"not a repository"'}, "not a repository name"),
        ({"run": "0"}, "run must be a positive integer"),
        ({"run": "true"}, "run must be a positive integer"),
        ({"failed_at": "2026-06-30T23:59:59Z"}, "is before 2026-07-01, the cutoff"),
        ({"failed_at": "2026-08-14T10:22:31"}, "failed_at must be a date and time with its offset"),
        ({"failing_commit": '"4c1d2e9"'}, "failing_commit must be a full commit SHA"),
        ({"fix_commit": f'"{FAILING}"'}, "the failing commit and the fix commit are the same"),
        ({"fix_files": "[]"}, "fix_files is empty"),
        ({"fix_files": '["../upath/core.py"]'}, "is not a relative path inside the repository"),
        ({"python": '"3.9"'}, "python '3.9': one of 3.10, 3.11, 3.12, 3.13, 3.14"),
        ({"commands.lint": None, "commands.test": None}, "commands must be a table"),
        ({"commands.lint": '"ruff check ."'}, "commands.lint must be a list of strings"),
        ({"commands.Lint": '["ruff"]'}, "a name is a lowercase letter"),
        ({"timeouts.test": "0"}, "timeouts.test must be more than 0 and at most 1800"),
        ({"timeouts.test": "4000"}, "timeouts.test must be more than 0 and at most 1800"),
        ({"timeouts.test": '"900"'}, "timeouts.test must be a number of seconds"),
        ({"timeouts.build": "60"}, "timeouts of commands that do not exist: build"),
        ({"failing": '"format"'}, "failing 'format' is not one of the checks"),
        ({"checks": '["lint", "types"]'}, "checks that are not commands: types"),
        ({"install.extras": '["two words"]'}, "extras: 'two words' is not a name"),
        ({"install.packages": '["ruff @ https://example.com/ruff.whl"]'}, "has a URL"),
        ({"install.packages": '["ruff!"]'}, "is not a requirement"),
        ({"install.dependencies": '"yes"'}, "install.dependencies must be true or false"),
        ({"install.colour": '"red"'}, "unknown keys in install: colour"),
    ],
)
def test_what_cannot_be_a_case_is_refused(
    tmp_path: Path, changes: dict[str, str | None], message: str
) -> None:
    path = write_cases(tmp_path / "cases.toml", case(changes))
    with pytest.raises(CaseError, match=re.escape(message)) as refused:
        load_cases(path)
    assert str(refused.value).startswith(f"{path}: case 1: ")


def test_the_first_case_that_cannot_be_one_is_named(tmp_path: Path) -> None:
    other = case({"id": '"other-case"', "run": "-1"})
    path = write_cases(tmp_path / "cases.toml", case(), other)
    with pytest.raises(CaseError, match="case 2: run must be a positive integer"):
        load_cases(path)


def test_two_cases_cannot_share_an_id(tmp_path: Path) -> None:
    path = write_cases(tmp_path / "cases.toml", case(), case({"run": "47012345679"}))
    with pytest.raises(CaseError, match="ids used twice: upath-4c1d2e9"):
        load_cases(path)


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (b"[[case]\n", "cannot be read"),
        (b"\xff\xfe", "cannot be read"),
        (b"case = 1\n", "case must be an array of tables"),
        (b"case = [1]\n", "case 1 is not a table"),
    ],
)
def test_a_file_that_cannot_hold_cases_is_refused(
    tmp_path: Path, content: bytes, message: str
) -> None:
    path = tmp_path / "cases.toml"
    path.write_bytes(content)
    with pytest.raises(CaseError, match=re.escape(message)):
        load_cases(path)


def test_a_missing_file_is_refused(tmp_path: Path) -> None:
    with pytest.raises(CaseError, match="cannot be read"):
        load_cases(tmp_path / "missing.toml")


def test_a_file_without_cases_has_none(tmp_path: Path) -> None:
    path = tmp_path / "cases.toml"
    path.write_bytes(b"# no case yet\n")
    assert load_cases(path) == ()

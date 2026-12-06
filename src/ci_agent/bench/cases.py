"""The benchmark's cases (ADR-0004): references to real CI failures, never code (project rules,
rule 6).

``bench/cases.toml`` lists them, one ``[[case]]`` table each::

    [[case]]
    id = "upath-4c1d2e9"
    repository = "fsspec/universal_pathlib"
    run = 47012345678
    failed_at = 2026-08-14T10:22:31Z
    failing_commit = "4c1d2e9..."           # the full SHA, 40 hexadecimal digits
    fix_commit = "9a8b7c6..."               # the human fix, a child of the failing commit
    fix_files = ["upath/core.py"]
    python = "3.12"
    install.dependencies = true             # the [project] dependencies; false when not given
    install.extras = ["tests"]              # also: groups, requirements (files), packages
    commands.lint = ["ruff", "check", "."]
    commands.test = ["pytest"]
    timeouts.test = 900                     # seconds; 600 when not given
    failing = "lint"
    checks = ["lint", "test"]

The commands are the case's allowlist (project rules, rule 4): the commands of the failed CI job,
run as argument lists in the case's image. ``checks`` lists the job's checks, the failing one among
them; the tests of a check named ``test`` are counted (ADR-0003). ``ci-agent bench prepare`` checks
that each case is what ADR-0004 asks for; this module only reads the file and refuses what cannot
be a case.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from packaging.requirements import InvalidRequirement, Requirement

from ci_agent.allowlist import AllowedCommand, Allowlist
from ci_agent.github import check_repository

CASES_PATH = Path("bench") / "cases.toml"
#: The training cutoff of the models compared is June 2026 (ADR-0004).
SINCE = datetime(2026, 7, 1, tzinfo=UTC)
DEFAULT_TIMEOUT_S = 600
MAX_TIMEOUT_S = 1800
PYTHON_VERSIONS = ("3.10", "3.11", "3.12", "3.13", "3.14")

_ID = re.compile(r"[a-z0-9][a-z0-9-]{2,63}")
_SHA = re.compile(r"[0-9a-f]{40}")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_RELATIVE_PATH = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9_./-]*")
_KEYS = frozenset(
    {
        "id",
        "repository",
        "run",
        "failed_at",
        "failing_commit",
        "fix_commit",
        "fix_files",
        "python",
        "install",
        "commands",
        "timeouts",
        "failing",
        "checks",
    }
)
_INSTALL_KEYS = frozenset({"dependencies", "extras", "groups", "requirements", "packages"})


class CaseError(Exception):
    """The file holds something that cannot be a case; the message says where."""


@dataclass(frozen=True)
class Install:
    """What the case's CI installed, read from the failing commit when the image is built."""

    #: The ``[project]`` dependencies of ``pyproject.toml``.
    dependencies: bool = False
    #: Extras of ``[project.optional-dependencies]``.
    extras: tuple[str, ...] = ()
    #: Groups of ``[dependency-groups]``.
    groups: tuple[str, ...] = ()
    #: Requirement files of the repository, by path from its root.
    requirements: tuple[str, ...] = ()
    #: Requirements the CI installs by name, such as a pinned linter: PEP 508, no URL.
    packages: tuple[str, ...] = ()


@dataclass(frozen=True)
class Case:
    id: str
    repository: str
    run_id: int
    failed_at: datetime
    failing_commit: str
    fix_commit: str
    fix_files: tuple[str, ...]
    python: str
    install: Install
    allowlist: Allowlist
    failing: str

    @property
    def failing_command(self) -> AllowedCommand:
        return self.allowlist[self.failing]

    @property
    def run_url(self) -> str:
        return f"https://github.com/{self.repository}/actions/runs/{self.run_id}"


def load_cases(path: Path = CASES_PATH) -> tuple[Case, ...]:
    """Every case of ``path``, in order; ``CaseError`` for the first that cannot be one."""
    try:
        data = tomllib.loads(path.read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise CaseError(f"{path} cannot be read: {error}") from None
    tables: object = data.get("case", [])
    if not isinstance(tables, list):
        raise CaseError(f"{path}: case must be an array of tables, [[case]]")
    cases: list[Case] = []
    for index, table in enumerate(cast("list[object]", tables), 1):
        if not isinstance(table, dict):
            raise CaseError(f"{path}: case {index} is not a table")
        try:
            cases.append(_case(cast("dict[str, Any]", table)))
        except CaseError as error:
            raise CaseError(f"{path}: case {index}: {error}") from None
    ids = [case.id for case in cases]
    repeated = sorted({case_id for case_id in ids if ids.count(case_id) > 1})
    if repeated:
        raise CaseError(f"{path}: ids used twice: {', '.join(repeated)}")
    return tuple(cases)


def _case(table: dict[str, Any]) -> Case:
    unknown = sorted(set(table) - _KEYS)
    if unknown:
        raise CaseError(f"unknown keys: {', '.join(unknown)}")
    case_id = _string(table, "id")
    if not _ID.fullmatch(case_id):
        raise CaseError(f"id {case_id!r}: lowercase letters, digits and dashes, 3 to 64")
    repository = _string(table, "repository")
    try:
        check_repository(repository)
    except ValueError as error:
        raise CaseError(str(error)) from None
    run_id: object = table.get("run")
    if not isinstance(run_id, int) or isinstance(run_id, bool) or run_id <= 0:
        raise CaseError("run must be a positive integer, the failed run's id")
    failed_at: object = table.get("failed_at")
    if not isinstance(failed_at, datetime) or failed_at.tzinfo is None:
        raise CaseError("failed_at must be a date and time with its offset: 2026-08-14T10:22:31Z")
    if failed_at < SINCE:
        raise CaseError(f"failed_at {failed_at.isoformat()} is before {SINCE.date()}, the cutoff")
    failing_commit, fix_commit = _sha(table, "failing_commit"), _sha(table, "fix_commit")
    if failing_commit == fix_commit:
        raise CaseError("the failing commit and the fix commit are the same")
    fix_files = _paths(table, "fix_files")
    if not fix_files:
        raise CaseError("fix_files is empty")
    python = _string(table, "python")
    if python not in PYTHON_VERSIONS:
        raise CaseError(f"python {python!r}: one of {', '.join(PYTHON_VERSIONS)}")
    allowlist = _allowlist(table)
    failing = _string(table, "failing")
    if failing not in allowlist.checks:
        raise CaseError(f"failing {failing!r} is not one of the checks")
    return Case(
        id=case_id,
        repository=repository,
        run_id=run_id,
        failed_at=failed_at.astimezone(UTC),
        failing_commit=failing_commit,
        fix_commit=fix_commit,
        fix_files=fix_files,
        python=python,
        install=_install(table.get("install", {})),
        allowlist=allowlist,
        failing=failing,
    )


def _allowlist(table: dict[str, Any]) -> Allowlist:
    commands: object = table.get("commands")
    if not isinstance(commands, dict) or not commands:
        raise CaseError("commands must be a table of argument lists, such as commands.test")
    timeouts: object = table.get("timeouts", {})
    if not isinstance(timeouts, dict):
        raise CaseError("timeouts must be a table of seconds, such as timeouts.test")
    commands_table = cast("dict[str, object]", commands)
    timeouts_table = cast("dict[str, object]", timeouts)
    unknown = sorted(set(timeouts_table) - set(commands_table))
    if unknown:
        raise CaseError(f"timeouts of commands that do not exist: {', '.join(unknown)}")
    built: list[AllowedCommand] = []
    for name, argv in commands_table.items():
        if not isinstance(argv, list) or not all(
            isinstance(part, str) for part in cast("list[object]", argv)
        ):
            raise CaseError(f"commands.{name} must be a list of strings")
        timeout = timeouts_table.get(name, DEFAULT_TIMEOUT_S)
        if not isinstance(timeout, int | float) or isinstance(timeout, bool):
            raise CaseError(f"timeouts.{name} must be a number of seconds")
        if not 0 < timeout <= MAX_TIMEOUT_S:
            raise CaseError(f"timeouts.{name} must be more than 0 and at most {MAX_TIMEOUT_S}")
        try:
            built.append(AllowedCommand(name, tuple(cast("list[str]", argv)), float(timeout)))
        except ValueError as error:
            raise CaseError(str(error)) from None
    checks = _strings(table, "checks")
    try:
        return Allowlist(tuple(built), checks)
    except ValueError as error:
        raise CaseError(str(error)) from None


def _install(value: object) -> Install:
    if not isinstance(value, dict):
        raise CaseError("install must be a table")
    table = cast("dict[str, Any]", value)
    unknown = sorted(set(table) - _INSTALL_KEYS)
    if unknown:
        raise CaseError(f"unknown keys in install: {', '.join(unknown)}")
    dependencies: object = table.get("dependencies", False)
    if not isinstance(dependencies, bool):
        raise CaseError("install.dependencies must be true or false")
    packages = _strings(table, "packages")
    for package in packages:
        try:
            requirement = Requirement(package)
        except InvalidRequirement as error:
            raise CaseError(
                f"install.packages: {package!r} is not a requirement: {error}"
            ) from None
        if requirement.url is not None:
            raise CaseError(f"install.packages: {package!r} has a URL")
    return Install(
        dependencies=dependencies,
        extras=_names(table, "extras"),
        groups=_names(table, "groups"),
        requirements=_paths(table, "requirements"),
        packages=packages,
    )


def _string(table: dict[str, Any], key: str) -> str:
    value: object = table.get(key)
    if not isinstance(value, str) or not value:
        raise CaseError(f"{key} must be a string")
    return value


def _sha(table: dict[str, Any], key: str) -> str:
    value = _string(table, key)
    if not _SHA.fullmatch(value):
        raise CaseError(f"{key} must be a full commit SHA, 40 lowercase hexadecimal digits")
    return value


def _strings(table: dict[str, Any], key: str) -> tuple[str, ...]:
    value: object = table.get(key, [])
    if not isinstance(value, list) or not all(
        isinstance(item, str) and item for item in cast("list[object]", value)
    ):
        raise CaseError(f"{key} must be a list of strings")
    return tuple(cast("list[str]", value))


def _names(table: dict[str, Any], key: str) -> tuple[str, ...]:
    values = _strings(table, key)
    for value in values:
        if not _NAME.fullmatch(value):
            raise CaseError(f"{key}: {value!r} is not a name")
    return values


def _paths(table: dict[str, Any], key: str) -> tuple[str, ...]:
    values = _strings(table, key)
    for value in values:
        if not _RELATIVE_PATH.fullmatch(value) or ".." in value.split("/"):
            raise CaseError(f"{key}: {value!r} is not a relative path inside the repository")
    return values

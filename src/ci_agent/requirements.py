"""The analyzed repository's dependencies, as its ``pyproject.toml`` declares them (ADR-0002).

``pyproject.toml`` is untrusted input. Only static ``[project]`` dependencies are read, each one
parsed as a PEP 508 requirement and written back in its normal form: no direct URL, and nothing pip
could read as an option or a file. The project itself is never built: what is installed is its
dependencies, and every extra of ``[project.optional-dependencies]``, which is where Python
projects declare their test and lint tools.

A benchmark case's dependencies are installed once, in its image (ADR-0004): a fix that changes
them cannot be tried there, and ``dependency_changes`` finds it.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Iterable
from pathlib import PurePosixPath
from typing import Any, cast

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name

MAX_REQUIREMENTS = 200
MAX_REQUIREMENT_CHARS = 300

#: Files that declare, pin or build the dependencies, besides ``pyproject.toml``.
DEPENDENCY_FILES = frozenset(
    {"setup.py", "setup.cfg", "uv.lock", "poetry.lock", "pdm.lock", "pipfile", "pipfile.lock"}
)
#: The tables of the root ``pyproject.toml`` that declare dependencies, for any tool that installs
#: them.
DEPENDENCY_TABLES = (
    ("project", "dependencies"),
    ("project", "optional-dependencies"),
    ("dependency-groups",),
    ("build-system",),
    ("tool", "uv"),
    ("tool", "poetry", "dependencies"),
    ("tool", "poetry", "dev-dependencies"),
    ("tool", "poetry", "group"),
    ("tool", "pdm", "dev-dependencies"),
)
_PYLOCK = re.compile(r"pylock(?:\.[^/]+)?\.toml")


class RequirementsError(Exception):
    """The dependencies cannot be installed safely; the repair stops before calling Claude."""


def read_requirements(pyproject: str) -> tuple[str, ...]:
    """The requirements to install, in normal form, without repeats."""
    try:
        data = tomllib.loads(pyproject)
    except tomllib.TOMLDecodeError as error:
        raise RequirementsError(f"pyproject.toml is not valid TOML: {error}") from None
    project = data.get("project")
    if not isinstance(project, dict):
        raise RequirementsError("pyproject.toml has no [project] table")
    project = cast(dict[str, Any], project)
    dynamic = _strings(project.get("dynamic", []), "project.dynamic")
    for key in ("dependencies", "optional-dependencies"):
        if key in dynamic:
            raise RequirementsError(
                f"pyproject.toml declares its {key} as dynamic: only static ones are installed"
            )
    name = project.get("name")
    own_name = canonicalize_name(name) if isinstance(name, str) else None
    declared = list(_strings(project.get("dependencies", []), "project.dependencies"))
    extras = project.get("optional-dependencies", {})
    if not isinstance(extras, dict):
        raise RequirementsError("project.optional-dependencies is not a table")
    for extra, values in cast(dict[str, Any], extras).items():
        declared.extend(_strings(values, f"project.optional-dependencies.{extra}"))
    if len(declared) > MAX_REQUIREMENTS:
        raise RequirementsError(f"more than {MAX_REQUIREMENTS} requirements")
    requirements: dict[str, None] = {}
    for text in declared:
        requirement = _parse(text)
        # A self-reference such as "playground[dev]" adds nothing: every extra is installed.
        if own_name is not None and canonicalize_name(requirement.name) == own_name:
            continue
        requirements[str(requirement)] = None
    return tuple(requirements)


def dependency_changes(
    paths: Iterable[str], pyproject_before: str | None, pyproject_after: str | None
) -> list[str]:
    """Every way a diff changes the dependencies, each as a sentence; none if it changes none.

    ``paths`` are the files the diff touches; the root ``pyproject.toml`` is compared table by
    table, before and after the diff. A ``pyproject.toml`` that cannot be read counts as empty:
    the masking rules refuse a fix that makes it unreadable.
    """
    findings = [
        f"changes {path}, which declares dependencies"
        for path in sorted(set(paths))
        if declares_dependencies(path)
    ]
    if pyproject_before != pyproject_after:
        old, new = _toml_or_empty(pyproject_before), _toml_or_empty(pyproject_after)
        findings.extend(
            f"changes {'.'.join(keys)} in pyproject.toml"
            for keys in DEPENDENCY_TABLES
            if _value(old, keys) != _value(new, keys)
        )
    return findings


def declares_dependencies(path: str) -> bool:
    """A file other than ``pyproject.toml`` that declares, pins or builds dependencies: a
    requirements or constraints file, a lock file, ``setup.py`` or ``setup.cfg``."""
    pure = PurePosixPath(path)
    name = pure.name.lower()
    if name in DEPENDENCY_FILES or _PYLOCK.fullmatch(name):
        return True
    if pure.suffix.lower() not in (".txt", ".in"):
        return False
    return "requirements" in name or "constraints" in name or "requirements" in pure.parts[:-1]


def _toml_or_empty(text: str | None) -> dict[str, Any]:
    if text is None:
        return {}
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return {}


def _value(data: dict[str, Any], keys: tuple[str, ...]) -> object:
    """The value at ``keys``, or None if it or a table on its way is missing."""
    table = data
    for key in keys[:-1]:
        value: object = table.get(key)
        if not isinstance(value, dict):
            return None
        table = cast("dict[str, Any]", value)
    return table.get(keys[-1])


def _parse(text: str) -> Requirement:
    if len(text) > MAX_REQUIREMENT_CHARS:
        raise RequirementsError(f"a requirement is longer than {MAX_REQUIREMENT_CHARS} characters")
    try:
        requirement = Requirement(text)
    except InvalidRequirement as error:
        raise RequirementsError(f"not a PEP 508 requirement: {text!r} ({error})") from None
    if requirement.url is not None:
        raise RequirementsError(f"a direct URL is not installed: {requirement.name}")
    return requirement


def _strings(value: object, where: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise RequirementsError(f"{where} is not a list")
    items = cast(list[object], value)
    if not all(isinstance(item, str) for item in items):
        raise RequirementsError(f"{where} has an entry that is not a string")
    return tuple(cast(list[str], items))

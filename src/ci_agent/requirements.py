"""The analyzed repository's dependencies, as its ``pyproject.toml`` declares them (ADR-0002).

``pyproject.toml`` is untrusted input. Only static ``[project]`` dependencies are read, each one
parsed as a PEP 508 requirement and written back in its normal form: no direct URL, and nothing pip
could read as an option or a file. The project itself is never built: what is installed is its
dependencies, and every extra of ``[project.optional-dependencies]``, which is where Python
projects declare their test and lint tools.
"""

from __future__ import annotations

import tomllib
from typing import Any, cast

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name

MAX_REQUIREMENTS = 200
MAX_REQUIREMENT_CHARS = 300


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

"""Fixes that hide a failure instead of fixing it, found in the diff (ADR-0003).

The rules read the diff Claude wrote, and the repository's ``pyproject.toml`` before and after it.
Each finding is a sentence for the report: a fix with any finding is refused before it runs.
"""

from __future__ import annotations

import re
import shlex
import tomllib
from collections import Counter
from collections.abc import Sequence
from pathlib import PurePosixPath
from typing import Any, cast

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name

from ci_agent.patch import FilePatch

#: Files that only configure the checks, or the way pytest runs them: any change is refused.
CHECK_CONFIG_FILES = frozenset(
    {
        "ruff.toml",
        ".ruff.toml",
        "mypy.ini",
        ".mypy.ini",
        "pyrightconfig.json",
        ".flake8",
        "pytest.ini",
        ".pytest.ini",
        "setup.cfg",
        "tox.ini",
        "conftest.py",
    }
)
#: Modules that a file of the checkout would replace, being first on the checks' path: the tools
#: themselves, and what Python imports at startup.
SHADOWED_MODULES = frozenset(
    {
        "pytest",
        "_pytest",
        "pluggy",
        "py",
        "iniconfig",
        "mypy",
        "mypyc",
        "mypy_extensions",
        "ruff",
        "pyright",
        "basedpyright",
        "nodejs_wheel",
        "black",
        "flake8",
        "pyflakes",
        "pycodestyle",
        "mccabe",
        "sitecustomize",
        "usercustomize",
    }
)
#: The checks' tools configured in a table of pyproject.toml: any change to it is refused.
CONFIGURED_TOOLS = ("ruff", "mypy", "pyright", "basedpyright", "black", "flake8")
#: The checks' tools whose requirements must not change.
CHECK_TOOLS = (*CONFIGURED_TOOLS, "pytest")
_TEST_DIRECTORIES = frozenset({"tests", "test"})

_TEST_DEFINITION = re.compile(r"^\s*(?:async\s+)?def\s+test|^\s*class\s+Test")
_ASSERTION = re.compile(r"\bassert\b|\bpytest\.(?:raises|approx|warns)\b|\bself\.assert\w*\(")
_SKIP = re.compile(
    r"\bpytest\.(?:skip|xfail|importorskip)\b|\bmark\.(?:skip|skipif|xfail)\b"
    r"|\bunittest\.(?:skip|expectedFailure)|@skip\w*\b|@expectedFailure\b"
)
_SILENCER = re.compile(
    r"#\s*noqa\b|#\s*ruff\s*:\s*noqa|#\s*type\s*:\s*ignore|#\s*(?:based)?pyright\s*:"
    r"|#\s*mypy\s*:|#\s*fmt\s*:\s*(?:off|skip)\b|\bno_type_check\b",
    re.IGNORECASE,
)
#: Options pytest's ``addopts`` may gain: they change what is shown, not what runs.
_HARMLESS_PYTEST_OPTION = re.compile(
    r"^(?:-q+|-v+|-r\w*|-x|--exitfirst|-s|--strict-markers|--strict-config|--tb=\w+"
    r"|--import-mode=\w+|--durations=\d+|--color=\w+)$"
)


def is_test_file(path: str) -> bool:
    """A Python file of the tests: ``test_*.py``, ``*_test.py``, ``conftest.py``, or under a
    ``tests/`` or ``test/`` directory."""
    pure = PurePosixPath(path)
    if pure.suffix != ".py":
        return False
    if pure.name.startswith("test_") or pure.stem.endswith("_test") or pure.name == "conftest.py":
        return True
    return any(part in _TEST_DIRECTORIES for part in pure.parts[:-1])


def find_masking(
    file_patches: Sequence[FilePatch], pyproject_before: str | None, pyproject_after: str | None
) -> list[str]:
    """Every way the diff hides a failure, each as a sentence; none for an honest fix."""
    findings: list[str] = []
    for file_patch in file_patches:
        findings.extend(_file_findings(file_patch))
    findings.extend(_pyproject_findings(pyproject_before, pyproject_after))
    return findings


def _file_findings(file_patch: FilePatch) -> list[str]:
    findings: list[str] = []
    old, new = file_patch.old_path, file_patch.new_path
    for path in dict.fromkeys(p for p in (old, new) if p is not None):
        name = PurePosixPath(path).name
        if name in CHECK_CONFIG_FILES:
            findings.append(f"changes {path}, which configures the checks")
        elif name == "pyproject.toml" and path != "pyproject.toml":
            findings.append(f"changes {path}, a configuration below the repository's root")
        module = _shadowed_module(path)
        if module is not None and path == new:
            findings.append(f"writes {path}, which would stand in for {module} when checks run")
    if old is not None and is_test_file(old) and new != old:
        verb = "deletes the test file" if new is None else "renames the test file"
        findings.append(f"{verb} {old}" + (f" to {new}" if new is not None else ""))
        return findings
    path = file_patch.path
    if not path.endswith(".py"):
        return findings
    removed = [text for hunk in file_patch.hunks for mark, text in hunk.lines if mark == "-"]
    added = [text for hunk in file_patch.hunks for mark, text in hunk.lines if mark == "+"]
    if is_test_file(path):
        kept = {line.strip() for line in added}
        for line in removed:
            if line.strip() in kept:
                continue
            if _TEST_DEFINITION.search(line):
                findings.append(f"removes or renames a test in {path}: {line.strip()}")
            elif _ASSERTION.search(line):
                findings.append(f"changes or removes an assertion in {path}: {line.strip()}")
    for pattern, what in ((_SKIP, "skips a test"), (_SILENCER, "silences a check")):
        new_lines = [line for line in added if pattern.search(line)]
        if len(new_lines) > sum(1 for line in removed if pattern.search(line)):
            findings.append(f"{what} in {path}: {new_lines[0].strip()}")
    return findings


def _shadowed_module(path: str) -> str | None:
    """The module a file would replace, if it is one of ``SHADOWED_MODULES``.

    The checks run with the repository's root and its ``src/`` on their path (ADR-0002): a file
    there is imported before the installed one of the same name.
    """
    parts = list(PurePosixPath(path).parts)
    if len(parts) > 1 and parts[0] == "src":
        del parts[0]
    if len(parts) > 1:
        top = parts[0]  # a package directory
    else:
        module = PurePosixPath(parts[0])
        top = module.stem if module.suffix == ".py" else ""
    return top if top in SHADOWED_MODULES else None


def _pyproject_findings(before: str | None, after: str | None) -> list[str]:
    if before == after:
        return []
    old = _toml(before) or {}
    new = _toml(after)
    if new is None:
        return ["makes pyproject.toml unreadable"] if after is not None else []
    findings: list[str] = []
    for tool in CONFIGURED_TOOLS:
        if _table(old, "tool", tool) != _table(new, "tool", tool):
            findings.append(f"changes the configuration of {tool} in pyproject.toml")
    for keys in (("tool", "pytest", "ini_options"), ("tool", "pytest")):
        findings.extend(_pytest_findings(_table(old, *keys), _table(new, *keys)))
    old_tools, new_tools = _tool_requirements(old), _tool_requirements(new)
    if old_tools != new_tools:
        findings.append(
            "changes the requirements of the checks' tools: "
            f"{_listing(old_tools) or 'none'} became {_listing(new_tools) or 'none'}"
        )
    return findings


def _pytest_findings(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    """The changes to pytest's configuration that run fewer tests or hide what they find."""
    findings: list[str] = []
    added = Counter(_options(new.get("addopts"))) - Counter(_options(old.get("addopts")))
    options = [option for option in added.elements() if not _HARMLESS_PYTEST_OPTION.match(option)]
    if options:
        findings.append(f"adds {shlex.join(options)} to pytest's addopts")
    for entry in _added(old.get("norecursedirs"), new.get("norecursedirs")):
        findings.append(f"adds {entry!r} to pytest's norecursedirs")
    for entry in _added(new.get("testpaths"), old.get("testpaths")):
        findings.append(f"removes {entry!r} from pytest's testpaths")
    for entry in _added(old.get("filterwarnings"), new.get("filterwarnings")):
        if entry.strip().lower().startswith("ignore"):
            findings.append(f"adds {entry!r} to pytest's filterwarnings")
    if _truthy(old.get("xfail_strict")) and not _truthy(new.get("xfail_strict")):
        findings.append("turns off pytest's xfail_strict")
    return findings


def _tool_requirements(data: dict[str, Any]) -> Counter[str]:
    """The requirements that name a check's tool, wherever pyproject.toml declares them."""
    project = _table(data, "project")
    declared = _strings(project.get("dependencies"))
    for values in _table(project, "optional-dependencies").values():
        declared.extend(_strings(values))
    for values in _table(data, "dependency-groups").values():
        declared.extend(_strings(values))
    found: Counter[str] = Counter()
    for text in declared:
        try:
            requirement = Requirement(text)
        except InvalidRequirement:
            continue  # the install refuses it, with its reason
        if canonicalize_name(requirement.name) in CHECK_TOOLS:
            found[str(requirement)] += 1
    return found


def _toml(text: str | None) -> dict[str, Any] | None:
    if text is None:
        return None
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return None


def _table(data: dict[str, Any], *keys: str) -> dict[str, Any]:
    """The table at ``keys``, or an empty one; a value that is not a table counts as empty."""
    table = data
    for key in keys:
        value: object = table.get(key)
        if not isinstance(value, dict):
            return {}
        table = cast("dict[str, Any]", value)
    # tool.pytest holds ini_options too: its other keys are pytest's native configuration.
    return {
        key: value for key, value in table.items() if keys[-1] != "pytest" or key != "ini_options"
    }


def _options(value: object) -> list[str]:
    if isinstance(value, str):
        try:
            return shlex.split(value)
        except ValueError:
            return [value]
    return _strings(value)


def _strings(value: object) -> list[str]:
    if isinstance(value, str):
        return value.split()
    if not isinstance(value, list):
        return []
    return [item for item in cast(list[object], value) if isinstance(item, str)]


def _added(old: object, new: object) -> list[str]:
    return list((Counter(_strings(new)) - Counter(_strings(old))).elements())


def _truthy(value: object) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes", "on")
    return bool(value)


def _listing(requirements: Counter[str]) -> str:
    return ", ".join(sorted(requirements.elements()))

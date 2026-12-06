"""Verification of a fix (ADR-0003): a fresh checkout, fresh dependencies, fresh containers.

The loop's diff is applied to the repository as the failed commit left it, extracted again from its
archive; the dependencies are installed again from the patched ``pyproject.toml``; then the command
that failed and every check of the allowlist run, each in a new container. A diff that hides the
failure is refused before anything runs (``masking.py``), and so is a fix after which fewer tests
pass than before.

A benchmark case's image holds its dependencies already (ADR-0004): nothing is installed then, and
a diff that changes the dependencies is refused before anything runs, as the image cannot follow it.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path

from ci_agent.allowlist import DEFAULT_ALLOWLIST, TEST, AllowedCommand, Allowlist
from ci_agent.checkout import CheckoutError, extract_tarball, temporary_directory
from ci_agent.masking import find_masking
from ci_agent.patch import PatchError, parse_patch
from ci_agent.requirements import RequirementsError, dependency_changes, read_requirements
from ci_agent.sandbox import (
    IMAGE,
    CommandResult,
    Docker,
    Limits,
    Sandbox,
    SandboxError,
    dependency_volume,
)
from ci_agent.tools import ToolError, Workspace

#: pytest's last line: "=== 1 failed, 9 passed, 2 warnings in 0.12s ===", "== no tests ran in 0.01s
#: ==", or the same without the rules with -q.
_SUMMARY = re.compile(r"^=*\s*(?P<body>.+?)\s+in\s+\d+(?:\.\d+)?s(?:\s+\(\d+:\d{2}:\d{2}\))?\s*=*$")
_COUNT = re.compile(r"^(?P<count>\d+) (?P<kind>[a-z]+)$")
_KINDS = {
    "passed": "passed",
    "failed": "failed",
    "error": "errors",
    "errors": "errors",
    "skipped": "skipped",
    "xfailed": "xfailed",
    "xpassed": "xpassed",
    "deselected": "deselected",
    "warning": None,
    "warnings": None,
    "rerun": None,
    "reruns": None,
}


@dataclass(frozen=True)
class PytestCounts:
    """How many tests ended each way, as pytest's summary line says."""

    passed: int = 0
    failed: int = 0
    errors: int = 0
    skipped: int = 0
    xfailed: int = 0
    xpassed: int = 0
    deselected: int = 0

    def __str__(self) -> str:
        """The counts as pytest's summary line puts them: "10 passed, 2 failed"."""
        return ", ".join(f"{value} {name}" for name, value in vars(self).items() if value) or (
            "none ran"
        )


def pytest_counts(output: str) -> PytestCounts | None:
    """The counts of pytest's summary line, the last one in ``output``; None if there is none."""
    for line in reversed(output.splitlines()[-50:]):
        match = _SUMMARY.match(line.strip())
        if match is None:
            continue
        body = match["body"]
        if body == "no tests ran":
            return PytestCounts()
        counts: dict[str, int] = {}
        for part in body.split(", "):
            item = _COUNT.match(part.strip())
            if item is None or item["kind"] not in _KINDS:
                break
            field = _KINDS[item["kind"]]
            if field is not None:
                counts[field] = int(item["count"])
        else:
            return PytestCounts(**counts)
    return None


@dataclass(frozen=True)
class Verification:
    """The verdict on a fix, and what it rests on."""

    verified: bool
    #: Why the fix was refused, each in a sentence; empty when it is verified.
    reasons: tuple[str, ...]
    #: The commands run on the fixed checkout: the one that failed first, then the other checks.
    results: tuple[CommandResult, ...]
    #: The test run's counts after the fix, and before it (the baseline).
    tests: PytestCounts | None
    baseline: PytestCounts | None
    duration_s: float


def verify_fix(
    archive: bytes,
    diff: str,
    failing: AllowedCommand,
    baseline: PytestCounts | None,
    *,
    docker: Docker,
    allowlist: Allowlist = DEFAULT_ALLOWLIST,
    image: str = IMAGE,
    prebuilt: bool = False,
    limits: Limits | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> Verification:
    """Verify ``diff``, the loop's change, against the repository's ``archive`` at the failed
    commit; ``baseline`` is the test run on that commit before the loop, if it was read.

    ``failing`` runs first, then the allowlist's other checks; the tests are counted when one of
    them is the ``test`` command. With ``prebuilt``, ``image`` holds the dependencies already.
    """
    if allowlist.commands.count(failing) != 1:
        raise ValueError(f"{failing.name!r} is not a command of the allowlist")
    started = clock()

    def verdict(
        reasons: list[str], results: list[CommandResult], tests: PytestCounts | None = None
    ) -> Verification:
        return Verification(
            verified=not reasons,
            reasons=tuple(reasons),
            results=tuple(results),
            tests=tests,
            baseline=baseline,
            duration_s=clock() - started,
        )

    if not diff.strip():
        return verdict(["the loop changed nothing"], [])
    with temporary_directory() as directory:
        root = directory / "checkout"
        root.mkdir()
        try:
            extract_tarball(archive, root)
        except CheckoutError as error:
            return verdict([f"the archive cannot be checked out again: {error}"], [])
        before = _read(root / "pyproject.toml")
        try:
            file_patches = parse_patch(diff)
            Workspace(root).apply_patch(diff)
        except (PatchError, ToolError) as error:
            return verdict([f"the diff does not apply to a fresh checkout: {error}"], [])
        after = _read(root / "pyproject.toml")
        findings = find_masking(file_patches, before, after)
        if findings:
            return verdict([f"it hides the failure: it {finding}" for finding in findings], [])
        requirements: tuple[str, ...] = ()
        if prebuilt:
            paths = [p for f in file_patches for p in (f.old_path, f.new_path) if p is not None]
            changes = dependency_changes(paths, before, after)
            if changes:
                reason = "it changes the dependencies, which the image fixes: it"
                return verdict([f"{reason} {change}" for change in changes], [])
        else:
            try:
                requirements = read_requirements(after) if after is not None else ()
            except RequirementsError as error:
                return verdict([f"its dependencies cannot be installed: {error}"], [])
        results: list[CommandResult] = []
        checks = [allowlist[name] for name in allowlist.checks if name != failing.name]
        try:
            with (
                nullcontext(None)
                if prebuilt
                else dependency_volume(requirements, docker=docker, image=image, limits=limits)
            ) as volume:
                sandbox = Sandbox(root, volume, docker=docker, image=image, limits=limits)
                for command in (failing, *checks):
                    results.append(sandbox.run(command))
        except SandboxError as error:
            return verdict([f"the verification could not run: {error}"], results)
    reasons = [
        f"{result.name} (`{result.command}`) {_ending(result)}"
        for result in results
        if not result.passed
    ]
    tests: PytestCounts | None = None
    test_run = next((result for result in results if result.name == TEST), None)
    if test_run is not None:
        tests = pytest_counts(test_run.output)
        if tests is None:
            reasons.append(
                "the test run's summary line cannot be read, so its tests cannot be counted"
            )
        elif baseline is not None and tests.passed < baseline.passed:
            reasons.append(
                f"fewer tests pass than before the fix: {tests.passed}, against {baseline.passed}"
            )
    return verdict(reasons, results, tests)


def _ending(result: CommandResult) -> str:
    if result.timed_out:
        return "did not finish in time"
    return f"failed with exit code {result.exit_code}"


def _read(path: Path) -> str | None:
    if not path.is_file():
        return None
    return path.read_bytes().decode("utf-8", errors="replace")

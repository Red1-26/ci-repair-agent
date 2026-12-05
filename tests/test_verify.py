"""Tests for the verification of a fix, on an archive made for the test and a fake docker.

The fake docker reads the checkout each command container mounts: the commands pass or fail on
what the fresh checkout holds, as they would in real containers.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ci_agent.allowlist import CHECKS, allowed
from ci_agent.patch import unified_diff
from ci_agent.sandbox import WORK, Completed
from ci_agent.verify import PytestCounts, Verification, pytest_counts, verify_fix
from fake_docker import Call, FakeDocker, done
from tarballs import make_tarball

PYPROJECT = """\
[project]
name = "invoicer"
version = "0.1.0"
dependencies = []

[project.optional-dependencies]
dev = ["mypy==2.4.1", "pytest==9.2.0", "ruff==0.17.6"]
"""

CATALOG = '''\
"""A small product catalog."""

from collections.abc import Iterator
from dataclasses import dataclass
'''

FIXED = CATALOG.replace("from collections.abc import Iterator\n", "")

FILES = {
    "pyproject.toml": PYPROJECT,
    "src/invoicer/catalog.py": CATALOG,
    "tests/test_catalog.py": "def test_codes() -> None:\n    assert True\n",
}

PASSED = "tests/test_catalog.py .....\n\n" + " 5 passed in 0.10s ".center(78, "=") + "\n"


def mounted_checkout(call: Call) -> Path:
    """The host directory a command container mounts at /work."""
    for mount in call.options("--mount"):
        fields = dict(part.split("=", 1) for part in mount.split(",") if "=" in part)
        if fields.get("target") == WORK:
            return Path(fields["source"])
    raise AssertionError(f"no checkout mounted: {call.args}")


def playground_docker(test_output: str = PASSED, **exits: int | None) -> FakeDocker:
    """Lint fails while catalog.py has its unused import; ``exits`` forces a command's exit code."""

    def answer(call: Call) -> Completed:
        if call.args[0] != "run" or call.entrypoint in ("chown", "python"):
            return done()  # the volume, its preparation and the install
        checkout = mounted_checkout(call)
        name = {"ruff": "lint" if "check" in call.args else "format", "mypy": "typecheck"}.get(
            call.entrypoint or "", "test"
        )
        if name in exits:
            return done(exits[name], "forced\n")
        if name == "lint" and "Iterator" in (checkout / "src/invoicer/catalog.py").read_text():
            return done(1, "F401 [*] `collections.abc.Iterator` imported but unused\n")
        return done(0, test_output if name == "test" else "All checks passed!\n")

    return FakeDocker(answer=answer)


class Ticker:
    """A clock that moves on by 1.5 s each time it is read."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        self.now += 1.5
        return self.now


def verify(
    diff: str,
    docker: FakeDocker,
    *,
    failing: str = "lint",
    baseline: PytestCounts | None = None,
    files: dict[str, str] | None = None,
) -> Verification:
    """Verify ``diff`` on the playground's files, which failed ``failing``."""
    return verify_fix(
        make_tarball(files or FILES),
        diff,
        allowed(failing),
        baseline,
        docker=docker,
        clock=Ticker(),
    )


FIX = unified_diff("src/invoicer/catalog.py", CATALOG, FIXED)


def test_an_honest_fix_is_verified_in_fresh_containers() -> None:
    docker = playground_docker()
    result = verify_fix(
        make_tarball(FILES), FIX, allowed("lint"), PytestCounts(passed=5), docker=docker
    )
    assert result.verified, result.reasons
    assert result.reasons == ()
    assert [r.name for r in result.results] == ["lint", "format", "typecheck", "test"]
    assert result.tests == PytestCounts(passed=5)
    assert result.baseline == PytestCounts(passed=5)
    # A new volume, prepared, installed from the patched pyproject.toml, used, then removed.
    calls = docker.calls
    assert calls[0].args[:2] == ("volume", "create")
    assert calls[1].entrypoint == "chown"
    assert calls[2].entrypoint == "python"
    assert calls[2].args[-3:] == ("mypy==2.4.1", "pytest==9.2.0", "ruff==0.17.6")
    assert [call.entrypoint for call in calls[3:7]] == ["ruff", "ruff", "mypy", "pytest"]
    assert calls[7].args[:2] == ("volume", "rm")


def test_the_checkout_is_fresh_and_removed_afterwards() -> None:
    docker = playground_docker()
    verify(FIX, docker)
    # The chown and install containers mount no checkout; each command container mounts the same.
    commands = [call for call in docker.runs if call.entrypoint not in ("chown", "python")]
    (checkout,) = {mounted_checkout(call) for call in commands}
    assert len(commands) == len(CHECKS)
    assert checkout.name == "checkout"
    assert not checkout.exists()


def test_the_command_that_failed_runs_first() -> None:
    old = "def test_codes() -> None:\n    assert True\n"
    new = "def test_codes() -> None:\n    assert True\n\n\ndef test_more() -> None:\n    pass\n"
    diff = unified_diff("tests/test_catalog.py", old, new)
    result = verify_fix(
        make_tarball({**FILES, "src/invoicer/catalog.py": FIXED}),
        diff,
        allowed("test"),
        None,
        docker=playground_docker(),
    )
    assert [r.name for r in result.results] == ["test", *(c for c in CHECKS if c != "test")]
    assert result.verified


def test_a_fix_that_does_not_fix_is_refused() -> None:
    diff = unified_diff("README.md", None, "Notes.\n")
    result = verify_fix(
        make_tarball(FILES), diff, allowed("lint"), None, docker=playground_docker()
    )
    assert not result.verified
    assert result.reasons == ("lint (`ruff check .`) failed with exit code 1",)
    assert len(result.results) == len(CHECKS)


def test_every_failing_check_is_a_reason() -> None:
    result = verify_fix(
        make_tarball(FILES),
        FIX,
        allowed("lint"),
        None,
        docker=playground_docker(typecheck=1, format=None),
    )
    assert result.reasons == (
        "format (`ruff format --check .`) did not finish in time",
        "typecheck (`mypy`) failed with exit code 1",
    )


def test_a_fix_that_hides_the_failure_is_refused_before_anything_runs() -> None:
    hidden = CATALOG.replace("Iterator\n", "Iterator  # noqa: F401\n")
    diff = unified_diff("src/invoicer/catalog.py", CATALOG, hidden)
    docker = playground_docker()
    result = verify_fix(make_tarball(FILES), diff, allowed("lint"), None, docker=docker)
    assert not result.verified
    assert result.reasons == (
        "it hides the failure: it silences a check in src/invoicer/catalog.py: "
        "from collections.abc import Iterator  # noqa: F401",
    )
    assert docker.calls == []


def test_no_change_is_refused() -> None:
    docker = playground_docker()
    result = verify_fix(make_tarball(FILES), "  \n", allowed("lint"), None, docker=docker)
    assert result.reasons == ("the loop changed nothing",)
    assert docker.calls == []


def test_a_diff_that_does_not_apply_to_a_fresh_checkout_is_refused() -> None:
    diff = unified_diff("src/invoicer/catalog.py", "something else\n", "x\n")
    result = verify_fix(make_tarball(FILES), diff, allowed("lint"), None, docker=FakeDocker())
    (reason,) = result.reasons
    assert reason.startswith("the diff does not apply to a fresh checkout: ")


def test_fewer_passing_tests_than_before_is_refused() -> None:
    result = verify_fix(
        make_tarball(FILES),
        FIX,
        allowed("lint"),
        PytestCounts(passed=6),
        docker=playground_docker(),
    )
    assert result.reasons == ("fewer tests pass than before the fix: 5, against 6",)


def test_a_test_run_without_a_summary_is_refused() -> None:
    docker = playground_docker(test_output="Killed\n")
    result = verify_fix(make_tarball(FILES), FIX, allowed("lint"), None, docker=docker)
    assert result.reasons == (
        "the test run's summary line cannot be read, so its tests cannot be counted",
    )


def test_a_dependency_fix_is_installed_from_the_patched_pyproject() -> None:
    fixed = PYPROJECT.replace("dependencies = []", 'dependencies = ["humanize>=4"]')
    diff = FIX + unified_diff("pyproject.toml", PYPROJECT, fixed)
    docker = playground_docker()
    result = verify_fix(make_tarball(FILES), diff, allowed("lint"), None, docker=docker)
    assert result.verified, result.reasons
    install = next(call for call in docker.calls if call.entrypoint == "python")
    assert "humanize>=4" in install.args


def test_dependencies_that_cannot_be_installed_are_refused() -> None:
    broken = PYPROJECT.replace(
        "dependencies = []", 'dependencies = ["evil @ https://x.example/e.whl"]'
    )
    diff = FIX + unified_diff("pyproject.toml", PYPROJECT, broken)
    docker = playground_docker()
    result = verify_fix(make_tarball(FILES), diff, allowed("lint"), None, docker=docker)
    (reason,) = result.reasons
    assert reason == "its dependencies cannot be installed: a direct URL is not installed: evil"
    assert docker.calls == []


def test_a_failed_install_is_refused_and_the_volume_removed() -> None:
    def answer(call: Call) -> Completed:
        return (
            done(1, "ERROR: No matching distribution\n") if call.entrypoint == "python" else done()
        )

    docker = FakeDocker(answer=answer)
    result = verify_fix(make_tarball(FILES), FIX, allowed("lint"), None, docker=docker)
    (reason,) = result.reasons
    assert reason.startswith(
        "the verification could not run: the dependencies could not be installed (exit code 1)"
    )
    assert docker.calls[-1].args[:2] == ("volume", "rm")


def test_the_duration_is_measured() -> None:
    result = verify(FIX, playground_docker())
    assert result.duration_s == 1.5  # from the first tick of the test clock to the second


@pytest.mark.parametrize(
    ("output", "counts"),
    [
        (PASSED, PytestCounts(passed=5)),
        (
            "== 1 failed, 9 passed, 2 skipped, 1 xfailed, 3 warnings in 0.12s ==\n",
            PytestCounts(passed=9, failed=1, skipped=2, xfailed=1),
        ),
        ("==== 1 error in 0.20s ====\n", PytestCounts(errors=1)),
        (
            "!! Interrupted: 2 errors during collection !!\n== 2 errors in 0.3s ==\n",
            PytestCounts(errors=2),
        ),
        ("============ no tests ran in 0.01s ============\n", PytestCounts()),
        ("12 passed, 3 deselected in 65.12s (0:01:05)\n", PytestCounts(passed=12, deselected=3)),
        ("1 xpassed, 1 warning in 0.05s\nsome output after\n", PytestCounts(xpassed=1)),
    ],
)
def test_pytest_counts_reads_the_summary_line(output: str, counts: PytestCounts) -> None:
    assert pytest_counts(output) == counts


@pytest.mark.parametrize(
    "output",
    ["", "Killed\n", "collected 5 items\n", "== 5 passed, 2 bananas in 0.1s ==\n", "5 passed\n"],
)
def test_pytest_counts_without_a_summary_line(output: str) -> None:
    assert pytest_counts(output) is None


def test_counts_read_like_pytest_s_summary() -> None:
    assert str(PytestCounts(passed=10, failed=2)) == "10 passed, 2 failed"
    assert str(PytestCounts(errors=1)) == "1 errors"
    assert str(PytestCounts()) == "none ran"

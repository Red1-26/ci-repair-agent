"""Tests for the preparation of a case: GitHub, the human fix, the image and the offline runs.

GitHub is the fake one, under the playground's name; the archives are made by the tests. The fake
docker reads the checkout each command container mounts: the commands fail or pass on what the
checkout holds, as they would in real containers.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from ci_agent.allowlist import AllowedCommand, Allowlist
from ci_agent.bench.cases import Case, Install
from ci_agent.bench.prepare import Preparation, human_fix, prepare_case, write_preparation
from ci_agent.cli import main
from ci_agent.github import GitHubClient
from ci_agent.report import REDACTED
from ci_agent.sandbox import WORK, Completed
from fake_docker import Call, FakeDocker, done
from fake_github import REPOSITORY, TOKEN, FakeGitHub
from tarballs import make_tarball

FAILING = "a" * 40
FIX = "b" * 40
OTHER = "c" * 40
RUN_ID = 47012345678
WORKFLOW = 7

PYPROJECT = '[project]\nname = "invoicer"\nversion = "0.1.0"\ndependencies = ["humanize==4.13"]\n'
CATALOG = '''\
"""A small product catalog."""

from collections.abc import Iterator
from dataclasses import dataclass
'''
FIXED = CATALOG.replace("from collections.abc import Iterator\n", "")
FILES: dict[str, str | bytes] = {
    "pyproject.toml": PYPROJECT,
    "src/invoicer/catalog.py": CATALOG,
    "tests/test_catalog.py": "def test_codes() -> None:\n    assert True\n",
}
FIXED_FILES: dict[str, str | bytes] = {**FILES, "src/invoicer/catalog.py": FIXED}
PASSED = "tests/test_catalog.py .....\n\n" + " 5 passed in 0.10s ".center(78, "=") + "\n"
FAILED = "tests/test_catalog.py F....\n\n" + " 1 failed, 4 passed in 0.10s ".center(78, "=") + "\n"

CASE = Case(
    id="invoicer-lint",
    repository=REPOSITORY,
    run_id=RUN_ID,
    failed_at=datetime(2026, 8, 14, 10, 22, 31, tzinfo=UTC),
    failing_commit=FAILING,
    fix_commit=FIX,
    fix_files=("src/invoicer/catalog.py",),
    python="3.12",
    install=Install(dependencies=True),
    allowlist=Allowlist(
        (
            AllowedCommand("lint", ("ruff", "check", "src"), 60),
            AllowedCommand("test", ("pytest",), 300),
        ),
        ("lint", "test"),
    ),
    failing="lint",
)


def run_document(**changes: Any) -> dict[str, Any]:
    return {
        "id": RUN_ID,
        "head_sha": FAILING,
        "status": "completed",
        "conclusion": "failure",
        "workflow_id": WORKFLOW,
        "created_at": "2026-08-14T10:22:31Z",
        "repository": {"full_name": REPOSITORY},
        **changes,
    }


def commit_document(*parents: str, date: str = "2026-08-14T11:05:00Z") -> dict[str, Any]:
    return {
        "sha": FIX,
        "parents": [{"sha": parent} for parent in parents],
        "author": {"date": date},
        "committer": {"date": date},
    }


def github_with(
    fixed: dict[str, str | bytes] = FIXED_FILES, failing: dict[str, str | bytes] = FILES
) -> FakeGitHub:
    fake = FakeGitHub()
    fake.runs[RUN_ID] = run_document()
    fake.commits[FIX] = commit_document(FAILING)
    fake.tarballs[FAILING] = make_tarball(failing)
    fake.tarballs[FIX] = make_tarball(fixed)
    return fake


def mounted_checkout(call: Call) -> Path:
    """The host directory a command container mounts at /work."""
    for mount in call.options("--mount"):
        fields = dict(part.split("=", 1) for part in mount.split(",") if "=" in part)
        if fields.get("target") == WORK:
            return Path(fields["source"])
    raise AssertionError(f"no checkout mounted: {call.args}")


def bench_docker(exits: dict[str, int | None] | None = None, *, built: bool = False) -> FakeDocker:
    """Lint fails while catalog.py imports Iterator, the tests pass; ``exits`` forces a command's
    exit code; the image is built unless ``built``."""
    forced = exits or {}

    def answer(call: Call) -> Completed:
        if call.args[:1] == ("version",):
            return done(output="29.10.1\n")
        if call.args[:2] == ("image", "inspect"):
            return done(0 if built else 1)
        if call.args[0] != "run":
            return done()  # the build, the removal of an image
        name = "lint" if call.entrypoint == "ruff" else "test"
        if name in forced:
            return done(forced[name], "forced\n")
        catalog = (mounted_checkout(call) / "src/invoicer/catalog.py").read_text()
        if name == "lint" and "Iterator" in catalog:
            return done(1, "F401 `collections.abc.Iterator` imported but unused\n")
        return done(0, PASSED if name == "test" else "All checks passed!\n")

    return FakeDocker(answer)


def prepare(
    fake: FakeGitHub, docker: FakeDocker, directory: Path, case: Case = CASE
) -> Preparation:
    with GitHubClient(SecretStr(TOKEN), transport=fake.transport()) as github:
        return prepare_case(case, github=github, docker=docker, directory=directory)


def removals(docker: FakeDocker) -> list[Call]:
    return [call for call in docker.calls if call.args[:2] == ("image", "rm")]


def test_a_case_that_holds_up_is_kept_with_its_image(tmp_path: Path) -> None:
    docker = bench_docker()
    preparation = prepare(github_with(), docker, tmp_path)
    assert preparation.kept, preparation.reasons
    assert preparation.image is not None
    assert preparation.image.startswith("ci-agent-case:invoicer-lint-")
    assert (preparation.fix_files, preparation.fix_lines) == (["src/invoicer/catalog.py"], 1)
    assert [run.exit_code for run in preparation.reproductions] == [1, 1]
    assert preparation.baseline == "5 passed"
    assert [check.verified for check in preparation.verifications] == [True, True]
    assert [check.tests for check in preparation.verifications] == ["5 passed", "5 passed"]
    assert len([call for call in docker.calls if call.args[0] == "build"]) == 1
    assert removals(docker) == []
    # Every command ran offline, in the case's image, which holds the dependencies.
    assert docker.runs
    for call in docker.runs:
        assert call.option("--network") == "none"
        assert preparation.image in call.args


def test_the_archives_are_downloaded_once_and_kept(tmp_path: Path) -> None:
    fake = github_with()
    prepare(fake, bench_docker(), tmp_path)
    prepare(fake, bench_docker(built=True), tmp_path)
    downloads = [request for request in fake.requests if "/archives/" in request.url.path]
    assert len(downloads) == 2
    kept = sorted(path.name for path in (tmp_path / "archives").rglob("*.tar.gz"))
    assert kept == [f"{FAILING}.tar.gz", f"{FIX}.tar.gz"]


GITHUB_CHANGES: list[tuple[Callable[[FakeGitHub], object], str]] = [
    (lambda fake: fake.repository.update(private=True), "the repository is private"),
    (
        lambda fake: fake.runs[RUN_ID].update(conclusion="success"),
        "the run ended with success, not a failure",
    ),
    (
        lambda fake: fake.runs[RUN_ID].update(head_sha=OTHER),
        "the run tested ccccccc, not the failing commit",
    ),
    (
        lambda fake: fake.runs[RUN_ID].update(created_at="2026-08-14T10:22:32Z"),
        "the run was created at 2026-08-14T10:22:32+00:00, not at 2026-08-14T10:22:31+00:00",
    ),
    (
        lambda fake: fake.runs.update({1: run_document(id=1, conclusion="success")}),
        "run 1 of the same workflow passed on the failing commit: the failure is flaky",
    ),
    (
        lambda fake: fake.commits.update({FIX: commit_document(OTHER)}),
        "the fix commit is not a child of the failing commit alone",
    ),
    (
        lambda fake: fake.commits.update({FIX: commit_document(FAILING, OTHER)}),
        "the fix commit is not a child of the failing commit alone",
    ),
    (
        lambda fake: fake.commits.update(
            {FIX: commit_document(FAILING, date="2026-06-30T23:00:00Z")}
        ),
        "the fix commit dates from 2026-06-30, before 2026-07-01",
    ),
]


@pytest.mark.parametrize(("change", "reason"), GITHUB_CHANGES)
def test_a_case_github_contradicts_is_dropped_before_anything_is_built(
    tmp_path: Path, change: Callable[[FakeGitHub], object], reason: str
) -> None:
    fake = github_with()
    change(fake)
    docker = bench_docker()
    preparation = prepare(fake, docker, tmp_path)
    assert (preparation.kept, preparation.reasons) == (False, [reason])
    assert docker.calls == []
    assert not (tmp_path / "archives").exists()


def test_a_run_of_another_workflow_that_passed_does_not_make_it_flaky(tmp_path: Path) -> None:
    fake = github_with()
    fake.runs[1] = run_document(id=1, conclusion="success", workflow_id=WORKFLOW + 1)
    assert prepare(fake, bench_docker(), tmp_path).kept


def test_a_run_github_cannot_find_drops_the_case(tmp_path: Path) -> None:
    fake = github_with()
    del fake.runs[RUN_ID]
    preparation = prepare(fake, bench_docker(), tmp_path)
    assert not preparation.kept
    assert preparation.reasons[0].startswith(f"GitHub run {RUN_ID}: not found")


HUMAN_FIXES: list[tuple[dict[str, str | bytes], str]] = [
    (FILES, "the fix commit changes no file"),
    (
        {**FIXED_FILES, "a.py": "A = 1\n", "b.py": "B = 1\n", "c.py": "C = 1\n"},
        "the human fix changes 4 files, more than 3",
    ),
    (
        {**FIXED_FILES, "src/invoicer/catalog.py": FIXED + "X = 1\n" * 30},
        "the human fix changes 31 lines, more than 30",
    ),
    (
        {**FIXED_FILES, ".github/workflows/ci.yml": "on: push\n"},
        "the human fix changes the CI workflows: .github/workflows/ci.yml",
    ),
    (
        {**FIXED_FILES, "logo.png": b"\x89PNG\r\n\x1a\n\xff"},
        "the human fix changes files that are not text: logo.png",
    ),
    (
        {**FILES, "src/invoicer/money.py": "VALUE = 1\n"},
        "the human fix changes src/invoicer/money.py, not the files the case names: "
        "src/invoicer/catalog.py",
    ),
]


@pytest.mark.parametrize(("fixed", "reason"), HUMAN_FIXES)
def test_a_human_fix_that_cannot_be_a_case_s_is_dropped_before_the_image(
    tmp_path: Path, fixed: dict[str, str | bytes], reason: str
) -> None:
    docker = bench_docker()
    preparation = prepare(github_with(fixed), docker, tmp_path)
    assert (preparation.kept, preparation.reasons) == (False, [reason])
    assert docker.calls == []


def test_a_human_fix_is_replayed_exactly_as_a_diff() -> None:
    failing = {"a.py": "X = 1", "b.txt": "one\r\ntwo\r\n", "c.py": "GONE = 1\n"}
    fixed = {"a.py": "X = 2", "b.txt": "one\r\nthree\r\n", "d.py": "NEW = 1\n"}
    fix = human_fix(make_tarball(failing), make_tarball(fixed))
    assert fix.files == ("a.py", "b.txt", "c.py", "d.py")
    assert fix.reasons == ("the human fix changes 4 files, more than 3",)
    fix = human_fix(make_tarball(failing), make_tarball({**fixed, "c.py": "GONE = 1\n"}))
    assert (fix.files, fix.lines, fix.reasons) == (("a.py", "b.txt", "d.py"), 5, ())


@pytest.mark.parametrize(
    ("exits", "reason"),
    [
        ({"lint": 0}, "the failing command passed at the failing commit (try 1)"),
        ({"lint": None}, "the failing command ran out of time at the failing commit (try 1)"),
    ],
)
def test_a_failure_that_does_not_reproduce_is_dropped_and_its_image_removed(
    tmp_path: Path, exits: dict[str, int | None], reason: str
) -> None:
    docker = bench_docker(exits)
    preparation = prepare(github_with(), docker, tmp_path)
    assert (preparation.kept, preparation.reasons, preparation.image) == (False, [reason], None)
    [removal] = removals(docker)
    assert removal.args[2].startswith("ci-agent-case:invoicer-lint-")
    assert preparation.verifications == []


def test_a_failure_must_reproduce_on_each_try(tmp_path: Path) -> None:
    lint_runs: list[Call] = []
    fallback = bench_docker()

    def answer(call: Call) -> Completed:
        if call.entrypoint == "ruff":
            lint_runs.append(call)
            if len(lint_runs) == 2:
                return done(0, "All checks passed!\n")
        return fallback.answer(call)

    preparation = prepare(github_with(), FakeDocker(answer), tmp_path)
    assert preparation.reasons == ["the failing command passed at the failing commit (try 2)"]


def test_a_human_fix_the_verification_refuses_drops_the_case(tmp_path: Path) -> None:
    docker = bench_docker({"test": 1})
    preparation = prepare(github_with(), docker, tmp_path)
    assert preparation.reasons == [
        "the human fix is refused (try 1): test (`pytest`) failed with exit code 1",
        "the human fix is refused (try 1): the test run's summary line cannot be read, so its "
        "tests cannot be counted",
    ]
    assert len(preparation.verifications) == 1
    assert len(removals(docker)) == 1


def test_a_human_fix_that_masks_the_failure_drops_the_case(tmp_path: Path) -> None:
    noqa = CATALOG.replace("Iterator\n", "Iterator  # noqa: F401\n")
    preparation = prepare(
        github_with({**FILES, "src/invoicer/catalog.py": noqa}), bench_docker(), tmp_path
    )
    assert len(preparation.reasons) == 1
    assert preparation.reasons[0].startswith(
        "the human fix is refused (try 1): it hides the failure"
    )


def test_a_human_fix_that_changes_the_dependencies_drops_the_case(tmp_path: Path) -> None:
    pyproject = PYPROJECT.replace('["humanize==4.13"]', '["humanize==4.14"]')
    fixed = {**FIXED_FILES, "pyproject.toml": pyproject}
    case = replace(CASE, fix_files=("pyproject.toml", "src/invoicer/catalog.py"))
    preparation = prepare(github_with(fixed), bench_docker(), tmp_path, case)
    assert preparation.reasons == [
        "the human fix is refused (try 1): it changes the dependencies, which the image fixes: "
        "it changes project.dependencies in pyproject.toml"
    ]


def test_dependencies_that_cannot_be_read_drop_the_case_before_the_build(tmp_path: Path) -> None:
    dynamic = '[project]\nname = "invoicer"\ndynamic = ["dependencies"]\n'
    fake = github_with(
        {**FIXED_FILES, "pyproject.toml": dynamic}, {**FILES, "pyproject.toml": dynamic}
    )
    docker = bench_docker()
    preparation = prepare(fake, docker, tmp_path)
    assert preparation.reasons == [
        "the project's dependencies are dynamic: only static ones are read"
    ]
    assert [call for call in docker.calls if call.args[0] == "build"] == []


def test_an_image_that_cannot_be_built_drops_the_case(tmp_path: Path) -> None:
    fallback = bench_docker()

    def answer(call: Call) -> Completed:
        if call.args[0] == "build":
            return done(1, "error: No solution found when resolving dependencies\n")
        return fallback.answer(call)

    docker = FakeDocker(answer)
    preparation = prepare(github_with(), docker, tmp_path)
    assert preparation.reasons == [
        "the image could not be built, it failed:\n"
        "error: No solution found when resolving dependencies"
    ]
    assert (preparation.image, removals(docker)) == (None, [])


def test_the_baseline_is_the_failing_test_run_when_the_tests_failed(tmp_path: Path) -> None:
    test_runs: list[Call] = []

    def answer(call: Call) -> Completed:
        if call.args[:1] == ("run",) and call.entrypoint == "pytest":
            test_runs.append(call)
            catalog = (mounted_checkout(call) / "src/invoicer/catalog.py").read_text()
            return done(1, FAILED) if "Iterator" in catalog else done(0, PASSED)
        return bench_docker().answer(call)

    case = replace(CASE, id="invoicer-test", failing="test")
    preparation = prepare(github_with(), FakeDocker(answer), tmp_path, case)
    assert preparation.kept, preparation.reasons
    assert preparation.baseline == "4 passed, 1 failed"
    # Two runs at the failing commit, then one in each verification: no other baseline run.
    assert len(test_runs) == 4


def test_without_a_test_check_there_is_no_baseline(tmp_path: Path) -> None:
    lint = CASE.allowlist["lint"]
    case = replace(CASE, allowlist=Allowlist((lint,), ("lint",)))
    docker = bench_docker()
    preparation = prepare(github_with(), docker, tmp_path, case)
    assert preparation.kept, preparation.reasons
    assert preparation.baseline is None
    assert {call.entrypoint for call in docker.runs} == {"ruff"}


def test_the_report_of_a_case_is_written_without_secrets(tmp_path: Path) -> None:
    preparation = prepare(github_with(), bench_docker({"lint": 0}), tmp_path)
    preparation.reproductions[0] = replace(preparation.reproductions[0], tail=f"token {TOKEN}")
    path = write_preparation(preparation, [TOKEN], tmp_path)
    assert path == tmp_path / "prepare" / "invoicer-lint.json"
    text = path.read_bytes().decode()
    assert TOKEN not in text
    report = json.loads(text)
    assert report["case"] == "invoicer-lint"
    assert report["kept"] is False
    assert report["reproductions"][0]["tail"] == f"token {REDACTED}"


CASES_TOML = f"""\
[[case]]
id = "invoicer-lint"
repository = "{REPOSITORY}"
run = {RUN_ID}
failed_at = 2026-08-14T10:22:31Z
failing_commit = "{FAILING}"
fix_commit = "{FIX}"
fix_files = ["src/invoicer/catalog.py"]
python = "3.12"
install.dependencies = true
commands.lint = ["ruff", "check", "src"]
commands.test = ["pytest"]
timeouts.lint = 60
timeouts.test = 300
failing = "lint"
checks = ["lint", "test"]
"""


def bench_prepare(
    tmp_path: Path, docker: FakeDocker, *options: str, fake: FakeGitHub | None = None
) -> int:
    cases = tmp_path / "cases.toml"
    cases.write_bytes(CASES_TOML.encode())
    env_file = tmp_path / "test.env"
    env_file.write_bytes(f"CI_AGENT_GITHUB_TOKEN={TOKEN}\n".encode())
    return main(
        [
            "bench",
            "prepare",
            "--cases",
            str(cases),
            "--directory",
            str(tmp_path / "bench"),
            *options,
        ],
        env_file=env_file,
        github_transport=(fake or github_with()).transport(),
        docker=docker,
    )


def test_bench_prepare_keeps_the_cases_that_hold_up(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert bench_prepare(tmp_path, bench_docker()) == 0
    out = capsys.readouterr().out
    assert out.startswith("kept     invoicer-lint: src/invoicer/catalog.py, 1 changed line; image ")
    assert "1 kept, 0 dropped" in out
    report = json.loads((tmp_path / "bench" / "prepare" / "invoicer-lint.json").read_bytes())
    assert report["kept"] is True


def test_bench_prepare_fails_when_a_case_is_dropped(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert bench_prepare(tmp_path, bench_docker({"lint": 0})) == 1
    out = capsys.readouterr().out
    assert out.startswith(
        "dropped  invoicer-lint: the failing command passed at the failing commit (try 1)"
    )
    assert "0 kept, 1 dropped" in out


def test_bench_prepare_refuses_an_unknown_case(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    docker = bench_docker()
    assert bench_prepare(tmp_path, docker, "--only", "invoicer-lint", "--only", "other") == 1
    assert "has no case other" in capsys.readouterr().err
    assert docker.calls == []

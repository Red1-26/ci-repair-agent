"""``ci-agent bench prepare``: check that each case is what ADR-0004 asks for, and build its image.

A case goes through these steps, in order, and drops out at the first one it fails:

1. GitHub: the repository is public; the run failed on the failing commit, at the time the case
   gives; no other run of the same workflow passed on that commit, which would make the failure
   flaky; the fix commit's only parent is the failing commit, and it dates from 2026-07-01 or later.
2. The archives of both commits, kept in ``var/bench/archives`` for the runs. They hold code: they
   stay on this machine and are never committed (project rules, rule 6).
3. The human fix, the difference between the two archives: text files only, the files the case
   names, at most 3 of them and 30 changed lines, nothing under ``.github/``; and, applied as a diff
   to the failing commit, it gives the fix commit's files.
4. The case's image, built from the failing commit's dependencies (``images.py``).
5. Offline, in that image: the failing command fails twice out of twice at the failing commit,
   never by running out of time; then the human fix is verified twice out of twice, as a run's fix
   will be (ADR-0003): nothing masked, no dependency changed, the failing command and every check
   pass, and no fewer tests pass than at the failing commit.

A dropped case's image is removed. What happened to each case goes to
``var/bench/prepare/<id>.json``, with the end of each command's output, to read why a case was
dropped; like the archives, it stays on this machine.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from pathlib import Path

from ci_agent.allowlist import TEST
from ci_agent.bench.cases import SINCE, Case
from ci_agent.bench.images import ImageError, build_image, read_dependencies, remove_image
from ci_agent.checkout import CheckoutError, extract_tarball, temporary_directory
from ci_agent.github import GitHubClient, GitHubError
from ci_agent.patch import PatchError, unified_diff
from ci_agent.report import redact
from ci_agent.sandbox import CommandResult, Docker, Sandbox
from ci_agent.tools import ToolError, Workspace
from ci_agent.verify import PytestCounts, Verification, pytest_counts, verify_fix

BENCH_DIR = Path("var") / "bench"
MAX_FIX_FILES = 3
MAX_FIX_LINES = 30
#: How many times the failure must fail, and the human fix pass, out of as many tries.
TRIES = 2
#: The end of each command's output that the report keeps.
TAIL_LINES = 40

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CommandRun:
    """A command's run, as the report keeps it."""

    name: str
    command: str
    exit_code: int | None
    duration_s: float
    tail: str

    @classmethod
    def of(cls, result: CommandResult) -> CommandRun:
        tail = "\n".join(result.output.rstrip().splitlines()[-TAIL_LINES:])
        return cls(result.name, result.command, result.exit_code, round(result.duration_s, 1), tail)


@dataclass(frozen=True)
class FixCheck:
    """One verification of the human fix."""

    verified: bool
    reasons: tuple[str, ...]
    commands: tuple[CommandRun, ...]
    tests: str | None
    duration_s: float

    @classmethod
    def of(cls, verification: Verification) -> FixCheck:
        return cls(
            verified=verification.verified,
            reasons=verification.reasons,
            commands=tuple(CommandRun.of(result) for result in verification.results),
            tests=None if verification.tests is None else str(verification.tests),
            duration_s=round(verification.duration_s, 1),
        )


@dataclass
class Preparation:
    """What happened to one case: ``kept`` when it is what ADR-0004 asks for."""

    case: str
    kept: bool = False
    #: Why the case was dropped, each in a sentence; empty when it is kept.
    reasons: list[str] = field(default_factory=list[str])
    #: The case's image; None when it was not built, or was removed with the case.
    image: str | None = None
    fix_files: list[str] = field(default_factory=list[str])
    fix_lines: int = 0
    #: The failing command at the failing commit.
    reproductions: list[CommandRun] = field(default_factory=list[CommandRun])
    #: The tests at the failing commit, when ``test`` is one of the checks.
    baseline: str | None = None
    verifications: list[FixCheck] = field(default_factory=list[FixCheck])
    duration_s: float = 0.0

    def summary(self) -> str:
        """One line for a terminal."""
        if self.kept:
            lines = f"{self.fix_lines} changed line" + ("s" if self.fix_lines != 1 else "")
            return (
                f"kept     {self.case}: {', '.join(self.fix_files)}, {lines}; image {self.image}; "
                f"{self.duration_s:.0f} s"
            )
        more = f" (and {len(self.reasons) - 1} more)" if len(self.reasons) > 1 else ""
        return f"dropped  {self.case}: {self.reasons[0] if self.reasons else 'no reason'}{more}"


@dataclass(frozen=True)
class HumanFix:
    """The difference between the failing commit and the fix commit."""

    files: tuple[str, ...]
    lines: int
    diff: str
    #: Why it cannot be the human fix of a case; empty when it can.
    reasons: tuple[str, ...]


def prepare_case(
    case: Case,
    *,
    github: GitHubClient,
    docker: Docker,
    directory: Path = BENCH_DIR,
    clock: Callable[[], float] = time.monotonic,
) -> Preparation:
    """Check ``case`` and build its image; a dropped case's image is removed."""
    started = clock()
    preparation = Preparation(case.id)
    try:
        _prepare(case, preparation, github=github, docker=docker, archives=directory / "archives")
    except (GitHubError, CheckoutError, ImageError) as error:
        preparation.reasons.append(str(error))
    preparation.kept = not preparation.reasons
    if not preparation.kept and preparation.image is not None:
        remove_image(preparation.image, docker=docker)
        preparation.image = None
    preparation.duration_s = round(clock() - started, 1)
    return preparation


def write_preparation(
    preparation: Preparation, secrets: Iterable[str], directory: Path = BENCH_DIR
) -> Path:
    """Write what happened to the case into ``<directory>/prepare/<id>.json``."""
    path = directory / "prepare" / f"{preparation.case}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(asdict(preparation), indent=2, ensure_ascii=False) + "\n"
    path.write_bytes(redact(text, secrets).encode("utf-8"))
    return path


def check_on_github(case: Case, github: GitHubClient) -> list[str]:
    """Every way the case's run and commits are not what ADR-0004 asks for."""
    reasons: list[str] = []
    if github.repository(case.repository).private:
        reasons.append("the repository is private")
    run = github.run(case.repository, case.run_id)
    if run.conclusion != "failure":
        reasons.append(f"the run ended with {run.conclusion or 'no conclusion'}, not a failure")
    if run.head_sha != case.failing_commit:
        reasons.append(f"the run tested {run.head_sha[:7]}, not the failing commit")
    if run.created_at != case.failed_at:
        created = run.created_at.isoformat() if run.created_at else "an unknown time"
        reasons.append(f"the run was created at {created}, not at {case.failed_at.isoformat()}")
    passed = [
        other.id
        for other in github.runs_for_commit(case.repository, case.failing_commit)
        if other.id != run.id
        and other.workflow_id == run.workflow_id
        and other.conclusion == "success"
    ]
    if passed:
        reasons.append(
            f"run {passed[0]} of the same workflow passed on the failing commit: the failure is "
            "flaky"
        )
    commit = github.commit(case.repository, case.fix_commit)
    if commit.parent_shas != (case.failing_commit,):
        reasons.append("the fix commit is not a child of the failing commit alone")
    if commit.committer.date < SINCE:
        reasons.append(
            f"the fix commit dates from {commit.committer.date.date()}, before {SINCE.date()}"
        )
    return reasons


def archive(github: GitHubClient, case: Case, sha: str, directory: Path) -> bytes:
    """The archive of the case's repository at ``sha``, downloaded once into ``directory``."""
    path = directory / case.repository / f"{sha}.tar.gz"
    if path.is_file():
        return path.read_bytes()
    data = github.tarball(case.repository, sha)
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(f"{path.name}.partial")
    partial.write_bytes(data)
    partial.replace(path)
    return data


def human_fix(failing: bytes, fixed: bytes) -> HumanFix:
    """The difference between the archives of the failing commit and of the fix commit."""
    with temporary_directory() as directory:
        before, after, replay = (directory / name for name in ("failing", "fix", "replay"))
        for root, data in ((before, failing), (after, fixed), (replay, failing)):
            root.mkdir()
            extract_tarball(data, root)
        old, new = _files(before), _files(after)
        changed = sorted(path for path in old.keys() | new.keys() if _differ(old, new, path))
        reasons: list[str] = []
        binary: list[str] = []
        diffs: list[str] = []
        lines = 0
        for path in changed:
            try:
                texts = [_text(files.get(path)) for files in (old, new)]
            except UnicodeDecodeError:
                binary.append(path)
                continue
            diffs.append(unified_diff(path, texts[0], texts[1]))
            # Past the two header lines, a line that starts with - or + is a changed line.
            body = diffs[-1].split("\n")[2:]
            lines += sum(line.startswith(("-", "+")) for line in body)
        diff = "".join(diffs)
        if not changed:
            reasons.append("the fix commit changes no file")
        if binary:
            reasons.append(f"the human fix changes files that are not text: {', '.join(binary)}")
        if len(changed) > MAX_FIX_FILES:
            reasons.append(f"the human fix changes {len(changed)} files, more than {MAX_FIX_FILES}")
        if lines > MAX_FIX_LINES:
            reasons.append(f"the human fix changes {lines} lines, more than {MAX_FIX_LINES}")
        workflows = [path for path in changed if path.startswith(".github/")]
        if workflows:
            reasons.append(f"the human fix changes the CI workflows: {', '.join(workflows)}")
        if not reasons:
            reasons.extend(_replay(diff, replay, new, changed))
    return HumanFix(tuple(changed), lines, diff, tuple(reasons))


def _prepare(
    case: Case, preparation: Preparation, *, github: GitHubClient, docker: Docker, archives: Path
) -> None:
    logger.info("%s: checking %s on GitHub", case.id, case.run_url)
    reasons = check_on_github(case, github)
    if reasons:
        preparation.reasons.extend(reasons)
        return
    failing = archive(github, case, case.failing_commit, archives)
    fixed = archive(github, case, case.fix_commit, archives)
    human = human_fix(failing, fixed)
    preparation.fix_files, preparation.fix_lines = list(human.files), human.lines
    reasons = list(human.reasons)
    if not reasons and set(human.files) != set(case.fix_files):
        reasons.append(
            f"the human fix changes {', '.join(human.files)}, not the files the case names: "
            f"{', '.join(case.fix_files)}"
        )
    if reasons:
        preparation.reasons.extend(reasons)
        return
    baseline: PytestCounts | None = None
    with temporary_directory() as directory:
        root = directory / "checkout"
        root.mkdir()
        extract_tarball(failing, root)
        dependencies = read_dependencies(case, root)
        logger.info(
            "%s: building its image (%d requirements)", case.id, len(dependencies.requirements)
        )
        preparation.image = build_image(case, dependencies, docker=docker)
        sandbox = Sandbox(root, None, docker=docker, image=preparation.image)
        runs: list[CommandResult] = []
        for attempt in range(1, TRIES + 1):
            logger.info(
                "%s: the failing command at the failing commit (%d/%d)", case.id, attempt, TRIES
            )
            runs.append(sandbox.run(case.failing_command))
            preparation.reproductions.append(CommandRun.of(runs[-1]))
            if runs[-1].timed_out:
                reasons.append(
                    f"the failing command ran out of time at the failing commit (try {attempt})"
                )
            elif runs[-1].passed:
                reasons.append(f"the failing command passed at the failing commit (try {attempt})")
            if reasons:
                preparation.reasons.extend(reasons)
                return
        if TEST in case.allowlist.checks:
            test_run = runs[0] if case.failing == TEST else sandbox.run(case.allowlist[TEST])
            baseline = pytest_counts(test_run.output)
            preparation.baseline = None if baseline is None else str(baseline)
    for attempt in range(1, TRIES + 1):
        logger.info("%s: verifying the human fix (%d/%d)", case.id, attempt, TRIES)
        verification = verify_fix(
            failing,
            human.diff,
            case.failing_command,
            baseline,
            docker=docker,
            allowlist=case.allowlist,
            image=preparation.image,
            prebuilt=True,
        )
        preparation.verifications.append(FixCheck.of(verification))
        if not verification.verified:
            preparation.reasons.extend(
                f"the human fix is refused (try {attempt}): {reason}"
                for reason in verification.reasons
            )
            return


def _replay(diff: str, root: Path, expected: dict[str, Path], changed: list[str]) -> list[str]:
    """Why ``diff``, applied to ``root``, does not give the fix commit's files; none if it does."""
    try:
        Workspace(root).apply_patch(diff)
    except (PatchError, ToolError) as error:
        return [f"the human fix cannot be applied as a diff: {error}"]
    replayed = _files(root)
    wrong = [path for path in changed if _differ(replayed, expected, path)]
    if wrong:
        return [
            f"the human fix, applied as a diff, does not give the fix commit's {', '.join(wrong)}"
        ]
    return []


def _files(root: Path) -> dict[str, Path]:
    """Every file under ``root``, by its path from ``root``."""
    return {path.relative_to(root).as_posix(): path for path in root.rglob("*") if path.is_file()}


def _differ(old: dict[str, Path], new: dict[str, Path], path: str) -> bool:
    before, after = old.get(path), new.get(path)
    if before is None or after is None:
        return before is not after
    return before.read_bytes() != after.read_bytes()


def _text(path: Path | None) -> str | None:
    """The file's text; None when it does not exist, ``UnicodeDecodeError`` when it is not text."""
    return None if path is None else path.read_bytes().decode("utf-8")

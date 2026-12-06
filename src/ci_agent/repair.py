"""One repair, from a failed run to its report: what ``ci-agent fix`` does.

1. Read the failure. The failed step must have run one allowlisted command, as it is.
2. Check out the failed commit from its archive, install its dependencies (ADR-0002), and run the
   failing command: if it passes here, the repair stops before calling Claude.
3. Run the tests as they are: the baseline of the verification (ADR-0003).
4. Run the loop (ADR-0001), then verify its diff in fresh containers (ADR-0003).

Claude is called only in step 4, so a failure the agent cannot work on costs nothing.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import anthropic

from ci_agent.agent import Agent, AgentConfig, AgentRun, Prompt, task_message
from ci_agent.allowlist import DEFAULT_ALLOWLIST, TEST
from ci_agent.checkout import CheckoutError, extract_tarball, temporary_directory
from ci_agent.failure import read_failure
from ci_agent.github import GitHubClient
from ci_agent.pricing import PriceList
from ci_agent.report import Report, Verdict
from ci_agent.requirements import RequirementsError, read_requirements
from ci_agent.sandbox import CommandResult, Docker, Sandbox, SandboxError, dependency_volume
from ci_agent.spend import RepairBudget, RepairLimits, SpendGuard
from ci_agent.tools import Workspace
from ci_agent.verify import PytestCounts, Verification, pytest_counts, verify_fix

logger = logging.getLogger(__name__)


class _StopError(Exception):
    """The repair cannot go on; the message says why, for the report."""


def repair(
    github: GitHubClient,
    repository: str,
    run_id: int,
    *,
    client: anthropic.Anthropic,
    docker: Docker,
    guard: SpendGuard,
    prices: PriceList,
    prompt: Prompt,
    config: AgentConfig | None = None,
    limits: RepairLimits | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> Report:
    """Repair the failed run ``run_id`` of ``repository`` and say how it went.

    Raises what stops before the failure is known (GitHub, a model without a price); any later
    stop is a report's verdict.
    """
    config = config or AgentConfig()
    prices.price(config.model)  # a model without a price stops here, before any work
    started, started_at = clock(), datetime.now(UTC)
    logger.info("reading run %d of %s", run_id, repository)
    failure = read_failure(github, repository, run_id)
    command = DEFAULT_ALLOWLIST.command_for_ci(failure.command)

    def report(
        verdict: Verdict,
        detail: str,
        *,
        reproduction: CommandResult | None = None,
        baseline: PytestCounts | None = None,
        agent: AgentRun | None = None,
        verification: Verification | None = None,
    ) -> Report:
        logger.info("%s: %s", verdict, detail)
        return Report(
            repository=failure.repository,
            run_id=failure.run_id,
            run_url=failure.run_url,
            branch=failure.head_branch,
            commit=failure.head_sha,
            step=failure.step_name,
            ci_command=failure.command,
            command=command.name if command is not None else None,
            verdict=verdict,
            detail=detail,
            started_at=started_at,
            duration_s=clock() - started,
            reproduction=reproduction,
            baseline=baseline,
            agent=agent,
            verification=verification,
        )

    if command is None:
        return report(
            Verdict.UNSUPPORTED,
            f"the failed step ran {failure.command or 'an unknown command'!r}, which is not "
            "exactly one allowlisted command",
        )
    logger.info("downloading %s at %s", failure.repository, failure.head_sha[:7])
    archive = github.tarball(failure.repository, failure.head_sha)
    reproduction: CommandResult | None = None
    baseline: PytestCounts | None = None
    try:
        with temporary_directory() as directory:
            root = directory / "checkout"
            root.mkdir()
            extract_tarball(archive, root)
            requirements = _requirements(root / "pyproject.toml")
            logger.info("installing %d requirements", len(requirements))
            with dependency_volume(requirements, docker=docker) as volume:
                sandbox = Sandbox(root, volume, docker=docker)
                reproduction = sandbox.run(command)
                logger.info("reproducing: `%s`: exit %s", command.display, reproduction.exit_code)
                if reproduction.passed:
                    return report(
                        Verdict.NOT_REPRODUCED,
                        f"`{command.display}` passed on the failed commit",
                        reproduction=reproduction,
                    )
                baseline = _baseline(sandbox, reproduction)
                agent = Agent(
                    client,
                    Workspace(root, sandbox),
                    RepairBudget(limits or RepairLimits(), guard, clock=clock),
                    prices,
                    prompt,
                    config,
                )
                logger.info("the loop starts, with %s", config.model)
                run = agent.run(task_message(failure, command))
    except (_StopError, CheckoutError, RequirementsError, SandboxError) as error:
        return report(
            Verdict.UNSUPPORTED,
            f"the repair could not start: {error}",
            reproduction=reproduction,
            baseline=baseline,
        )
    if not run.diff:
        return report(
            Verdict.NO_CHANGE,
            f"the loop changed nothing ({run.detail})",
            reproduction=reproduction,
            baseline=baseline,
            agent=run,
        )
    logger.info("verifying the fix in fresh containers")
    verification = verify_fix(archive, run.diff, command, baseline, docker=docker)
    if verification.verified:
        verdict, detail = Verdict.VERIFIED, "the fix passed the failing command and every check"
    else:
        count = len(verification.reasons)
        verdict = Verdict.REFUSED
        detail = f"{verification.reasons[0]}" + (f" (and {count - 1} more)" if count > 1 else "")
    return report(
        verdict,
        detail,
        reproduction=reproduction,
        baseline=baseline,
        agent=run,
        verification=verification,
    )


def _requirements(pyproject: Path) -> tuple[str, ...]:
    if not pyproject.is_file():
        raise _StopError(
            "the repository has no pyproject.toml: Phase 1 repairs Python projects that declare "
            "their dependencies there"
        )
    return read_requirements(pyproject.read_bytes().decode("utf-8", errors="replace"))


def _baseline(sandbox: Sandbox, reproduction: CommandResult) -> PytestCounts | None:
    """The tests as the failed commit leaves them: the test run the verification compares to."""
    run = reproduction if reproduction.name == TEST else sandbox.run(DEFAULT_ALLOWLIST[TEST])
    counts = pytest_counts(run.output)
    logger.info("tests before the fix: %s", counts if counts is not None else "unreadable")
    return counts

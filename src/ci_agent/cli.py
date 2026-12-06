"""The ``ci-agent`` command."""

from __future__ import annotations

import argparse
import io
import logging
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import get_args

import httpx2

from ci_agent.agent import (
    DEFAULT_MODEL,
    AgentConfig,
    AgentError,
    Effort,
    load_system_prompt,
    make_client,
)
from ci_agent.bench.cases import CASES_PATH, CaseError, load_cases
from ci_agent.bench.prepare import BENCH_DIR, prepare_case, write_preparation
from ci_agent.checkout import CheckoutError
from ci_agent.failure import CiFailure, FailureError, read_failure
from ci_agent.github import GitHubClient, GitHubError, check_repository
from ci_agent.pricing import PricingError, load_prices
from ci_agent.repair import repair
from ci_agent.report import DEFAULT_REPORTS_DIR, Report, Verdict, write_report
from ci_agent.sandbox import Docker, DockerCli, SandboxError, check_docker, ensure_image
from ci_agent.settings import DEFAULT_ENV_FILE, SettingsError, load_settings
from ci_agent.spend import (
    DEFAULT_LEDGER_PATH,
    BudgetExhaustedError,
    LedgerError,
    SpendGuard,
    SpendLedger,
    log_state,
)

DESCRIPTION = "Read a failed CI run, find its cause and propose a verified fix."
EPILOG = (
    "fix runs Claude on a checkout of the failed commit, with allowlisted commands in disposable "
    "containers, then verifies the fix in fresh ones; it never writes to GitHub. bench measures "
    "the agent on real CI failures (ADR-0004)."
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ci-agent", description=DESCRIPTION, epilog=EPILOG)
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")
    show = commands.add_parser(
        "show-failure",
        help="show what failed in a GitHub Actions run",
        description="Read a failed run through the GitHub API and show the step that failed, "
        "its command, its error lines and the end of its output.",
    )
    fix = commands.add_parser(
        "fix",
        help="repair a failed GitHub Actions run and verify the fix",
        description="Reproduce the failure in a container, let Claude find and fix its cause, "
        "verify the fix in fresh containers, and write a JSON and a Markdown report. Nothing is "
        "pushed: the fix is in the reports.",
    )
    for command in (show, fix):
        command.add_argument("repository", help="the repository, as owner/name")
        which = command.add_mutually_exclusive_group(required=True)
        which.add_argument("--run", type=int, help="the run's id, the number at the end of its URL")
        which.add_argument("--branch", help="take the most recent failed run on this branch")
    fix.add_argument(
        "--model",
        default=DEFAULT_MODEL,
        help="the Claude model (default: %(default)s); it needs a price in data/prices.toml",
    )
    fix.add_argument(
        "--effort",
        choices=get_args(Effort),
        default=AgentConfig.effort,
        help="how much Claude thinks (default: %(default)s)",
    )
    fix.add_argument(
        "--reports",
        type=Path,
        default=DEFAULT_REPORTS_DIR,
        help="where to write the reports (default: %(default)s)",
    )
    bench = commands.add_parser(
        "bench",
        help="the benchmark on real CI failures",
        description="The benchmark of ADR-0004: real CI failures of public repositories, each "
        "with the fix a human made.",
    )
    bench_commands = bench.add_subparsers(dest="bench_command", metavar="COMMAND", required=True)
    prepare = bench_commands.add_parser(
        "prepare",
        help="check each case and build its image",
        description="Check each case against GitHub, build its image with the dependencies of "
        "its failing commit, then check offline that the failing command fails there and that the "
        "human fix passes the verification. A dropped case's image is removed; what happened to "
        "each case is written to <directory>/prepare/<id>.json.",
    )
    prepare.add_argument(
        "--cases",
        type=Path,
        default=CASES_PATH,
        help="the cases to prepare (default: %(default)s)",
    )
    prepare.add_argument(
        "--only",
        action="append",
        metavar="ID",
        help="prepare this case only; give it again for more",
    )
    prepare.add_argument(
        "--directory",
        type=Path,
        default=BENCH_DIR,
        help="where the archives and the reports go, never committed (default: %(default)s)",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    env_file: Path | None = DEFAULT_ENV_FILE,
    github_transport: httpx2.BaseTransport | None = None,
    anthropic_transport: httpx2.BaseTransport | None = None,
    docker: Docker | None = None,
    ledger_path: Path = DEFAULT_LEDGER_PATH,
) -> int:
    """Run the command with ``argv`` (the process arguments by default); return the exit status.

    The keyword arguments let the tests use their own settings, a fake GitHub, a fake Claude, a
    fake docker and their own ledger.
    """
    _tolerate_unencodable_output()
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 0
    if args.command == "fix":
        return _fix(args, env_file, github_transport, anthropic_transport, docker, ledger_path)
    if args.command == "bench":
        return _bench_prepare(args, env_file, github_transport, docker)
    try:
        repository = check_repository(args.repository)
        token = load_settings(env_file).github_token()
        with GitHubClient(token, transport=github_transport) as github:
            run_id: int = args.run
            if args.branch is not None:
                run_id = github.latest_failed_run(repository, args.branch).id
            failure = read_failure(github, repository, run_id)
    except (ValueError, SettingsError, GitHubError, FailureError) as error:
        print(f"ci-agent: error: {error}", file=sys.stderr)
        return 1
    print(format_failure(failure))
    return 0


def _fix(
    args: argparse.Namespace,
    env_file: Path | None,
    github_transport: httpx2.BaseTransport | None,
    anthropic_transport: httpx2.BaseTransport | None,
    docker: Docker | None,
    ledger_path: Path,
) -> int:
    """``ci-agent fix``: exit status 0 when the fix is verified, 1 otherwise."""
    _show_progress()
    try:
        repository = check_repository(args.repository)
        settings = load_settings(env_file)
        token, key = settings.github_token(), settings.anthropic_api_key()
        prices = load_prices()
        prices.price(args.model)
        guard = SpendGuard(SpendLedger(ledger_path), settings.ci_agent_budget_usd)
        log_state(guard.spend())
        guard.ensure_call_allowed()
        docker = docker or DockerCli()
        check_docker(docker)
        ensure_image(docker)
        client = make_client(key, transport=anthropic_transport)
        with GitHubClient(token, transport=github_transport) as github:
            run_id: int = args.run
            if args.branch is not None:
                run_id = github.latest_failed_run(repository, args.branch).id
            report = repair(
                github,
                repository,
                run_id,
                client=client,
                docker=docker,
                guard=guard,
                prices=prices,
                prompt=load_system_prompt(),
                config=AgentConfig(model=args.model, effort=args.effort),
            )
        secrets = (token.get_secret_value(), key.get_secret_value())
        paths = write_report(report, secrets, args.reports)
    except (
        ValueError,
        OSError,
        SettingsError,
        GitHubError,
        FailureError,
        PricingError,
        LedgerError,
        BudgetExhaustedError,
        SandboxError,
        CheckoutError,
        AgentError,
    ) as error:
        print(f"ci-agent: error: {error}", file=sys.stderr)
        return 1
    print(format_report(report, paths))
    return 0 if report.verdict is Verdict.VERIFIED else 1


def _bench_prepare(
    args: argparse.Namespace,
    env_file: Path | None,
    github_transport: httpx2.BaseTransport | None,
    docker: Docker | None,
) -> int:
    """``ci-agent bench prepare``: exit status 0 when every case is kept, 1 otherwise."""
    _show_progress()
    kept = 0
    try:
        cases = load_cases(args.cases)
        only: list[str] = args.only or []
        unknown = sorted(set(only) - {case.id for case in cases})
        if unknown:
            raise CaseError(f"{args.cases} has no case {', '.join(unknown)}")
        cases = tuple(case for case in cases if not only or case.id in only)
        if not cases:
            raise CaseError(f"{args.cases} has no case")
        token = load_settings(env_file).github_token()
        docker = docker or DockerCli()
        check_docker(docker)
        with GitHubClient(token, transport=github_transport) as github:
            for case in cases:
                preparation = prepare_case(
                    case, github=github, docker=docker, directory=args.directory
                )
                write_preparation(preparation, [token.get_secret_value()], args.directory)
                print(preparation.summary(), flush=True)
                kept += preparation.kept
    except (CaseError, OSError, SettingsError, SandboxError) as error:
        print(f"ci-agent: error: {error}", file=sys.stderr)
        return 1
    dropped = len(cases) - kept
    print(f"{kept} kept, {dropped} dropped; what happened to each: {args.directory / 'prepare'}")
    return 0 if dropped == 0 else 1


def format_report(report: Report, paths: Sequence[Path]) -> str:
    """The outcome of a repair in a few lines, for a terminal."""
    return "\n".join(
        [
            f"{report.repository} run {report.run_id} ({report.branch}): {report.verdict}",
            f"{report.detail[:1].upper()}{report.detail[1:]}.",
            f"Cost ${report.cost_usd:.4f}, {report.steps} steps, {report.duration_s:.0f} s.",
            "Reports: " + ", ".join(str(path) for path in paths),
        ]
    )


def _show_progress() -> None:
    """The repair's steps on standard error; the HTTP clients' own lines are left out."""
    logging.basicConfig(level=logging.INFO, format="ci-agent: %(message)s", stream=sys.stderr)
    for name in ("httpx2", "anthropic"):
        logging.getLogger(name).setLevel(logging.WARNING)


def format_failure(failure: CiFailure) -> str:
    """A plain-text summary of a failure, for a terminal."""
    lines = [
        f"{failure.repository}: run {failure.run_id} failed "
        f"({failure.workflow}, {failure.head_branch} at {failure.head_sha[:7]})",
        failure.run_url,
        f"Commit: {failure.commit_title}",
        f"Step: {failure.step_name or 'unknown'} (job {failure.job_name}"
        + (f", step {failure.step_number})" if failure.step_number is not None else ")"),
        f"Command: {failure.command or 'unknown'}",
        f"Exit code: {failure.exit_code if failure.exit_code is not None else 'unknown'}",
    ]
    if failure.key_lines:
        lines.append("Error lines:")
        lines.extend(f"  {line}" for line in failure.key_lines)
    shown = failure.output
    count = f"{shown.total_lines} lines" + (
        f", {shown.omitted_lines} left out" if shown.omitted_lines else ""
    )
    lines.append(f"Output ({count}):")
    lines.extend(f"  {line}" for line in shown.text.split("\n"))
    return "\n".join(lines)


def _tolerate_unencodable_output() -> None:
    """Replace what the console's encoding cannot show instead of crashing on it.

    On Windows, output to a pipe uses the ANSI code page, and CI logs contain characters it lacks.
    """
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="replace")

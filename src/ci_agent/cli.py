"""The ``ci-agent`` command."""

from __future__ import annotations

import argparse
import io
import sys
from collections.abc import Sequence
from pathlib import Path

import httpx2

from ci_agent.failure import CiFailure, FailureError, read_failure
from ci_agent.github import GitHubClient, GitHubError, check_repository
from ci_agent.settings import DEFAULT_ENV_FILE, SettingsError, load_settings

DESCRIPTION = "Read a failed CI run, find its cause and propose a verified fix."


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ci-agent",
        description=DESCRIPTION,
        epilog="So far it reads failures; the repair comes with the agent loop of ADR-0001.",
    )
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")
    show = commands.add_parser(
        "show-failure",
        help="show what failed in a GitHub Actions run",
        description="Read a failed run through the GitHub API and show the step that failed, "
        "its command, its error lines and the end of its output.",
    )
    show.add_argument("repository", help="the repository, as owner/name")
    which = show.add_mutually_exclusive_group(required=True)
    which.add_argument("--run", type=int, help="the run's id, the number at the end of its URL")
    which.add_argument("--branch", help="take the most recent failed run on this branch")
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    env_file: Path | None = DEFAULT_ENV_FILE,
    github_transport: httpx2.BaseTransport | None = None,
) -> int:
    """Run the command with ``argv`` (the process arguments by default); return the exit status.

    ``env_file`` and ``github_transport`` let the tests use their own settings and a fake GitHub.
    """
    _tolerate_unencodable_output()
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 0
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

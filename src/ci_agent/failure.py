"""What failed in a CI run: the failed job and step, the step's command, errors and output.

Everything here comes from the analyzed repository and its CI, so it is untrusted data (project
rules, rule 2): the texts are cleaned of escape and control characters and cut to a known size,
and the agent quotes them as data.
"""

from __future__ import annotations

from dataclasses import dataclass

from ci_agent.ci_log import Excerpt, clean_line, clean_log, excerpt, find_failed_section, key_lines
from ci_agent.github import GitHubClient, Job, Run, Step

_MAX_TITLE_CHARS = 200


class FailureError(Exception):
    """The run cannot be repaired: it did not fail, or it ran a fork's code."""


@dataclass(frozen=True)
class CiFailure:
    """A failed run, reduced to what the agent needs to look for the cause."""

    repository: str
    run_id: int
    run_url: str
    workflow: str
    head_sha: str
    head_branch: str
    #: The first line of the head commit's message.
    commit_title: str
    job_name: str
    job_url: str
    #: The step's name as the jobs API gives it ("Lint", "Run actions/checkout@v7").
    step_name: str
    step_number: int | None
    #: The step's script as the log shows it: the command that failed.
    command: str
    exit_code: int | None
    #: The ``##[error]`` messages of the step.
    errors: tuple[str, ...]
    #: The output lines that most likely state the error.
    key_lines: tuple[str, ...]
    output: Excerpt


def read_failure(github: GitHubClient, repository: str, run_id: int) -> CiFailure:
    """Read a failed run: its first failed job, that job's first failed step and its log."""
    run = github.run(repository, run_id)
    _check_run(run, repository)
    jobs = github.jobs(repository, run.id)
    job = next((job for job in jobs if job.conclusion == "failure"), None)
    if job is None:
        raise FailureError(f"run {run.id} of {repository} has no failed job")
    step = _first_failed_step(job)
    lines = clean_log(github.job_log(repository, job.id))
    section = find_failed_section(lines)
    output = section.output if section is not None else tuple(lines)
    message = run.head_commit.message if run.head_commit is not None else run.display_title
    return CiFailure(
        repository=run.repository.full_name,
        run_id=run.id,
        run_url=run.html_url,
        workflow=_text(run.name),
        head_sha=run.head_sha,
        head_branch=_text(run.head_branch or ""),
        commit_title=_text(message.split("\n", 1)[0])[:_MAX_TITLE_CHARS],
        job_name=_text(job.name),
        job_url=job.html_url,
        step_name=_text(step.name) if step is not None else "",
        step_number=step.number if step is not None else None,
        command=section.command if section is not None else "",
        exit_code=section.exit_code if section is not None else None,
        errors=section.errors if section is not None else (),
        key_lines=key_lines(output),
        output=excerpt(output),
    )


def _check_run(run: Run, repository: str) -> None:
    if run.status != "completed" or run.conclusion != "failure":
        raise FailureError(
            f"run {run.id} of {repository} did not fail "
            f"(status: {run.status}, conclusion: {run.conclusion})"
        )
    if run.repository.full_name.lower() != repository.lower():
        raise FailureError(f"run {run.id} belongs to {run.repository.full_name}, not {repository}")
    head = run.head_repository.full_name if run.head_repository is not None else None
    if head is None or head.lower() != run.repository.full_name.lower():
        raise FailureError(
            f"run {run.id} tested code from {head or 'an unknown repository'}: "
            "the agent never runs on a fork's code (ADR-0002)"
        )


def _first_failed_step(job: Job) -> Step | None:
    steps = sorted(job.steps, key=lambda step: step.number)
    return next((step for step in steps if step.conclusion == "failure"), None)


def _text(value: str) -> str:
    """A one-line text from the API, cleaned like a log line."""
    return clean_line(value.replace("\n", " ")).strip()

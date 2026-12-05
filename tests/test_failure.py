"""Tests for reading what failed in a run, against the fake GitHub and the recorded runs."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import SecretStr

from ci_agent.failure import CiFailure, FailureError, read_failure
from ci_agent.github import GitHubClient
from fake_github import REPOSITORY, RUNS, TOKEN, FakeGitHub, load_json


def read(kind: str, fake: FakeGitHub | None = None) -> CiFailure:
    fake = fake or FakeGitHub()
    with GitHubClient(SecretStr(TOKEN), transport=fake.transport()) as github:
        return read_failure(github, REPOSITORY, RUNS[kind].run_id)


def changed_run(kind: str, **changes: Any) -> FakeGitHub:
    """A fake GitHub whose run for ``kind`` is the recorded one with ``changes``."""
    run_id = RUNS[kind].run_id
    return FakeGitHub(runs={run_id: {**load_json("runs", run_id), **changes}})


@pytest.mark.parametrize("kind", sorted(RUNS))
def test_each_recorded_failure_is_read(kind: str) -> None:
    recorded = RUNS[kind]
    failure = read(kind)
    assert failure.repository == REPOSITORY
    assert failure.run_id == recorded.run_id
    assert failure.head_branch == recorded.branch
    assert failure.workflow == "CI"
    assert failure.job_name == "check"
    assert failure.step_name == recorded.step
    assert failure.command == recorded.command
    assert failure.exit_code == recorded.exit_code
    assert failure.key_lines
    assert failure.output.text


def test_the_commit_title_is_the_first_line_of_the_message() -> None:
    failure = read("lint")
    assert failure.commit_title == "feat: list the catalog's product codes"
    assert failure.step_number is not None
    assert failure.run_url.endswith(f"/actions/runs/{RUNS['lint'].run_id}")


def test_a_run_that_did_not_fail_is_refused() -> None:
    fake = changed_run("lint", conclusion="success")
    with pytest.raises(FailureError, match="did not fail"):
        read("lint", fake)


def test_a_run_still_in_progress_is_refused() -> None:
    fake = changed_run("lint", status="in_progress", conclusion=None)
    with pytest.raises(FailureError, match="status: in_progress"):
        read("lint", fake)


def test_a_run_of_a_fork_is_refused() -> None:
    fake = changed_run("test", head_repository={"full_name": "someone/ci-repair-playground"})
    with pytest.raises(FailureError, match="never runs on a fork's code"):
        read("test", fake)


def test_a_run_without_a_head_repository_is_refused() -> None:
    fake = changed_run("test", head_repository=None)
    with pytest.raises(FailureError, match="an unknown repository"):
        read("test", fake)


def test_a_run_of_another_repository_is_refused() -> None:
    other = {"full_name": "someone/else"}
    fake = changed_run("test", repository=other, head_repository=other)
    with pytest.raises(FailureError, match="belongs to someone/else"):
        read("test", fake)


def test_untrusted_titles_are_cleaned_and_cut() -> None:
    message = "\x1b[31mfix\x1b[0m: " + "a" * 500 + "\nbody"
    fake = changed_run("config", head_commit={"message": message}, name="CI\n\x07evil")
    failure = read("config", fake)
    assert failure.commit_title == ("fix: " + "a" * 500)[:200]
    assert failure.workflow == "CI evil"


def test_without_a_head_commit_the_display_title_is_used() -> None:
    fake = changed_run("config", head_commit=None, display_title="chore: tidy")
    assert read("config", fake).commit_title == "chore: tidy"


def test_a_run_without_a_failed_job_is_refused() -> None:
    run_id = RUNS["typing"].run_id
    jobs = load_json("jobs", run_id)
    for job in jobs["jobs"]:
        job["conclusion"] = "success"
    with pytest.raises(FailureError, match="has no failed job"):
        read("typing", FakeGitHub(jobs={run_id: jobs}))


def test_a_job_without_a_failed_step_still_shows_its_log() -> None:
    run_id = RUNS["lint"].run_id
    jobs = load_json("jobs", run_id)
    for step in jobs["jobs"][0]["steps"]:
        step["conclusion"] = "success"
    failure = read("lint", FakeGitHub(jobs={run_id: jobs}))
    assert (failure.step_name, failure.step_number) == ("", None)
    assert failure.command == "ruff check ."

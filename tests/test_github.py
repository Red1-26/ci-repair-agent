"""Tests for the read-only GitHub client, against the fake GitHub."""

from __future__ import annotations

from datetime import UTC, datetime

import httpx2
import pytest
from pydantic import SecretStr

from ci_agent import github as github_module
from ci_agent.github import GitHubClient, GitHubError, check_repository
from fake_github import LOG_HOST, REPOSITORY, RUNS, TOKEN, FakeGitHub, load_json, load_log


@pytest.fixture
def fake() -> FakeGitHub:
    return FakeGitHub()


def connect(fake: FakeGitHub, token: str = TOKEN) -> GitHubClient:
    return GitHubClient(SecretStr(token), transport=fake.transport())


def test_reads_a_run(fake: FakeGitHub) -> None:
    with connect(fake) as github:
        run = github.run(REPOSITORY, RUNS["lint"].run_id)
    assert (run.head_branch, run.status, run.conclusion) == ("break/lint", "completed", "failure")
    assert run.head_repository is not None
    assert run.head_repository.full_name == REPOSITORY
    assert run.head_commit is not None
    assert run.head_commit.message.startswith("feat: list the catalog's product codes")


def test_reads_a_repository(fake: FakeGitHub) -> None:
    with connect(fake) as github:
        repository = github.repository(REPOSITORY)
    assert (repository.full_name, repository.private) == (REPOSITORY, False)


def test_reads_the_parents_and_dates_of_a_commit(fake: FakeGitHub) -> None:
    child, parent = "1" * 40, "0" * 40
    fake.commits[child] = {
        "sha": child,
        "message": "fix: parse the header",
        "author": {"name": "someone", "date": "2026-08-14T10:22:31Z"},
        "committer": {"name": "GitHub", "date": "2026-08-14T12:30:00+02:00"},
        "parents": [{"sha": parent, "url": f"https://api.github.com/x/{parent}"}],
    }
    with connect(fake) as github:
        commit = github.commit(REPOSITORY, child)
    assert commit.parent_shas == (parent,)
    assert commit.author.date == datetime(2026, 8, 14, 10, 22, 31, tzinfo=UTC)
    assert commit.committer.date == datetime(2026, 8, 14, 10, 30, tzinfo=UTC)


def test_finds_the_runs_of_a_commit(fake: FakeGitHub) -> None:
    recorded = load_json("runs", RUNS["lint"].run_id)
    fake.runs[1] = {
        **recorded,
        "id": 1,
        "conclusion": "success",
        "workflow_id": 7,
        "created_at": "2026-12-05T10:00:00Z",
    }
    with connect(fake) as github:
        runs = github.runs_for_commit(REPOSITORY, recorded["head_sha"])
    assert sorted(run.id for run in runs) == [1, RUNS["lint"].run_id]
    assert fake.requests[-1].url.params["head_sha"] == recorded["head_sha"]
    [passed] = [run for run in runs if run.id == 1]
    assert (passed.workflow_id, passed.created_at) == (7, datetime(2026, 12, 5, 10, tzinfo=UTC))


def test_finds_the_latest_failed_run_of_a_branch(fake: FakeGitHub) -> None:
    with connect(fake) as github:
        run = github.latest_failed_run(REPOSITORY, "break/typing")
    assert run.id == RUNS["typing"].run_id
    params = fake.requests[-1].url.params
    assert (params["branch"], params["status"]) == ("break/typing", "failure")


def test_a_branch_without_a_failed_run_is_an_error(fake: FakeGitHub) -> None:
    with connect(fake) as github, pytest.raises(GitHubError, match="no failed run on branch"):
        github.latest_failed_run(REPOSITORY, "main")


def test_reads_the_jobs_and_their_steps(fake: FakeGitHub) -> None:
    with connect(fake) as github:
        jobs = github.jobs(REPOSITORY, RUNS["test"].run_id)
    assert [job.name for job in jobs] == ["check"]
    assert [step.name for step in jobs[0].steps if step.conclusion == "failure"] == ["Test"]
    assert fake.requests[-1].url.params["filter"] == "latest"


def test_a_log_is_fetched_from_the_redirect_without_the_token(fake: FakeGitHub) -> None:
    job_id = RUNS["config"].job_id
    with connect(fake) as github:
        text = github.job_log(REPOSITORY, job_id)
    assert text == load_log(job_id).decode("utf-8")
    to_api, to_storage = fake.requests
    assert to_api.headers["authorization"] == f"Bearer {TOKEN}"
    assert to_storage.url.host == LOG_HOST
    assert "authorization" not in to_storage.headers


def test_only_get_requests_are_sent(fake: FakeGitHub) -> None:
    recorded = RUNS["dependency"]
    with connect(fake) as github:
        github.run(REPOSITORY, recorded.run_id)
        github.jobs(REPOSITORY, recorded.run_id)
        github.job_log(REPOSITORY, recorded.job_id)
    assert {request.method for request in fake.requests} == {"GET"}


@pytest.mark.parametrize(
    ("status", "words"),
    [
        (401, "invalid or has expired"),
        (403, "lacks a permission"),
        (404, "no access to this repository"),
        (410, "logs expire after 90 days"),
        (500, "HTTP 500"),
    ],
)
def test_refusals_become_clear_errors(fake: FakeGitHub, status: int, words: str) -> None:
    fake.failures[f"/repos/{REPOSITORY}/actions/runs/1"] = status
    with connect(fake) as github, pytest.raises(GitHubError) as caught:
        github.run(REPOSITORY, 1)
    assert words in str(caught.value)
    assert TOKEN not in str(caught.value)


def test_a_wrong_token_is_refused(fake: FakeGitHub) -> None:
    with connect(fake, "github_pat_wrong") as github, pytest.raises(GitHubError, match="expired"):
        github.run(REPOSITORY, RUNS["lint"].run_id)


def flaky(
    fake: FakeGitHub,
    *,
    failures: int,
    host: str = "api.github.com",
    error: type[httpx2.RequestError],
) -> httpx2.MockTransport:
    """The fake GitHub, behind a connection to ``host`` that fails ``failures`` times first."""
    failed = 0

    def answer(request: httpx2.Request) -> httpx2.Response:
        nonlocal failed
        if request.url.host == host and failed < failures:
            failed += 1
            raise error("the connection dropped", request=request)
        return fake.answer(request)

    return httpx2.MockTransport(answer)


def patient(transport: httpx2.BaseTransport, pauses: list[float]) -> GitHubClient:
    """A client that records its pauses instead of sleeping."""
    return GitHubClient(SecretStr(TOKEN), transport=transport, sleep=pauses.append)


@pytest.mark.parametrize("error", [httpx2.ConnectError, httpx2.ReadTimeout, httpx2.ReadError])
def test_a_failed_connection_is_tried_again(
    fake: FakeGitHub, error: type[httpx2.RequestError]
) -> None:
    pauses: list[float] = []
    with patient(flaky(fake, failures=2, error=error), pauses) as github:
        run = github.run(REPOSITORY, RUNS["lint"].run_id)
    assert run.id == RUNS["lint"].run_id
    assert pauses == [1.0, 2.0]


def test_an_unreachable_github_is_tried_a_limited_number_of_times(fake: FakeGitHub) -> None:
    pauses: list[float] = []
    transport = flaky(fake, failures=99, error=httpx2.ConnectError)
    with patient(transport, pauses) as github, pytest.raises(GitHubError) as caught:
        github.run(REPOSITORY, 1)
    assert str(caught.value) == "GitHub run 1: no answer (ConnectError) after 3 attempts"
    assert pauses == [1.0, 2.0]


def test_an_answer_from_github_is_never_asked_again(fake: FakeGitHub) -> None:
    fake.failures[f"/repos/{REPOSITORY}/actions/runs/1"] = 502
    pauses: list[float] = []
    with patient(fake.transport(), pauses) as github, pytest.raises(GitHubError, match="502"):
        github.run(REPOSITORY, 1)
    assert len(fake.requests) == 1
    assert pauses == []


def test_a_download_cut_short_starts_again(fake: FakeGitHub) -> None:
    job_id = RUNS["typing"].job_id
    pauses: list[float] = []
    transport = flaky(fake, failures=1, host=LOG_HOST, error=httpx2.ReadError)
    with patient(transport, pauses) as github:
        text = github.job_log(REPOSITORY, job_id)
    assert text == load_log(job_id).decode("utf-8")
    assert pauses == [1.0]
    # The API is asked once: only the download, which failed, is sent again.
    assert [request.url.host for request in fake.requests] == ["api.github.com", LOG_HOST]


def test_one_attempt_at_least() -> None:
    with pytest.raises(ValueError, match="at least one attempt"):
        GitHubClient(SecretStr(TOKEN), attempts=0)


def test_a_log_redirect_to_plain_http_is_refused() -> None:
    def redirect(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(302, headers={"location": "http://example.com/log.txt"})

    github = GitHubClient(SecretStr(TOKEN), transport=httpx2.MockTransport(redirect))
    with github, pytest.raises(GitHubError, match="not HTTPS"):
        github.job_log(REPOSITORY, 1)


def test_a_log_too_large_is_refused(fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(github_module, "MAX_LOG_BYTES", 1000)
    with connect(fake) as github, pytest.raises(GitHubError, match="larger than 1000 bytes"):
        github.job_log(REPOSITORY, RUNS["lint"].job_id)


def test_an_empty_token_is_refused() -> None:
    with pytest.raises(ValueError, match="empty"):
        GitHubClient(SecretStr("  "))


def test_the_client_does_not_show_its_token(fake: FakeGitHub) -> None:
    with connect(fake) as github:
        assert TOKEN not in repr(github)


@pytest.mark.parametrize(
    "name", ["Red1-26/ci-repair-playground", "a/b", "owner/name.with-dots_and-dashes"]
)
def test_valid_repository_names(name: str) -> None:
    assert check_repository(name) == name


@pytest.mark.parametrize(
    "name",
    [
        "",
        "owner",
        "owner/",
        "/name",
        "owner/name/extra",
        "owner/..",
        "owner/.",
        "own er/name",
        "-owner/name",
        "owner/name?per_page=1",
        "../../etc/passwd",
    ],
)
def test_invalid_repository_names(name: str) -> None:
    with pytest.raises(ValueError, match="not a repository name"):
        check_repository(name)


@pytest.mark.parametrize("sha", ["main", "f1ace1c", "../" + "0" * 38, "F" * 40, "0" * 41])
@pytest.mark.parametrize("method", ["tarball", "commit", "runs_for_commit"])
def test_a_commit_is_named_by_its_full_sha(fake: FakeGitHub, method: str, sha: str) -> None:
    with connect(fake) as github, pytest.raises(ValueError, match="not a full commit SHA"):
        getattr(github, method)(REPOSITORY, sha)
    assert fake.requests == []


def test_an_archive_too_large_is_refused(fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch) -> None:
    sha = "0" * 40
    fake.tarballs[sha] = b"x" * 2000
    monkeypatch.setattr(github_module, "MAX_TARBALL_BYTES", 1000)
    with connect(fake) as github, pytest.raises(GitHubError, match="larger than 1000 bytes"):
        github.tarball(REPOSITORY, sha)

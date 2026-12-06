"""A read-only GitHub client: a repository, its workflow runs, their jobs and logs, a commit's
parents and dates, and the repository's code at a commit (project rules, rule 3).

It only sends GET requests. The token is a fine-grained personal access token limited to read
access (Actions and Contents). It goes in the Authorization header of requests to the API and
nowhere else: never in a URL, a log or an error message. GitHub answers a log download with a
redirect to a storage address, which is fetched without the token; so does an archive download.

Everything the API returns about a run (names, branches, commit messages) comes from the analyzed
repository: it is data, never instructions (project rules, rule 2).

A request whose connection fails (refused, dropped, timed out) is sent again, a limited number of
times: every request is a GET, so sending it again changes nothing on GitHub's side. A request that
GitHub answered, even with an error, is never sent again.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable
from datetime import datetime
from types import TracebackType
from typing import Any, Self

import httpx2
from pydantic import BaseModel, ConfigDict, SecretStr

API_URL = "https://api.github.com"
API_VERSION = "2022-11-28"
USER_AGENT = "ci-repair-agent"
#: How many times a request is sent when its connection fails, the first time included.
ATTEMPTS = 3
#: The pause before the second attempt; it doubles before each next one.
FIRST_PAUSE_S = 1.0
# The failures worth another attempt: the connection, not GitHub's answer.
_CONNECTION_FAILURES = (httpx2.NetworkError, httpx2.TimeoutException, httpx2.RemoteProtocolError)
# A job log is a few hundred kilobytes; anything far bigger is not worth reading whole.
MAX_LOG_BYTES = 20 * 1024 * 1024
# A compressed archive of the repository at one commit: Phase 1 repairs small repositories.
MAX_TARBALL_BYTES = 100 * 1024 * 1024
_SHA = re.compile(r"[0-9a-f]{40}")
_REDIRECTS = frozenset({301, 302, 303, 307, 308})
# owner/name, as GitHub allows them: no path separator, nothing that leaves /repos/{owner}/{name}.
_REPOSITORY = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}")
_STATUS_MESSAGES = {
    401: "the token is invalid or has expired (CI_AGENT_GITHUB_TOKEN)",
    403: "access refused: the token lacks a permission (Actions: read, Contents: read), "
    "or the rate limit is reached",
    404: "not found, or the token has no access to this repository",
    410: "gone: GitHub no longer keeps it (logs expire after 90 days)",
}


logger = logging.getLogger(__name__)


class GitHubError(Exception):
    """GitHub refused a request or could not be reached. The message never contains the token."""


def check_repository(name: str) -> str:
    """``name`` if it is an ``owner/name`` repository name, else ``ValueError``."""
    if not _REPOSITORY.fullmatch(name) or name.split("/")[1] in {".", ".."}:
        raise ValueError(f"not a repository name (owner/name): {name!r}")
    return name


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")


class RepositoryRef(_Model):
    full_name: str


class Repository(_Model):
    """A repository, with the fields the benchmark reads."""

    full_name: str
    private: bool
    default_branch: str = ""


class HeadCommit(_Model):
    message: str = ""


class Run(_Model):
    """A workflow run, with the fields the agent reads."""

    id: int
    name: str = ""
    head_branch: str | None = None
    head_sha: str
    status: str
    conclusion: str | None = None
    event: str = ""
    html_url: str = ""
    display_title: str = ""
    head_commit: HeadCommit | None = None
    repository: RepositoryRef
    # The repository the tested code comes from: another one for a pull request from a fork.
    head_repository: RepositoryRef | None = None
    workflow_id: int | None = None
    created_at: datetime | None = None


class CommitRef(_Model):
    sha: str


class Signature(_Model):
    date: datetime


class Commit(_Model):
    """A commit from the Git database: its parents and dates, never its files or message."""

    sha: str
    parents: tuple[CommitRef, ...] = ()
    author: Signature
    committer: Signature

    @property
    def parent_shas(self) -> tuple[str, ...]:
        return tuple(parent.sha for parent in self.parents)


class Step(_Model):
    name: str
    number: int
    conclusion: str | None = None


class Job(_Model):
    id: int
    name: str
    conclusion: str | None = None
    html_url: str = ""
    steps: tuple[Step, ...] = ()


class _Jobs(_Model):
    jobs: tuple[Job, ...]


class _Runs(_Model):
    workflow_runs: tuple[Run, ...]


class GitHubClient:
    """GET requests to the GitHub API with a read-only token. Use it as a context manager."""

    def __init__(
        self,
        token: SecretStr,
        *,
        transport: httpx2.BaseTransport | None = None,
        timeout: float = 30.0,
        attempts: int = ATTEMPTS,
        first_pause_s: float = FIRST_PAUSE_S,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        value = token.get_secret_value()
        if not value.strip():
            raise ValueError("the GitHub token is empty")
        if attempts < 1:
            raise ValueError("a request needs at least one attempt")
        self._attempts = attempts
        self._first_pause_s = first_pause_s
        self._sleep = sleep
        self._authorization = {"Authorization": f"Bearer {value}"}
        self._client = httpx2.Client(
            base_url=API_URL,
            headers={
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": API_VERSION,
                "User-Agent": USER_AGENT,
            },
            timeout=timeout,
            transport=transport,
            follow_redirects=False,
        )

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    def repository(self, repository: str) -> Repository:
        """The repository itself: whether it is private, its default branch."""
        path = f"/repos/{check_repository(repository)}"
        return Repository.model_validate(self._json(path, what=f"repository {repository}"))

    def commit(self, repository: str, sha: str) -> Commit:
        """A commit's parents and dates (a full SHA), from the Git database."""
        path = f"/repos/{check_repository(repository)}/git/commits/{_full_sha(sha)}"
        return Commit.model_validate(self._json(path, what=f"commit {sha[:7]}"))

    def run(self, repository: str, run_id: int) -> Run:
        """One workflow run."""
        path = f"/repos/{check_repository(repository)}/actions/runs/{int(run_id)}"
        return Run.model_validate(self._json(path, what=f"run {run_id}"))

    def runs_for_commit(self, repository: str, sha: str) -> tuple[Run, ...]:
        """The workflow runs of commit ``sha`` (a full SHA), up to 100: a commit has a few."""
        path = f"/repos/{check_repository(repository)}/actions/runs"
        params: dict[str, str | int] = {"head_sha": _full_sha(sha), "per_page": 100}
        runs = self._json(path, params, what=f"runs of commit {sha[:7]}")
        return _Runs.model_validate(runs).workflow_runs

    def latest_failed_run(self, repository: str, branch: str) -> Run:
        """The most recent failed run on ``branch``."""
        path = f"/repos/{check_repository(repository)}/actions/runs"
        params = {"branch": branch, "status": "failure", "per_page": 1}
        runs = _Runs.model_validate(self._json(path, params, what="runs")).workflow_runs
        if not runs:
            raise GitHubError(f"no failed run on branch {branch!r} of {repository}")
        return runs[0]

    def jobs(self, repository: str, run_id: int) -> tuple[Job, ...]:
        """The jobs of the run's latest attempt (up to 100: more is not a Phase 1 case)."""
        path = f"/repos/{check_repository(repository)}/actions/runs/{int(run_id)}/jobs"
        params = {"filter": "latest", "per_page": 100}
        return _Jobs.model_validate(self._json(path, params, what=f"jobs of run {run_id}")).jobs

    def job_log(self, repository: str, job_id: int) -> str:
        """The plain-text log of one job, as GitHub stores it."""
        path = f"/repos/{check_repository(repository)}/actions/jobs/{int(job_id)}/logs"
        return _decode(self._redirected(path, what=f"log of job {job_id}", limit=MAX_LOG_BYTES))

    def tarball(self, repository: str, sha: str) -> bytes:
        """The repository's files at commit ``sha`` (a full SHA), as a gzipped tar archive."""
        path = f"/repos/{check_repository(repository)}/tarball/{_full_sha(sha)}"
        return self._redirected(path, what=f"archive of {sha[:7]}", limit=MAX_TARBALL_BYTES)

    def _redirected(self, path: str, *, what: str, limit: int) -> bytes:
        """A download the API answers with a redirect, followed without the token."""
        response = self._get(path, None, what=what)
        if response.status_code in _REDIRECTS:
            location = response.headers.get("location", "")
            if not location.startswith("https://"):
                raise GitHubError(f"GitHub {what}: redirected to an address that is not HTTPS")
            return self._download(location, what=what, limit=limit)
        _check_status(response, what)
        if len(response.content) > limit:
            raise GitHubError(f"GitHub {what}: larger than {limit} bytes")
        return response.content

    def _get(self, path: str, params: dict[str, str | int] | None, *, what: str) -> httpx2.Response:
        return self._retrying(
            lambda: self._client.get(path, params=params, headers=self._authorization), what=what
        )

    def _retrying[T](self, request: Callable[[], T], *, what: str) -> T:
        """``request()``, sent again when its connection fails, up to ``attempts`` times."""
        pause = self._first_pause_s
        for attempt in range(1, self._attempts + 1):
            try:
                return request()
            except _CONNECTION_FAILURES as error:
                failure = type(error).__name__
                if attempt == self._attempts:
                    raise GitHubError(
                        f"GitHub {what}: no answer ({failure}) after {attempt} attempts"
                    ) from error
                logger.info("GitHub %s: no answer (%s), trying again in %g s", what, failure, pause)
                self._sleep(pause)
                pause *= 2
            except httpx2.HTTPError as error:
                raise GitHubError(f"GitHub {what}: no answer ({type(error).__name__})") from error
        raise AssertionError("the loop returns or raises")

    def _json(self, path: str, params: dict[str, str | int] | None = None, *, what: str) -> Any:
        response = self._get(path, params, what=what)
        _check_status(response, what)
        try:
            return response.json()
        except ValueError as error:
            raise GitHubError(f"GitHub {what}: the answer is not JSON") from error

    def _download(self, url: str, *, what: str, limit: int) -> bytes:
        """Fetch a redirect target without the token, up to ``limit`` bytes.

        A download cut short starts again from its first byte.
        """

        def fetch() -> bytes:
            chunks: list[bytes] = []
            size = 0
            with self._client.stream("GET", url) as response:
                _check_status(response, what)
                for chunk in response.iter_bytes():
                    size += len(chunk)
                    if size > limit:
                        raise GitHubError(f"GitHub {what}: larger than {limit} bytes")
                    chunks.append(chunk)
            return b"".join(chunks)

        return self._retrying(fetch, what=what)


def _full_sha(sha: str) -> str:
    """``sha`` if it is a full commit SHA, else ``ValueError``: nothing else goes in a path."""
    if not _SHA.fullmatch(sha):
        raise ValueError(f"not a full commit SHA: {sha!r}")
    return sha


def _check_status(response: httpx2.Response, what: str) -> None:
    if response.status_code != 200:
        reason = _STATUS_MESSAGES.get(response.status_code, f"HTTP {response.status_code}")
        raise GitHubError(f"GitHub {what}: {reason}")


def _decode(content: bytes) -> str:
    return content.decode("utf-8", errors="replace")

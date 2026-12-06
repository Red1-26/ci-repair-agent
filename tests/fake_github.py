"""A fake GitHub API for the tests, serving runs recorded from the demo repository.

``tests/fixtures/playground`` holds the five red runs of Red1-26/ci-repair-playground, recorded on
2026-12-05: the run and its jobs as the API returned them, trimmed to the fields the agent reads,
and each job's log unchanged. Like api.github.com, the fake answers a log or archive request with a
redirect to another host, which serves it. Archives are made by the tests (``tarballs.py``).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx2

FIXTURES = Path(__file__).parent / "fixtures" / "playground"
REPOSITORY = "Red1-26/ci-repair-playground"
TOKEN = "github_pat_test_only_0123456789"
LOG_HOST = "results.example.blob.core.windows.net"


@dataclass(frozen=True)
class RecordedRun:
    branch: str
    run_id: int
    job_id: int
    #: The name of the step that failed, and the command the log shows for it.
    step: str
    command: str
    exit_code: int


RUNS = {
    "test": RecordedRun("break/test", 47549228699, 145764829327, "Test", "pytest", 1),
    "lint": RecordedRun("break/lint", 47549252529, 145764904166, "Lint", "ruff check .", 1),
    "typing": RecordedRun("break/typing", 47549283677, 145765001850, "Type check", "mypy", 1),
    "dependency": RecordedRun(
        "break/dependency", 47549311922, 145765088698, "Type check", "mypy", 1
    ),
    "config": RecordedRun("break/config", 47549333029, 145765155462, "Test", "pytest", 5),
}


def load_json(kind: str, run_id: int) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((FIXTURES / kind / f"{run_id}.json").read_text("utf-8"))
    return data


def load_log(job_id: int) -> bytes:
    return (FIXTURES / "logs" / f"{job_id}.txt").read_bytes()


@dataclass
class FakeGitHub:
    """Answers like GitHub for the recorded runs, the repository and the commits it is given;
    anything else is a 404."""

    #: The repository document.
    repository: dict[str, Any] = field(
        default_factory=lambda: {
            "full_name": REPOSITORY,
            "private": False,
            "default_branch": "main",
        }
    )
    #: Commit documents of the Git database, by SHA.
    commits: dict[str, dict[str, Any]] = field(default_factory=dict[str, dict[str, Any]])
    #: Run documents served instead of the recorded ones, by run id.
    runs: dict[int, dict[str, Any]] = field(default_factory=dict[int, dict[str, Any]])
    #: Jobs documents served instead of the recorded ones, by run id.
    jobs: dict[int, dict[str, Any]] = field(default_factory=dict[int, dict[str, Any]])
    #: Status codes to answer instead, by URL path.
    failures: dict[str, int] = field(default_factory=dict[str, int])
    #: Repository archives, by commit SHA.
    tarballs: dict[str, bytes] = field(default_factory=dict[str, bytes])
    requests: list[httpx2.Request] = field(default_factory=list[httpx2.Request])

    def transport(self) -> httpx2.MockTransport:
        return httpx2.MockTransport(self.answer)

    def answer(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        path = request.url.path
        if request.method != "GET":
            return httpx2.Response(405)
        if path in self.failures:
            return httpx2.Response(self.failures[path], json={"message": "refused"})
        if request.url.host == LOG_HOST:
            return self._log(path)
        if request.url.host != "api.github.com":
            return httpx2.Response(404)
        if request.headers.get("authorization") != f"Bearer {TOKEN}":
            return httpx2.Response(401, json={"message": "Bad credentials"})
        if path.startswith(f"/repos/{REPOSITORY}/tarball/"):
            sha = path.removeprefix(f"/repos/{REPOSITORY}/tarball/")
            location = f"https://{LOG_HOST}/archives/{sha}.tar.gz?sig=signed"
            return httpx2.Response(302, headers={"location": location})
        if path == f"/repos/{REPOSITORY}":
            return httpx2.Response(200, json=self.repository)
        if path.startswith(f"/repos/{REPOSITORY}/git/commits/"):
            sha = path.removeprefix(f"/repos/{REPOSITORY}/git/commits/")
            if sha in self.commits:
                return httpx2.Response(200, json=self.commits[sha])
            return httpx2.Response(404, json={"message": "Not Found"})
        return self._api(request, path.removeprefix(f"/repos/{REPOSITORY}/actions/"))

    def _api(self, request: httpx2.Request, rest: str) -> httpx2.Response:
        parts = rest.split("/")
        if parts == ["runs"]:
            head_sha = request.url.params.get("head_sha")
            if head_sha is not None:
                every = {r.run_id: load_json("runs", r.run_id) for r in RUNS.values()} | self.runs
                found = [run for run in every.values() if run["head_sha"] == head_sha]
            else:
                branch = request.url.params.get("branch")
                found = [load_json("runs", r.run_id) for r in RUNS.values() if r.branch == branch]
            return httpx2.Response(200, json={"total_count": len(found), "workflow_runs": found})
        if len(parts) == 2 and parts[0] == "runs" and parts[1].isdigit():
            run_id = int(parts[1])
            if run_id in self.runs:
                return httpx2.Response(200, json=self.runs[run_id])
            if (FIXTURES / "runs" / f"{run_id}.json").exists():
                return httpx2.Response(200, json=load_json("runs", run_id))
        if len(parts) == 3 and parts[0] == "runs" and parts[2] == "jobs" and parts[1].isdigit():
            if int(parts[1]) in self.jobs:
                return httpx2.Response(200, json=self.jobs[int(parts[1])])
            if (FIXTURES / "jobs" / f"{parts[1]}.json").exists():
                return httpx2.Response(200, json=load_json("jobs", int(parts[1])))
        if len(parts) == 3 and parts[0] == "jobs" and parts[2] == "logs" and parts[1].isdigit():
            location = f"https://{LOG_HOST}/logs/{parts[1]}.txt?sig=signed"
            return httpx2.Response(302, headers={"location": location})
        return httpx2.Response(404, json={"message": "Not Found"})

    def _log(self, path: str) -> httpx2.Response:
        if path.startswith("/archives/"):
            sha = path.removeprefix("/archives/").removesuffix(".tar.gz")
            if sha in self.tarballs:
                return httpx2.Response(200, content=self.tarballs[sha])
            return httpx2.Response(404)
        name = path.removeprefix("/logs/")
        job_id = name.removesuffix(".txt")
        if job_id.isdigit() and (FIXTURES / "logs" / name).exists():
            return httpx2.Response(200, content=load_log(int(job_id)))
        return httpx2.Response(404)

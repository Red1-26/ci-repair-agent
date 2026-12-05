"""Tests for ``ci-agent fix``, end to end and offline: a fake GitHub serving the recorded break/lint
run and an archive made for the test, a fake docker that reads the checkout each container mounts,
and Claude's responses replayed through the real SDK.
"""

from __future__ import annotations

import json
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx2
import pytest

from ci_agent import repair as repair_module
from ci_agent.cli import main
from ci_agent.failure import CiFailure
from ci_agent.github import GitHubClient
from ci_agent.patch import unified_diff
from ci_agent.sandbox import WORK, Completed
from ci_agent.spend import SpendLedger
from fake_claude import FakeClaude, reply, text, thinking, tool_use
from fake_docker import Call, FakeDocker, done
from fake_github import REPOSITORY, RUNS, TOKEN, FakeGitHub, load_json
from tarballs import make_tarball

KEY = "sk-ant-repair-test-key-0123456789"
RUN_ID = RUNS["lint"].run_id
HEAD_SHA: str = load_json("runs", RUN_ID)["head_sha"]

PYPROJECT = """\
[project]
name = "invoicer"
version = "0.1.0"
dependencies = []

[project.optional-dependencies]
dev = ["mypy==2.4.1", "pytest==9.2.0", "ruff==0.17.6"]
"""

CATALOG = '''\
"""A small product catalog, and invoice lines built from it."""

from collections.abc import Iterator
from dataclasses import dataclass
from decimal import Decimal
'''

FIX = unified_diff(
    "src/invoicer/catalog.py",
    CATALOG,
    CATALOG.replace("from collections.abc import Iterator\n", ""),
)

PASSED = " 10 passed in 0.21s ".center(78, "=") + "\n"


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for variable in ("CI_AGENT_GITHUB_TOKEN", "CI_AGENT_ANTHROPIC_API_KEY", "CI_AGENT_BUDGET_USD"):
        monkeypatch.delenv(variable, raising=False)


@pytest.fixture
def env_file(tmp_path: Path) -> Path:
    path = tmp_path / ".env"
    path.write_bytes(f"CI_AGENT_GITHUB_TOKEN={TOKEN}\nCI_AGENT_ANTHROPIC_API_KEY={KEY}\n".encode())
    return path


def github() -> FakeGitHub:
    files = {
        "pyproject.toml": PYPROJECT,
        "src/invoicer/catalog.py": CATALOG,
        "tests/test_catalog.py": "def test_codes() -> None:\n    assert True\n",
    }
    return FakeGitHub(tarballs={HEAD_SHA: make_tarball(files)})


def playground_docker(*, lint_fails: bool = True) -> FakeDocker:
    """Lint fails while catalog.py imports Iterator; the other commands pass."""

    def answer(call: Call) -> Completed:
        if call.args[:1] == ("version",):
            return done(output="29.10.1\n")
        if call.args[0] != "run" or call.entrypoint in ("chown", "python"):
            return done()  # the image, the volume and its install
        mounts = [m for m in call.options("--mount") if f"target={WORK}," in m]
        checkout = Path(mounts[0].split("source=", 1)[1].split(",", 1)[0])
        catalog = (checkout / "src/invoicer/catalog.py").read_text("utf-8")
        linting = call.entrypoint == "ruff" and "check" in call.args
        if linting and lint_fails and "Iterator" in catalog:
            return done(1, "F401 [*] `collections.abc.Iterator` imported but unused\n")
        if call.entrypoint == "pytest":
            return done(0, PASSED)
        return done(0, "All checks passed!\n")

    return FakeDocker(answer=answer)


def lint_repair(patch: str = FIX) -> list[dict[str, Any] | int]:
    return [
        reply(thinking(), tool_use("run_command", {"name": "lint"})),
        reply(tool_use("apply_patch", {"patch": patch})),
        reply(*(tool_use("run_command", {"name": n}) for n in ("lint", "format", "typecheck"))),
        reply(
            text("The import was unused; I removed it. Every check passes."), stop_reason="end_turn"
        ),
    ]


def fix(
    tmp_path: Path,
    env_file: Path,
    claude: FakeClaude,
    docker: FakeDocker,
    *extra: str,
) -> int:
    return main(
        ["fix", REPOSITORY, "--run", str(RUN_ID), "--reports", str(tmp_path / "reports"), *extra],
        env_file=env_file,
        github_transport=github().transport(),
        anthropic_transport=claude_transport(claude),
        docker=docker,
        ledger_path=tmp_path / "var" / "spend.json",
    )


def claude_transport(claude: FakeClaude) -> httpx2.MockTransport:
    return httpx2.MockTransport(claude.handle)


def reports(tmp_path: Path) -> tuple[dict[str, Any], str]:
    (json_path,) = (tmp_path / "reports").glob("*.json")
    (markdown_path,) = (tmp_path / "reports").glob("*.md")
    assert json_path.stem == markdown_path.stem
    assert json_path.stem.startswith(f"Red1-26-ci-repair-playground-{RUN_ID}-")
    return json.loads(json_path.read_text("utf-8")), markdown_path.read_text("utf-8")


def test_a_repair_is_verified_and_reported(
    tmp_path: Path, env_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    claude = FakeClaude(lint_repair())
    assert fix(tmp_path, env_file, claude, playground_docker()) == 0
    data, markdown = reports(tmp_path)
    assert data["verdict"] == "verified"
    assert data["command"] == "lint"
    assert data["ci_command"] == "ruff check ."
    assert data["steps"] == 4
    assert Decimal(data["cost_usd"]) > 0
    assert data["changed_files"] == ["src/invoicer/catalog.py"]
    assert "-from collections.abc import Iterator" in data["diff"]
    assert data["explanation"] == "The import was unused; I removed it. Every check passes."
    assert data["reproduction"]["exit_code"] == 1
    assert data["baseline"] == {"passed": 10}
    assert data["verification"]["verified"] is True
    assert [r["name"] for r in data["verification"]["results"]] == [
        "lint",
        "format",
        "typecheck",
        "test",
    ]
    assert data["agent"]["outcome"] == "finished"
    assert data["agent"]["model"] == "claude-haiku-5-5"
    assert "**Verified**" in markdown
    assert "```diff" in markdown
    # Every call was paid for and counted in the ledger.
    ledger = SpendLedger(tmp_path / "var" / "spend.json")
    assert ledger.total() == Decimal(data["cost_usd"])
    out = capsys.readouterr().out
    assert f"run {RUN_ID} (break/lint): verified" in out


def test_no_secret_reaches_the_reports_or_the_output(
    tmp_path: Path, env_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fix(tmp_path, env_file, FakeClaude(lint_repair()), playground_docker())
    data, markdown = reports(tmp_path)
    captured = capsys.readouterr()
    for secret in (KEY, TOKEN):
        assert secret not in json.dumps(data)
        assert secret not in markdown
        assert secret not in captured.out + captured.err


def test_the_secrets_are_redacted_if_one_slips_in(tmp_path: Path, env_file: Path) -> None:
    claude = FakeClaude(lint_repair())
    claude.responses[-1] = reply(text(f"Done; the key is {KEY}."), stop_reason="end_turn")
    fix(tmp_path, env_file, claude, playground_docker())
    data, markdown = reports(tmp_path)
    assert data["explanation"] == "Done; the key is [redacted]."
    assert KEY not in markdown


def test_a_fix_that_hides_the_failure_is_refused(tmp_path: Path, env_file: Path) -> None:
    hidden = unified_diff(
        "src/invoicer/catalog.py",
        CATALOG,
        CATALOG.replace("Iterator\n", "Iterator  # noqa: F401\n"),
    )
    claude = FakeClaude(lint_repair(hidden))
    assert fix(tmp_path, env_file, claude, playground_docker()) == 1
    data, markdown = reports(tmp_path)
    assert data["verdict"] == "refused"
    assert data["verification"]["reasons"] == [
        "it hides the failure: it silences a check in src/invoicer/catalog.py: "
        "from collections.abc import Iterator  # noqa: F401"
    ]
    assert "**Refused**" in markdown


def test_a_failure_that_does_not_reproduce_costs_nothing(tmp_path: Path, env_file: Path) -> None:
    claude = FakeClaude([])
    assert fix(tmp_path, env_file, claude, playground_docker(lint_fails=False)) == 1
    data, _ = reports(tmp_path)
    assert data["verdict"] == "not_reproduced"
    assert data["detail"] == "`ruff check .` passed on the failed commit"
    assert claude.requests == []
    assert data["cost_usd"] == "0"


def test_a_loop_that_changes_nothing_is_reported(tmp_path: Path, env_file: Path) -> None:
    claude = FakeClaude([reply(text("I cannot find the cause."), stop_reason="end_turn")])
    assert fix(tmp_path, env_file, claude, playground_docker()) == 1
    data, _ = reports(tmp_path)
    assert data["verdict"] == "no_change"
    assert data["verification"] is None
    assert data["explanation"] == "I cannot find the cause."


def test_a_step_that_ran_something_else_stops_before_claude(
    tmp_path: Path, env_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = repair_module.read_failure

    def chained(github: GitHubClient, repository: str, run_id: int) -> CiFailure:
        return replace(read(github, repository, run_id), command="ruff check . && rm -rf /")

    monkeypatch.setattr(repair_module, "read_failure", chained)
    claude = FakeClaude([])
    docker = playground_docker()
    assert fix(tmp_path, env_file, claude, docker) == 1
    data, _ = reports(tmp_path)
    assert data["verdict"] == "unsupported"
    assert "not exactly one allowlisted command" in data["detail"]
    assert claude.requests == []
    assert docker.runs == []


def test_the_model_can_be_chosen(tmp_path: Path, env_file: Path) -> None:
    claude = FakeClaude(lint_repair())
    fix(tmp_path, env_file, claude, playground_docker(), "--model", "claude-sonnet-5-5")
    assert {request["model"] for request in claude.requests} == {"claude-sonnet-5-5"}
    data, _ = reports(tmp_path)
    assert data["agent"]["model"] == "claude-sonnet-5-5"


def test_a_model_without_a_price_stops_before_anything(
    tmp_path: Path, env_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    docker = playground_docker()
    status = fix(tmp_path, env_file, FakeClaude([]), docker, "--model", "claude-unpriced")
    assert status == 1
    assert "no price for 'claude-unpriced'" in capsys.readouterr().err
    assert docker.calls == []


def test_a_used_up_budget_stops_before_anything(
    tmp_path: Path, env_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    SpendLedger(tmp_path / "var" / "spend.json").add(Decimal(20))
    docker = playground_docker()
    assert fix(tmp_path, env_file, FakeClaude([]), docker) == 1
    assert "budget used up" in capsys.readouterr().err
    assert docker.calls == []


def test_the_key_is_required(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    env_file = tmp_path / ".env"
    env_file.write_bytes(f"CI_AGENT_GITHUB_TOKEN={TOKEN}\n".encode())
    assert fix(tmp_path, env_file, FakeClaude([]), playground_docker()) == 1
    assert "CI_AGENT_ANTHROPIC_API_KEY is missing" in capsys.readouterr().err

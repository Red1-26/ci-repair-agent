"""Tests for the ci-agent command."""

from __future__ import annotations

import shutil
import subprocess
import sysconfig
from pathlib import Path

import pytest

from ci_agent.cli import main
from fake_github import REPOSITORY, RUNS, TOKEN, FakeGitHub


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for variable in ("CI_AGENT_GITHUB_TOKEN", "CI_AGENT_ANTHROPIC_API_KEY"):
        monkeypatch.delenv(variable, raising=False)


@pytest.fixture
def env_file(tmp_path: Path) -> Path:
    path = tmp_path / ".env"
    path.write_bytes(f"CI_AGENT_GITHUB_TOKEN={TOKEN}\n".encode())
    return path


def test_help_says_what_the_agent_does(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["--help"])
    assert exit_info.value.code == 0
    help_text = capsys.readouterr().out
    assert help_text.startswith("usage: ci-agent")
    # argparse wraps lines to the terminal's width.
    words = " ".join(help_text.split())
    assert "Read a failed CI run, find its cause and propose a verified fix." in words
    assert "it never writes to GitHub" in words


def test_without_arguments_it_prints_the_help(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == 0
    assert capsys.readouterr().out.startswith("usage: ci-agent")


def test_an_unknown_option_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["--push-to-main"])
    assert exit_info.value.code == 2
    assert "unrecognized arguments: --push-to-main" in capsys.readouterr().err


def test_the_installed_command_prints_the_help() -> None:
    # The console script that `uv sync` installs next to the environment's Python.
    command = shutil.which("ci-agent", path=sysconfig.get_path("scripts"))
    assert command is not None, "ci-agent is not installed: run make setup"
    result = subprocess.run(
        [command, "--help"], capture_output=True, text=True, check=False, timeout=60
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("usage: ci-agent")


def test_show_failure_reads_a_run(env_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    fake = FakeGitHub()
    run_id = str(RUNS["lint"].run_id)
    status = main(
        ["show-failure", REPOSITORY, "--run", run_id],
        env_file=env_file,
        github_transport=fake.transport(),
    )
    out = capsys.readouterr().out
    assert status == 0
    assert out.startswith(f"{REPOSITORY}: run {run_id} failed (CI, break/lint at f1ace1c)")
    assert "Step: Lint (job check, step " in out
    assert "Command: ruff check ." in out
    assert "Exit code: 1" in out
    assert "  F401 [*] `collections.abc.Iterator` imported but unused" in out
    assert TOKEN not in out


def test_show_failure_finds_the_latest_failed_run_of_a_branch(
    env_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = FakeGitHub()
    status = main(
        ["show-failure", REPOSITORY, "--branch", "break/config"],
        env_file=env_file,
        github_transport=fake.transport(),
    )
    out = capsys.readouterr().out
    assert status == 0
    assert "Command: pytest" in out
    assert "Exit code: 5" in out


def test_show_failure_needs_the_token(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    status = main(
        ["show-failure", REPOSITORY, "--run", "1"],
        env_file=tmp_path / "missing.env",
        github_transport=FakeGitHub().transport(),
    )
    assert status == 1
    assert "ci-agent: error: CI_AGENT_GITHUB_TOKEN is missing" in capsys.readouterr().err


def test_show_failure_refuses_a_bad_repository_name(
    env_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = FakeGitHub()
    status = main(
        ["show-failure", "../../etc", "--run", "1"],
        env_file=env_file,
        github_transport=fake.transport(),
    )
    assert status == 1
    assert "not a repository name" in capsys.readouterr().err
    assert fake.requests == []


def test_show_failure_reports_github_errors_without_the_token(
    env_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    status = main(
        ["show-failure", REPOSITORY, "--run", "12345"],
        env_file=env_file,
        github_transport=FakeGitHub().transport(),
    )
    err = capsys.readouterr().err
    assert status == 1
    assert err.startswith("ci-agent: error: GitHub ")
    assert "not found" in err
    assert TOKEN not in err


def test_show_failure_needs_a_run_or_a_branch(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["show-failure", REPOSITORY])
    assert exit_info.value.code == 2
    assert "one of the arguments --run --branch is required" in capsys.readouterr().err

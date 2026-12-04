"""Tests for the ci-agent command."""

from __future__ import annotations

import shutil
import subprocess
import sysconfig

import pytest

from ci_agent.cli import main


def test_help_says_what_the_agent_does(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["--help"])
    assert exit_info.value.code == 0
    help_text = capsys.readouterr().out
    assert help_text.startswith("usage: ci-agent")
    # argparse wraps lines to the terminal's width.
    words = " ".join(help_text.split())
    assert "Read a failed CI run, find its cause and propose a verified fix." in words
    assert "Nothing runs yet" in words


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

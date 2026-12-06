"""Tests for the reports of a repair: their content, their files, and the secrets kept out."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from ci_agent.agent import AgentRun, Outcome, ToolCall
from ci_agent.allowlist import DEFAULT_ALLOWLIST
from ci_agent.pricing import TokenUsage
from ci_agent.report import OUTPUT_TAIL_CHARS, Report, Verdict, redact, write_report
from ci_agent.sandbox import CommandResult
from ci_agent.verify import PytestCounts, Verification

SECRET = "sk-ant-report-test-key-0123456789"
STARTED = datetime(2026, 12, 5, 20, 15, 7, tzinfo=UTC)


def result(name: str = "lint", exit_code: int | None = 0, output: str = "ok\n") -> CommandResult:
    return CommandResult(
        name=name,
        command=DEFAULT_ALLOWLIST[name].display,
        exit_code=exit_code,
        output=output,
        omitted_bytes=0,
        duration_s=1.25,
    )


def agent_run(**changes: Any) -> AgentRun:
    run = AgentRun(
        outcome=Outcome.FINISHED,
        detail="Claude ended its turn",
        explanation="The import was unused; I removed it.",
        model="claude-haiku-5-5",
        prompt_sha256="0" * 64,
        steps=4,
        cost_usd=Decimal("0.0123"),
        usage=TokenUsage(
            input_tokens=1_200,
            output_tokens=300,
            cache_read_input_tokens=5_000,
            cache_creation_input_tokens=800,
        ),
        duration_s=12.34,
        tool_calls=(
            ToolCall(
                step=1,
                name="run_command",
                arguments='{"name": "lint"}',
                is_error=False,
                summary="`ruff check .` failed | exit code 1",
                duration_s=1.5,
            ),
            ToolCall(
                step=2,
                name="apply_patch",
                arguments='{"patch": "--- a/src/x.py\\n+++ b/src/x.py\\n@@ -1 +0,0 @@\\n"}',
                is_error=False,
                summary="modified src/x.py (1 hunk)",
                duration_s=0.0,
            ),
        ),
        diff="--- a/src/x.py\n+++ b/src/x.py\n@@ -1 +0,0 @@\n-import os\n",
        changed_files=("src/x.py",),
    )
    return replace(run, **changes)


def make_report(**changes: Any) -> Report:
    report = Report(
        repository="Red1-26/ci-repair-playground",
        run_id=123,
        run_url="https://github.com/Red1-26/ci-repair-playground/actions/runs/123",
        branch="break/lint",
        commit="f1ace1cf16dfbad8096f9d2156082416a26683ea",
        step="Lint",
        ci_command="ruff check .",
        command="lint",
        verdict=Verdict.VERIFIED,
        detail="the fix passed the failing command and every check",
        started_at=STARTED,
        duration_s=95.4,
        reproduction=result(exit_code=1, output="F401 `os` imported but unused\n"),
        baseline=PytestCounts(passed=10),
        agent=agent_run(),
        verification=Verification(
            verified=True,
            reasons=(),
            results=(result(), result("test", output="10 passed\n")),
            tests=PytestCounts(passed=10),
            baseline=PytestCounts(passed=10),
            duration_s=50.0,
        ),
    )
    return replace(report, **changes)


def test_the_json_keeps_every_figure() -> None:
    data = json.loads(make_report().to_json())
    assert data["version"] == 1
    assert data["verdict"] == "verified"
    assert data["started_at"] == "2026-12-05T20:15:07+00:00"
    assert data["duration_s"] == 95.4
    assert data["cost_usd"] == "0.0123"
    assert data["steps"] == 4
    assert data["changed_files"] == ["src/x.py"]
    assert data["baseline"] == {"passed": 10}
    assert data["agent"]["tokens"] == {
        "input": 1_200,
        "output": 300,
        "cache_read": 5_000,
        "cache_write": 800,
    }
    assert data["agent"]["duration_s"] == 12.3
    assert data["agent"]["tool_calls"][0]["name"] == "run_command"
    assert data["verification"]["tests"] == {"passed": 10}
    assert [r["name"] for r in data["verification"]["results"]] == ["lint", "test"]


def test_a_failed_command_keeps_only_the_end_of_its_output() -> None:
    output = "x" * 10_000 + "the error\n"
    data = make_report(reproduction=result(exit_code=1, output=output)).to_dict()
    tail = data["reproduction"]["output_tail"]
    assert len(tail) == OUTPUT_TAIL_CHARS
    assert tail.endswith("the error\n")
    assert "output_tail" not in data["verification"]["results"][0]  # it passed


def test_the_markdown_says_what_happened_and_what_it_took() -> None:
    markdown = make_report().to_markdown()
    assert markdown.startswith("# Repair of Red1-26/ci-repair-playground, run 123\n")
    assert "**Verified**" in markdown
    assert "The fix passed the failing command and every check." in markdown
    assert "| Cost | $0.0123 |" in markdown
    assert "| Tokens | 7,000 in (5,000 from the cache), 300 out |" in markdown
    assert "| Duration | 1 min 35 s (agent 12 s, verification 50 s) |" in markdown
    assert "```diff\n--- a/src/x.py" in markdown
    assert "Every check passed." in markdown
    assert "Tests before the fix: 10 passed." in markdown


def test_the_markdown_lists_why_a_fix_was_refused() -> None:
    verification = Verification(
        verified=False,
        reasons=("lint (`ruff check .`) failed with exit code 1", "test did not finish in time"),
        results=(result(exit_code=1), result("test", exit_code=None)),
        tests=None,
        baseline=PytestCounts(passed=10),
        duration_s=40.0,
    )
    markdown = make_report(verdict=Verdict.REFUSED, verification=verification).to_markdown()
    assert "**Refused**" in markdown
    assert "- lint (`ruff check .`) failed with exit code 1" in markdown
    assert "| `ruff check .` | **failed** (exit code 1) | 1.2 s |" in markdown
    assert "| `pytest` | **did not finish in time** | 1.2 s |" in markdown


def test_a_repair_that_did_not_start_says_claude_was_not_called() -> None:
    report = make_report(
        verdict=Verdict.UNSUPPORTED,
        detail="the failed step ran 'make lint', which is not exactly one allowlisted command",
        command=None,
        reproduction=None,
        baseline=None,
        agent=None,
        verification=None,
    )
    data = report.to_dict()
    assert (data["cost_usd"], data["steps"], data["explanation"], data["diff"]) == ("0", 0, "", "")
    assert data["agent"] is None
    assert data["verification"] is None
    markdown = report.to_markdown()
    assert "Claude was not called" in markdown
    assert "| Model |" not in markdown
    assert "## Steps" not in markdown
    assert "| Duration | 1 min 35 s |" in markdown


def test_table_cells_and_steps_stay_on_one_line() -> None:
    markdown = make_report(step="Lint | all", ci_command="ruff check .\nruff format").to_markdown()
    assert "| Failed step | Lint \\| all: `ruff check . ruff format` |" in markdown
    assert '1. step 1, `run_command` {"name": "lint"}: \'ruff check .\' failed \\| exit' in markdown
    # A patch's input is left out: the diff above shows it.
    assert "2. step 2, `apply_patch`: modified src/x.py (1 hunk)\n" in markdown


def test_redact_replaces_every_secret_and_skips_blank_ones() -> None:
    text = f"key {SECRET}, token ghp_example, again {SECRET}"
    assert redact(text, (SECRET, "ghp_example", "", "  ")) == (
        "key [redacted], token [redacted], again [redacted]"
    )


def test_both_files_are_written_named_after_the_run_and_redacted(tmp_path: Path) -> None:
    report = make_report(agent=agent_run(explanation=f"Done with {SECRET}."))
    json_path, markdown_path = write_report(report, (SECRET,), tmp_path / "reports")
    assert json_path.name == "Red1-26-ci-repair-playground-123-20261205T201507Z.json"
    assert markdown_path.name == "Red1-26-ci-repair-playground-123-20261205T201507Z.md"
    data = json.loads(json_path.read_text("utf-8"))
    assert data["explanation"] == "Done with [redacted]."
    markdown = markdown_path.read_text("utf-8")
    assert "Done with [redacted]." in markdown
    assert SECRET not in json_path.read_text("utf-8") + markdown

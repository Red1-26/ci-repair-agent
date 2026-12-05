"""Tests for reading GitHub Actions job logs, on the recorded logs and on made-up ones."""

from __future__ import annotations

import pytest

from ci_agent.ci_log import (
    Excerpt,
    FailedSection,
    clean_line,
    clean_log,
    excerpt,
    find_failed_section,
    key_lines,
)
from fake_github import RUNS, load_log


def recorded_section(kind: str) -> FailedSection:
    section = find_failed_section(clean_log(load_log(RUNS[kind].job_id).decode("utf-8")))
    assert section is not None
    return section


@pytest.mark.parametrize("kind", sorted(RUNS))
def test_the_failed_step_of_each_recorded_run(kind: str) -> None:
    recorded = RUNS[kind]
    section = recorded_section(kind)
    assert section.command == recorded.command
    assert section.exit_code == recorded.exit_code
    assert section.errors == (f"Process completed with exit code {recorded.exit_code}.",)
    # The output starts after the step's header: no echoed script, shell or env lines.
    assert not any(line.startswith(("shell: ", "env:", "##[")) for line in section.output)
    assert all("\x1b" not in line for line in section.output)


def test_a_lint_failure_shows_the_rule_and_where_it_broke() -> None:
    section = recorded_section("lint")
    assert section.output[0] == "F401 [*] `collections.abc.Iterator` imported but unused"
    assert "Found 1 error." in section.output
    assert key_lines(section.output)[:2] == (
        "F401 [*] `collections.abc.Iterator` imported but unused",
        " --> src/invoicer/catalog.py:3:29",
    )


def test_a_type_error_shows_the_mypy_errors() -> None:
    assert key_lines(recorded_section("typing").output)[:2] == (
        'src/invoicer/catalog.py:34: error: Item "None" of "Product | None" has no attribute '
        '"name"  [union-attr]',
        'src/invoicer/catalog.py:34: error: Item "None" of "Product | None" has no attribute '
        '"unit_price"  [union-attr]',
    )


def test_a_missing_dependency_shows_the_module_mypy_cannot_find() -> None:
    lines = key_lines(recorded_section("dependency").output)
    assert any('library stub for module named "humanize"' in line for line in lines)


def test_a_failing_test_shows_the_failed_tests() -> None:
    lines = key_lines(recorded_section("test").output)
    assert any(line.startswith("FAILED tests/test_invoice.py::test_vat_applies") for line in lines)
    assert any("Decimal('3.80') == Decimal('3.42')" in line for line in lines)


def test_a_configuration_failure_shows_that_no_test_ran() -> None:
    section = recorded_section("config")
    assert "collected 0 items" in section.output
    assert any("no tests ran" in line for line in key_lines(section.output))


def test_clean_line_removes_the_timestamp_escapes_and_control_characters() -> None:
    assert clean_line("2026-12-05T17:41:08.6844615Z \x1b[36;1mruff check .\x1b[0m") == (
        "ruff check ."
    )
    assert clean_line("a\x07b\x1b]0;title\x07c\x9bd\re\x00") == "abcde"
    assert clean_line("keep\ttabs") == "keep\ttabs"


def test_a_timestamp_counts_only_at_the_start_of_a_line() -> None:
    line = "at 2026-12-05T17:41:08.6844615Z then"
    assert clean_line(line) == line


def test_clean_log_drops_the_bom_and_the_final_newline() -> None:
    assert clean_log("﻿a\nb\r\n") == ["a", "b"]


def test_a_log_without_error_has_no_failed_section() -> None:
    assert find_failed_section(["##[group]Run x", "x", "##[endgroup]", "fine"]) is None


def test_a_multi_line_script_is_the_command() -> None:
    lines = [
        "##[group]Run pip install -e .",
        "pip install -e .",
        "pytest -q",
        "shell: /usr/bin/bash -e {0}",
        "##[endgroup]",
        "boom",
        "##[error]Process completed with exit code 2.",
    ]
    assert find_failed_section(lines) == FailedSection(
        command="pip install -e .\npytest -q",
        output=("boom",),
        errors=("Process completed with exit code 2.",),
        exit_code=2,
    )


def test_an_action_step_is_named_by_its_action() -> None:
    lines = [
        "##[group]Run actions/setup-python@v7",
        "with:",
        "  python-version: 3.99",
        "##[endgroup]",
        "##[error]Version 3.99 was not found",
    ]
    section = find_failed_section(lines)
    assert section is not None
    assert section.command == "actions/setup-python@v7"
    assert section.errors == ("Version 3.99 was not found",)
    assert section.exit_code is None


def test_annotations_before_the_exit_code_stay_in_the_same_step() -> None:
    lines = [
        "##[group]Run ruff check --output-format=github .",
        "ruff check --output-format=github .",
        "shell: /usr/bin/bash -e {0}",
        "##[endgroup]",
        "##[error]src/a.py:1:1: F401 unused",
        "##[group]Details",
        "Found 1 error.",
        "##[endgroup]",
        "##[error]Process completed with exit code 1.",
        "Post job cleanup.",
        "[command]/usr/bin/git version",
    ]
    assert find_failed_section(lines) == FailedSection(
        command="ruff check --output-format=github .",
        output=("Details", "Found 1 error."),
        errors=("src/a.py:1:1: F401 unused", "Process completed with exit code 1."),
        exit_code=1,
    )


def test_an_error_before_any_step_keeps_what_came_before() -> None:
    lines = ["Current runner version: '2.338.2'", "##[error]Unable to resolve action nope@v1"]
    assert find_failed_section(lines) == FailedSection(
        command="",
        output=("Current runner version: '2.338.2'",),
        errors=("Unable to resolve action nope@v1",),
        exit_code=None,
    )


def test_a_short_output_is_kept_whole() -> None:
    assert excerpt(["a", "b"]) == Excerpt("a\nb", total_lines=2, omitted_lines=0)


def test_a_long_output_keeps_its_beginning_and_its_end() -> None:
    lines = [f"line {i}" for i in range(1000)]
    shown = excerpt(lines, head=5, max_lines=20)
    assert shown.text.split("\n") == [
        *(f"line {i}" for i in range(5)),
        "[... 981 lines omitted ...]",
        *(f"line {i}" for i in range(986, 1000)),
    ]
    assert (shown.total_lines, shown.omitted_lines) == (1000, 981)


def test_the_character_budget_cuts_at_a_line_boundary() -> None:
    lines = ["x" * 100 for _ in range(50)]
    shown = excerpt(lines, head=2, max_chars=1000)
    assert len(shown.text) <= 1000
    kept = shown.text.split("\n")
    assert all(line == "x" * 100 for line in kept[:2] + kept[3:])
    assert kept[2] == f"[... {shown.omitted_lines} lines omitted ...]"


def test_long_lines_are_clipped() -> None:
    assert excerpt(["y" * 500], max_line_chars=300).text == "y" * 300 + (
        " [... 200 more characters]"
    )


def test_key_lines_are_unique_and_limited() -> None:
    lines = ["E   boom", "E   boom", "all fine", *(f"error {i}" for i in range(30))]
    assert key_lines(lines, limit=4) == ("E   boom", "error 0", "error 1", "error 2")

"""Reading a GitHub Actions job log: the failed step's command, output and errors, cleaned up.

The job log that the API returns is one text file. Each line starts with a timestamp, each step
opens with a ``##[group]Run <command>`` line, and a failed step ends with
``##[error]Process completed with exit code N.``. The step times of the jobs API come from another
clock than the log's, so the failed step is found in the text itself: it is the last ``Run`` group
before the first ``##[error]`` line.

A log is untrusted input (project rules). Everything that could act on a terminal (ANSI escape
sequences and the other control characters) is removed before the text is shown or sent anywhere,
and an excerpt keeps the beginning and the end of a long output, cut at line boundaries.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z ?")
# CSI sequences (colours, cursor moves), OSC sequences (titles, hyperlinks), other escapes.
_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|\x1b[@-Z\\-_]?")
# The remaining C0 and C1 control characters, except the tab.
_CONTROL = re.compile(r"[\x00-\x08\x0a-\x1f\x7f-\x9f]")
_RUN_GROUP = "##[group]Run "
_GROUP = "##[group]"
_END_GROUP = "##[endgroup]"
_ERROR = "##[error]"
_POST_JOB = "Post job cleanup."
_EXIT_CODE = re.compile(r"Process completed with exit code (\d+)")
# Lines that usually carry the error: compiler-style "path:line: error:", pytest's FAILED, ERROR
# and E lines, ruff's rule codes and locations, exception names, tracebacks.
_KEY_LINE = re.compile(
    r"^(?:FAILED |ERROR\b|E\s{2,}|[A-Z]{1,4}\d{3,4}\b|\s*--> )"
    r"|\b(?:error|ERROR|Traceback)\b|\b\w*(?:Error|Exception)\b|no tests ran"
)


def clean_line(line: str) -> str:
    """One log line without its timestamp, escape sequences and control characters."""
    if _TIMESTAMP.match(line):
        line = _TIMESTAMP.sub("", line, count=1)
    return _CONTROL.sub("", _ESCAPE.sub("", line))


def clean_log(raw: str) -> list[str]:
    """The log's lines, each one cleaned up."""
    text = raw.removeprefix("﻿")
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return [clean_line(line) for line in lines]


@dataclass(frozen=True)
class FailedSection:
    """What the log says about the step that failed."""

    #: The step's script as the log echoes it, or the action it uses; empty if no step had begun.
    command: str
    #: What the step printed, without the step's header and without the error annotations.
    output: tuple[str, ...]
    #: The ``##[error]`` messages, such as "Process completed with exit code 1."
    errors: tuple[str, ...]
    exit_code: int | None


def find_failed_section(lines: Sequence[str]) -> FailedSection | None:
    """The section of the first step that reported an error, or None if no step did."""
    error_at = next((i for i, line in enumerate(lines) if line.startswith(_ERROR)), None)
    if error_at is None:
        return None
    header_at = next(
        (i for i in range(error_at - 1, -1, -1) if lines[i].startswith(_RUN_GROUP)), None
    )
    command = ""
    start = 0
    if header_at is not None:
        end_group = next(
            (i for i in range(header_at + 1, error_at) if lines[i] == _END_GROUP), None
        )
        echoed = lines[header_at + 1 : end_group] if end_group is not None else ()
        command = _script(echoed) or lines[header_at].removeprefix(_RUN_GROUP).strip()
        start = end_group + 1 if end_group is not None else header_at + 1
    end = next(
        (
            i
            for i in range(error_at + 1, len(lines))
            if lines[i].startswith((_RUN_GROUP, _POST_JOB))
        ),
        len(lines),
    )
    output: list[str] = []
    errors: list[str] = []
    for line in lines[start:end]:
        if line.startswith(_ERROR):
            errors.append(line.removeprefix(_ERROR).strip())
        elif line == _END_GROUP:
            continue
        else:
            output.append(line.removeprefix(_GROUP))
    exit_code = next(
        (int(match.group(1)) for message in errors if (match := _EXIT_CODE.search(message))),
        None,
    )
    return FailedSection(command, tuple(output), tuple(errors), exit_code)


def _script(echoed: Sequence[str]) -> str:
    """The script lines a ``run`` step echoes before its ``shell:`` line ("with:" for actions)."""
    script: list[str] = []
    for line in echoed:
        if line.startswith("shell: ") or line in ("with:", "env:"):
            break
        script.append(line)
    return "\n".join(script).strip()


@dataclass(frozen=True)
class Excerpt:
    """Lines cut down to a size that fits in a prompt or a report."""

    text: str
    total_lines: int
    omitted_lines: int


def excerpt(
    lines: Sequence[str],
    *,
    head: int = 25,
    max_lines: int = 150,
    max_line_chars: int = 300,
    max_chars: int = 12_000,
) -> Excerpt:
    """The first ``head`` lines and as many of the last ones as fit, with a marker between.

    Long lines are clipped first; the marker says how many lines were left out.
    """
    clipped = [_clip(line, max_line_chars) for line in lines]
    if len(clipped) <= max_lines and _size(clipped) <= max_chars:
        return Excerpt("\n".join(clipped), len(clipped), 0)
    kept_head = clipped[:head]
    budget_lines = max_lines - len(kept_head) - 1
    budget_chars = max_chars - _size(kept_head) - 40
    kept_tail: list[str] = []
    for line in reversed(clipped[len(kept_head) :]):
        if len(kept_tail) >= budget_lines or len(line) + 1 > budget_chars:
            break
        kept_tail.append(line)
        budget_chars -= len(line) + 1
    kept_tail.reverse()
    omitted = len(clipped) - len(kept_head) - len(kept_tail)
    marker = f"[... {omitted} lines omitted ...]"
    return Excerpt("\n".join([*kept_head, marker, *kept_tail]), len(clipped), omitted)


def _clip(line: str, limit: int) -> str:
    if len(line) <= limit:
        return line
    return f"{line[:limit]} [... {len(line) - limit} more characters]"


def _size(lines: Sequence[str]) -> int:
    return sum(len(line) + 1 for line in lines)


def key_lines(
    lines: Sequence[str], *, limit: int = 20, max_line_chars: int = 300
) -> tuple[str, ...]:
    """The lines that most likely state the error, in order, without repeats."""
    found: list[str] = []
    for line in lines:
        if _KEY_LINE.search(line):
            clipped = _clip(line.rstrip(), max_line_chars)
            if clipped not in found:
                found.append(clipped)
                if len(found) == limit:
                    break
    return tuple(found)

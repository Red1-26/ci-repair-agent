"""The report of one repair: JSON for the benchmark, Markdown for people.

A report says what the repair produced (the diff and Claude's explanation), whether the fix was
verified and why not, and what the repair took: steps, tokens, dollars and time. Before a report is
written, every secret the agent holds is replaced by a mark (project rules, rule 5).
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any

from ci_agent.agent import AgentRun, ToolCall
from ci_agent.sandbox import CommandResult
from ci_agent.verify import PytestCounts, Verification

DEFAULT_REPORTS_DIR = Path("var") / "reports"
REPORT_VERSION = 1
REDACTED = "[redacted]"
#: How much of a failed command's output a report keeps: its end, where the errors are.
OUTPUT_TAIL_CHARS = 3_000


class Verdict(StrEnum):
    #: The fix passed the verification.
    VERIFIED = "verified"
    #: The fix was refused by the verification.
    REFUSED = "refused"
    #: The loop ended without changing anything.
    NO_CHANGE = "no_change"
    #: The failing command passed before the loop: Claude was not called.
    NOT_REPRODUCED = "not_reproduced"
    #: The repair cannot start on this failure: Claude was not called.
    UNSUPPORTED = "unsupported"


@dataclass(frozen=True)
class Report:
    repository: str
    run_id: int
    run_url: str
    branch: str
    commit: str
    #: The failed step's name and the command it ran, as the CI log shows it.
    step: str
    ci_command: str
    #: The allowlisted command the agent ran for it, if there is one.
    command: str | None
    verdict: Verdict
    #: The verdict in a sentence.
    detail: str
    started_at: datetime
    duration_s: float
    #: The failing command's run on the failed commit, before the loop.
    reproduction: CommandResult | None = None
    baseline: PytestCounts | None = None
    agent: AgentRun | None = None
    verification: Verification | None = None

    @property
    def cost_usd(self) -> Decimal:
        return self.agent.cost_usd if self.agent is not None else Decimal(0)

    @property
    def steps(self) -> int:
        return self.agent.steps if self.agent is not None else 0

    def to_dict(self) -> dict[str, Any]:
        agent = self.agent
        verification = self.verification
        return {
            "version": REPORT_VERSION,
            "repository": self.repository,
            "run_id": self.run_id,
            "run_url": self.run_url,
            "branch": self.branch,
            "commit": self.commit,
            "step": self.step,
            "ci_command": self.ci_command,
            "command": self.command,
            "verdict": self.verdict.value,
            "detail": self.detail,
            "started_at": self.started_at.isoformat(timespec="seconds"),
            "duration_s": round(self.duration_s, 1),
            "cost_usd": str(self.cost_usd),
            "steps": self.steps,
            "explanation": agent.explanation if agent is not None else "",
            "diff": agent.diff if agent is not None else "",
            "changed_files": list(agent.changed_files) if agent is not None else [],
            "reproduction": _command(self.reproduction) if self.reproduction else None,
            "baseline": _counts(self.baseline),
            "agent": _agent(agent) if agent is not None else None,
            "verification": _verification(verification) if verification is not None else None,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, ensure_ascii=False) + "\n"

    def to_markdown(self) -> str:
        return _markdown(self)


def redact(text: str, secrets: Iterable[str]) -> str:
    """``text`` with every secret replaced by a mark: a last guard, as none should be in it."""
    for secret in secrets:
        if secret.strip():
            text = text.replace(secret, REDACTED)
    return text


def write_report(
    report: Report, secrets: Iterable[str], directory: Path = DEFAULT_REPORTS_DIR
) -> tuple[Path, Path]:
    """Write the report as JSON and Markdown in ``directory``; return both paths."""
    secrets = tuple(secrets)
    directory.mkdir(parents=True, exist_ok=True)
    stamp = report.started_at.strftime("%Y%m%dT%H%M%SZ")
    stem = f"{report.repository.replace('/', '-')}-{report.run_id}-{stamp}"
    paths = (directory / f"{stem}.json", directory / f"{stem}.md")
    for path, text in zip(paths, (report.to_json(), report.to_markdown()), strict=True):
        path.write_bytes(redact(text, secrets).encode("utf-8"))
    return paths


def _command(result: CommandResult) -> dict[str, Any]:
    data: dict[str, Any] = {
        "name": result.name,
        "command": result.command,
        "exit_code": result.exit_code,
        "passed": result.passed,
        "duration_s": round(result.duration_s, 1),
    }
    if not result.passed:
        data["output_tail"] = result.output[-OUTPUT_TAIL_CHARS:]
    return data


def _counts(counts: PytestCounts | None) -> dict[str, int] | None:
    if counts is None:
        return None
    return {name: value for name, value in vars(counts).items() if value}


def _agent(agent: AgentRun) -> dict[str, Any]:
    usage = agent.usage
    return {
        "outcome": agent.outcome.value,
        "detail": agent.detail,
        "model": agent.model,
        "prompt_sha256": agent.prompt_sha256,
        "steps": agent.steps,
        "cost_usd": str(agent.cost_usd),
        "duration_s": round(agent.duration_s, 1),
        "limit": agent.limit,
        "tokens": {
            "input": usage.input_tokens,
            "output": usage.output_tokens,
            "cache_read": usage.cache_read_input_tokens,
            "cache_write": usage.cache_creation_input_tokens,
        },
        "tool_calls": [
            {
                "step": call.step,
                "name": call.name,
                "arguments": call.arguments,
                "is_error": call.is_error,
                "summary": call.summary,
                "duration_s": round(call.duration_s, 1),
            }
            for call in agent.tool_calls
        ],
    }


def _verification(verification: Verification) -> dict[str, Any]:
    return {
        "verified": verification.verified,
        "reasons": list(verification.reasons),
        "results": [_command(result) for result in verification.results],
        "tests": _counts(verification.tests),
        "duration_s": round(verification.duration_s, 1),
    }


_VERDICT_LINES = {
    Verdict.VERIFIED: "**Verified**: the fix passes the failing command and every check in fresh "
    "containers.",
    Verdict.REFUSED: "**Refused**: the fix did not pass the verification.",
    Verdict.NO_CHANGE: "**No fix**: the agent changed nothing.",
    Verdict.NOT_REPRODUCED: "**Not reproduced**: the failing command passed before any change, so "
    "Claude was not called.",
    Verdict.UNSUPPORTED: "**Not repaired**: the agent cannot work on this failure, so Claude was "
    "not called.",
}


def _markdown(report: Report) -> str:
    agent, verification = report.agent, report.verification
    lines = [
        f"# Repair of {report.repository}, run {report.run_id}",
        "",
        _VERDICT_LINES[report.verdict],
        "",
        f"{report.detail[:1].upper()}{report.detail[1:]}.",
        "",
        "| | |",
        "| --- | --- |",
        f"| Run | [{report.run_id}]({report.run_url}) on `{report.branch}` at "
        f"`{report.commit[:7]}` |",
        f"| Failed step | {_cell(report.step)}: `{_cell(report.ci_command)}` |",
    ]
    if agent is not None:
        lines += [
            f"| Model | {agent.model} |",
            f"| Steps | {agent.steps} |",
            f"| Cost | ${agent.cost_usd:.4f} |",
            f"| Tokens | {_tokens(agent)} |",
        ]
    lines.append(f"| Duration | {_duration(report.duration_s)}{_phases(report)} |")
    if agent is not None and agent.explanation:
        lines += ["", "## Explanation", "", agent.explanation]
    if agent is not None and agent.diff:
        lines += ["", "## Diff", "", "```diff", agent.diff.rstrip("\n"), "```"]
    if verification is not None:
        lines += ["", "## Verification", ""]
        lines += [f"- {reason}" for reason in verification.reasons] or ["Every check passed."]
        if verification.results:
            lines += ["", "| Command | Result | Duration |", "| --- | --- | --- |"]
            lines += [
                f"| `{result.command}` | {_result(result)} | {result.duration_s:.1f} s |"
                for result in verification.results
            ]
        if verification.tests is not None:
            lines += ["", f"Tests after the fix: {verification.tests}."]
        if report.baseline is not None:
            lines += [f"Tests before the fix: {report.baseline}."]
    if agent is not None:
        lines += ["", "## Steps", ""]
        lines += [f"The loop stopped: {agent.detail}."]
        if agent.tool_calls:
            lines += [""]
            lines += [
                f"{index}. step {call.step}, `{call.name}`{_arguments(call)}: "
                f"{'refused: ' if call.is_error else ''}{_cell(call.summary)}"
                for index, call in enumerate(agent.tool_calls, 1)
            ]
    return "\n".join(lines) + "\n"


def _cell(text: str) -> str:
    """Text for a Markdown table cell or list item: one line, no column separator."""
    return text.replace("\n", " ").replace("|", "\\|").replace("`", "'")


def _tokens(agent: AgentRun) -> str:
    usage = agent.usage
    return (
        f"{usage.prompt_tokens:,} in ({usage.cache_read_input_tokens:,} from the cache), "
        f"{usage.output_tokens:,} out"
    )


def _duration(seconds: float) -> str:
    minutes, rest = divmod(round(seconds), 60)
    return f"{minutes} min {rest} s" if minutes else f"{rest} s"


def _phases(report: Report) -> str:
    parts: list[str] = []
    if report.agent is not None:
        parts.append(f"agent {_duration(report.agent.duration_s)}")
    if report.verification is not None:
        parts.append(f"verification {_duration(report.verification.duration_s)}")
    return f" ({', '.join(parts)})" if parts else ""


def _result(result: CommandResult) -> str:
    if result.passed:
        return "passed"
    if result.timed_out:
        return "**did not finish in time**"
    return f"**failed** (exit code {result.exit_code})"


def _arguments(call: ToolCall) -> str:
    """A call's input, except a patch's: the diff above shows what the patches changed."""
    return "" if call.name == "apply_patch" else f" {_cell(call.arguments)}"

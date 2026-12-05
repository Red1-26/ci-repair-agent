"""The allowlist: the only commands that run on the analyzed repository's code (CLAUDE.md, rule 4).

Each command has a name, a fixed argument list and a time limit. Claude names a command and the
sandbox runs its argument list as it is here, in a disposable container (ADR-0002): Claude never
writes a command line, and nothing runs through a shell.
"""

from __future__ import annotations

import shlex
from dataclasses import dataclass


@dataclass(frozen=True)
class AllowedCommand:
    name: str
    argv: tuple[str, ...]
    timeout_s: float
    description: str

    def __post_init__(self) -> None:
        if not self.argv or not all(self.argv):
            raise ValueError(f"command {self.name!r}: the argument list has an empty part")
        if self.timeout_s <= 0:
            raise ValueError(f"command {self.name!r}: the time limit must be positive")

    @property
    def display(self) -> str:
        """The command as a shell would show it, for reports: it never goes through a shell."""
        return shlex.join(self.argv)


#: The commands Claude can name, in the order a CI runs them. Phase 1 handles Python projects
#: checked with ruff, mypy and pytest.
ALLOWLIST: dict[str, AllowedCommand] = {
    command.name: command
    for command in (
        AllowedCommand("lint", ("ruff", "check", "."), 60, "ruff's lint rules on the whole tree"),
        AllowedCommand(
            "format", ("ruff", "format", "--check", "."), 60, "whether ruff would reformat a file"
        ),
        AllowedCommand(
            "format-diff",
            ("ruff", "format", "--diff", "."),
            60,
            "the changes ruff's formatter would make, as a diff",
        ),
        AllowedCommand("typecheck", ("mypy",), 180, "mypy, with the repository's configuration"),
        AllowedCommand("test", ("pytest",), 300, "the test suite, with pytest"),
    )
}

#: The checks a fix must keep green, besides the command that failed (verification).
CHECKS = ("lint", "format", "typecheck", "test")


def allowed(name: str) -> AllowedCommand:
    """The allowlisted command with this name, or ``KeyError`` naming the allowed ones."""
    try:
        return ALLOWLIST[name]
    except KeyError:
        raise KeyError(
            f"{name!r} is not an allowlisted command; allowed: {', '.join(ALLOWLIST)}"
        ) from None


def command_for_ci(script: str) -> AllowedCommand | None:
    """The allowlisted command a CI step ran, if its script is exactly one of them.

    The script is the CI's text, untrusted: anything other than one allowlisted command (extra
    arguments, a second line, a pipe) matches nothing, and the agent stops there.
    """
    if "\n" in script.strip():
        return None  # several shell lines are several commands, even if shlex would join them
    try:
        argv = tuple(shlex.split(script))
    except ValueError:
        return None
    return next((command for command in ALLOWLIST.values() if command.argv == argv), None)

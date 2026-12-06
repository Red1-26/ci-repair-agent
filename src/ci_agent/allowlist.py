"""The allowlist: the only commands that run on the analyzed repository's code (project rule 4).

Each command has a name, a fixed argument list and a time limit. Claude names a command and the
sandbox runs its argument list as it is here, in a disposable container (ADR-0002): Claude never
writes a command line, and nothing runs through a shell.

An allowlist also names its checks: the commands a fix must keep green besides the one that failed
(ADR-0003). ``ci-agent fix`` uses ``DEFAULT_ALLOWLIST``; a benchmark case brings its own, made of
the commands its CI runs (ADR-0004).
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Iterator
from dataclasses import dataclass

#: The name of the command that runs the whole test suite: the verification counts its tests and
#: compares them with the baseline (ADR-0003).
TEST = "test"

_NAME = re.compile(r"[a-z][a-z0-9-]{0,39}")


@dataclass(frozen=True)
class AllowedCommand:
    name: str
    argv: tuple[str, ...]
    timeout_s: float
    description: str = ""

    def __post_init__(self) -> None:
        if not _NAME.fullmatch(self.name):
            raise ValueError(
                f"command {self.name!r}: a name is a lowercase letter, then letters, digits or "
                "dashes, 40 characters at most"
            )
        if not self.argv or not all(self.argv):
            raise ValueError(f"command {self.name!r}: the argument list has an empty part")
        if self.timeout_s <= 0:
            raise ValueError(f"command {self.name!r}: the time limit must be positive")

    @property
    def display(self) -> str:
        """The command as a shell would show it, for reports: it never goes through a shell."""
        return shlex.join(self.argv)


@dataclass(frozen=True)
class Allowlist:
    """The commands that may run on one repository, and which of them are its checks."""

    commands: tuple[AllowedCommand, ...]
    #: The checks a fix must keep green, besides the command that failed, in the order they run.
    checks: tuple[str, ...]

    def __post_init__(self) -> None:
        if not self.commands:
            raise ValueError("an allowlist has at least one command")
        names = [command.name for command in self.commands]
        repeated = sorted({name for name in names if names.count(name) > 1})
        if repeated:
            raise ValueError(f"commands named twice: {', '.join(repeated)}")
        if len(set(self.checks)) != len(self.checks):
            raise ValueError("a check is named twice")
        unknown = [name for name in self.checks if name not in names]
        if unknown:
            raise ValueError(f"checks that are not commands: {', '.join(unknown)}")

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(command.name for command in self.commands)

    def __contains__(self, name: object) -> bool:
        return any(command.name == name for command in self.commands)

    def __iter__(self) -> Iterator[AllowedCommand]:
        return iter(self.commands)

    def __getitem__(self, name: str) -> AllowedCommand:
        """The command with this name, or ``KeyError`` naming the allowed ones."""
        for command in self.commands:
            if command.name == name:
                return command
        raise KeyError(f"{name!r} is not an allowlisted command; allowed: {', '.join(self.names)}")

    def command_for_ci(self, script: str) -> AllowedCommand | None:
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
        return next((command for command in self.commands if command.argv == argv), None)


#: The commands of ``ci-agent fix``, in the order a CI runs them: Python projects checked with
#: ruff, mypy and pytest. ``format-diff`` is no check: it shows what ``format`` would change.
DEFAULT_ALLOWLIST = Allowlist(
    commands=(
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
        AllowedCommand(TEST, ("pytest",), 300, "the test suite, with pytest"),
    ),
    checks=("lint", "format", "typecheck", TEST),
)

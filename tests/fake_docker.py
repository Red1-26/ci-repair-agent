"""A fake ``docker`` for the tests: it records each call and answers without running anything."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from ci_agent.sandbox import Completed


def done(exit_code: int | None = 0, output: str = "", duration_s: float = 0.5) -> Completed:
    return Completed(exit_code, output.encode(), 0, duration_s)


@dataclass(frozen=True)
class Call:
    args: tuple[str, ...]
    timeout_s: float
    max_output_bytes: int
    container: str | None

    @property
    def entrypoint(self) -> str | None:
        """The program a ``docker run`` call starts."""
        return self.option("--entrypoint")

    def option(self, name: str) -> str | None:
        """The value of the first ``name`` option, before the image."""
        if name in self.args:
            return self.args[self.args.index(name) + 1]
        return None

    def options(self, name: str) -> list[str]:
        return [self.args[i + 1] for i, arg in enumerate(self.args[:-1]) if arg == name]


Answer = Callable[[Call], Completed]


def default_answer(call: Call) -> Completed:
    if call.args[:1] == ("version",):
        return done(output="29.10.1\n")
    return done()


@dataclass
class FakeDocker:
    """Answers every call with ``answer`` (exit code 0 and no output by default)."""

    answer: Answer = default_answer
    calls: list[Call] = field(default_factory=list[Call])

    def run(
        self,
        args: Sequence[str],
        *,
        timeout_s: float,
        max_output_bytes: int = 64_000,
        container: str | None = None,
    ) -> Completed:
        call = Call(tuple(args), timeout_s, max_output_bytes, container)
        self.calls.append(call)
        return self.answer(call)

    @property
    def runs(self) -> list[Call]:
        return [call for call in self.calls if call.args[:1] == ("run",)]

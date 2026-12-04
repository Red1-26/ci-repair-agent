"""The ``ci-agent`` command."""

from __future__ import annotations

import argparse
from collections.abc import Sequence

DESCRIPTION = "Read a failed CI run, find its cause and propose a verified fix."


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command with ``argv`` (the process arguments by default); return the exit status."""
    parser = argparse.ArgumentParser(
        prog="ci-agent",
        description=DESCRIPTION,
        epilog="Nothing runs yet: the agent loop is a proposal (ADR-0001).",
    )
    parser.parse_args(argv)
    parser.print_help()
    return 0

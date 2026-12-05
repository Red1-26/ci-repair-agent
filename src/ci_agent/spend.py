"""Spending caps: a total budget for all repairs, and limits for each repair.

The total lives in ``var/spend.json`` (git-ignored), so it survives restarts; deleting the file
starts counting from zero again. Every process that uses the file adds to the same total. At 80 %
of the budget a warning is logged; at 100 % no new call to Claude starts. The guard fails closed: if
the ledger cannot be read, nothing starts.

A repair also has its own limits: a number of steps (calls to Claude), a cost and a duration. They
are checked before each call, so a repair can overshoot a limit by at most the call or the command
that crossed it.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from pathlib import Path
from typing import Any

if sys.platform == "win32":
    import msvcrt

    def _try_lock(fd: int) -> bool:
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True

    def _unlock(fd: int) -> None:
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _try_lock(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


logger = logging.getLogger(__name__)

DEFAULT_LEDGER_PATH = Path("var") / "spend.json"
WARNING_RATIO = Decimal("0.8")
_LEDGER_VERSION = 1
# Another process holds the lock for a few milliseconds; waiting longer means something is wrong.
LOCK_TIMEOUT_SECONDS = 2.0
_LOCK_RETRY_SECONDS = 0.01


class BudgetState(StrEnum):
    OK = "ok"
    WARNING = "warning"
    EXHAUSTED = "exhausted"


@dataclass(frozen=True)
class Spend:
    spent_usd: Decimal
    budget_usd: Decimal

    @property
    def ratio(self) -> Decimal:
        return self.spent_usd / self.budget_usd

    @property
    def state(self) -> BudgetState:
        if self.spent_usd >= self.budget_usd:
            return BudgetState.EXHAUSTED
        if self.spent_usd >= self.budget_usd * WARNING_RATIO:
            return BudgetState.WARNING
        return BudgetState.OK

    def describe(self) -> str:
        return (
            f"the agent has spent ${self.spent_usd:.4f} of its ${self.budget_usd:.2f} budget "
            f"({self.ratio:.0%})"
        )


class LedgerError(Exception):
    """The ledger cannot be read or written. No call may start until it is fixed or deleted."""


class BudgetExhaustedError(Exception):
    """The total budget is used up: no new call to Claude may start."""

    def __init__(self, spend: Spend, ledger_path: Path) -> None:
        super().__init__(
            f"budget used up: {spend.describe()}. New calls are refused. Raise "
            f"CI_AGENT_BUDGET_USD in .env, or delete {ledger_path} to count from zero."
        )
        self.spend = spend


class SpendLedger:
    """The running total in one JSON file, shared by every process that uses it.

    Each read and each change holds an operating-system lock on ``spend.json.lock``, next to the
    ledger, and a change re-reads the total before adding to it, so processes add up instead of
    overwriting each other. The operating system releases the lock if a process dies.
    """

    def __init__(self, path: Path = DEFAULT_LEDGER_PATH) -> None:
        self.path = path
        # An unreadable ledger is reported now, before any call starts.
        self.total()

    def total(self) -> Decimal:
        with self._locked(writing=False):
            return self._load()

    def add(self, cost_usd: Decimal) -> Decimal:
        """Add a cost to the total, save the ledger and return the new total."""
        if cost_usd < 0:
            raise ValueError("a cost cannot be negative")
        with self._locked(writing=True):
            total = self._load() + cost_usd
            self._save(total)
        return total

    @contextmanager
    def _locked(self, *, writing: bool) -> Generator[None]:
        folder = self.path.parent
        if not folder.is_dir():
            if not writing:
                # No folder, so no ledger: there is nothing to read and nothing to create yet.
                yield
                return
            try:
                folder.mkdir(parents=True, exist_ok=True)
            except OSError as error:
                raise LedgerError(f"cannot write {self.path}: {error}") from error
        lock_path = self.path.with_name(self.path.name + ".lock")
        try:
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as error:
            raise LedgerError(f"cannot lock {self.path}: {error}") from error
        try:
            deadline = time.monotonic() + LOCK_TIMEOUT_SECONDS
            while not _try_lock(fd):
                if time.monotonic() > deadline:
                    raise LedgerError(f"{self.path} stays locked by another process")
                time.sleep(_LOCK_RETRY_SECONDS)
            try:
                yield
            finally:
                _unlock(fd)
        finally:
            os.close(fd)

    def _load(self) -> Decimal:
        try:
            text = self.path.read_text(encoding="utf-8")
        except (FileNotFoundError, NotADirectoryError):
            return Decimal(0)
        except OSError as error:
            raise LedgerError(f"cannot read {self.path}: {error}") from error
        try:
            document: Any = json.loads(text)
            if document["version"] != _LEDGER_VERSION:
                raise ValueError(f"unknown ledger version {document['version']!r}")
            total = Decimal(document["total_usd"])
            if not total.is_finite() or total < 0:
                raise ValueError("invalid total")
        except (ValueError, KeyError, TypeError, InvalidOperation) as error:
            raise LedgerError(
                f"{self.path} is unreadable ({error!r}). Fix it, or delete it to count from zero."
            ) from error
        return total

    def _save(self, total: Decimal) -> None:
        document = {
            "version": _LEDGER_VERSION,
            "updated_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "total_usd": str(total),
        }
        # Write a temporary file, then rename it over the ledger: a crash mid-write cannot leave
        # a truncated ledger behind.
        temporary = self.path.with_name(self.path.name + ".tmp")
        try:
            temporary.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
            temporary.replace(self.path)
        except OSError as error:
            raise LedgerError(f"cannot write {self.path}: {error}") from error


class SpendGuard:
    """Applies the total budget to the ledger: warn at 80 %, refuse new calls at 100 %."""

    def __init__(self, ledger: SpendLedger, budget_usd: Decimal) -> None:
        if budget_usd <= 0:
            raise ValueError("the budget must be positive")
        self.ledger = ledger
        self.budget_usd = budget_usd

    def spend(self) -> Spend:
        return Spend(self.ledger.total(), self.budget_usd)

    def ensure_call_allowed(self) -> None:
        """Raise ``BudgetExhaustedError`` if the budget is used up."""
        spend = self.spend()
        if spend.state is BudgetState.EXHAUSTED:
            raise BudgetExhaustedError(spend, self.ledger.path)

    def record(self, cost_usd: Decimal) -> Spend:
        """Add one call's cost, logging when the total crosses 80 % and then 100 %."""
        before = self.spend().state
        self.ledger.add(cost_usd)
        after = self.spend()
        if after.state is not before:
            log_state(after)
        return after


def log_state(spend: Spend) -> None:
    """Log the total if it is at or above 80 % of the budget, for instance at startup."""
    if spend.state is BudgetState.WARNING:
        logger.warning("budget warning: %s.", spend.describe())
    elif spend.state is BudgetState.EXHAUSTED:
        logger.error("budget used up: %s. New calls are refused.", spend.describe())


@dataclass(frozen=True)
class RepairLimits:
    """What one repair may use: calls to Claude, dollars, and time (commands included)."""

    max_steps: int = 30
    max_cost_usd: Decimal = Decimal("0.50")
    max_duration_s: float = 600.0

    def __post_init__(self) -> None:
        if self.max_steps <= 0 or self.max_cost_usd <= 0 or self.max_duration_s <= 0:
            raise ValueError("repair limits must be positive")


class LimitReachedError(Exception):
    """A repair reached one of its limits, or the total budget: it stops there."""

    def __init__(self, limit: str, message: str) -> None:
        super().__init__(message)
        #: "steps", "cost", "duration" or "budget".
        self.limit = limit


class RepairBudget:
    """One repair's steps, cost and duration, checked against its limits and the total budget."""

    def __init__(
        self,
        limits: RepairLimits,
        guard: SpendGuard,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.limits = limits
        self._guard = guard
        self._clock = clock
        self._started = clock()
        self.steps = 0
        self.cost_usd = Decimal(0)

    @property
    def elapsed_s(self) -> float:
        return self._clock() - self._started

    def check(self) -> None:
        """Raise ``LimitReachedError`` if one more call to Claude would go past a limit."""
        limits = self.limits
        if self.steps >= limits.max_steps:
            raise LimitReachedError("steps", f"reached the limit of {limits.max_steps} steps")
        if self.cost_usd >= limits.max_cost_usd:
            raise LimitReachedError(
                "cost", f"reached the limit of ${limits.max_cost_usd} for one repair"
            )
        if self.elapsed_s >= limits.max_duration_s:
            raise LimitReachedError(
                "duration", f"reached the limit of {limits.max_duration_s:g} s for one repair"
            )
        try:
            self._guard.ensure_call_allowed()
        except BudgetExhaustedError as error:
            raise LimitReachedError("budget", str(error)) from None

    def record_call(self, cost_usd: Decimal) -> None:
        """Count one call to Claude and add its cost here and to the ledger."""
        self.steps += 1
        self.cost_usd += cost_usd
        self._guard.record(cost_usd)

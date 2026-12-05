"""Tests for the spending caps: a total that persists, a warning at 80 %, a stop at 100 %, and the
limits of one repair."""

from __future__ import annotations

import json
import logging
import os
from decimal import Decimal
from pathlib import Path

import pytest

from ci_agent import spend
from ci_agent.settings import load_settings
from ci_agent.spend import (
    DEFAULT_LEDGER_PATH,
    BudgetExhaustedError,
    BudgetState,
    LedgerError,
    LimitReachedError,
    RepairBudget,
    RepairLimits,
    SpendGuard,
    SpendLedger,
)

ROOT = Path(__file__).resolve().parents[1]


def ledger_path(tmp_path: Path) -> Path:
    return tmp_path / "var" / "spend.json"


def make_guard(tmp_path: Path, budget: str = "20") -> SpendGuard:
    return SpendGuard(SpendLedger(ledger_path(tmp_path)), Decimal(budget))


def test_a_new_ledger_starts_at_zero_and_writes_nothing(tmp_path: Path) -> None:
    guard = make_guard(tmp_path)
    assert guard.spend().spent_usd == 0
    guard.ensure_call_allowed()
    assert not ledger_path(tmp_path).exists()


def test_the_total_survives_a_restart(tmp_path: Path) -> None:
    make_guard(tmp_path).record(Decimal("0.25"))
    make_guard(tmp_path).record(Decimal("0.5"))
    assert make_guard(tmp_path).spend().spent_usd == Decimal("0.75")


def test_two_processes_add_up(tmp_path: Path) -> None:
    # Two ledgers on one file stand for two processes: two repairs at once, say.
    first, second = SpendLedger(ledger_path(tmp_path)), SpendLedger(ledger_path(tmp_path))
    first.add(Decimal("0.25"))
    second.add(Decimal("0.5"))
    assert first.total() == second.total() == Decimal("0.75")


def test_a_budget_used_up_by_another_process_blocks_new_calls(tmp_path: Path) -> None:
    guard = make_guard(tmp_path, "1")
    guard.ensure_call_allowed()
    SpendLedger(ledger_path(tmp_path)).add(Decimal("1.5"))
    with pytest.raises(BudgetExhaustedError, match="CI_AGENT_BUDGET_USD"):
        guard.ensure_call_allowed()


def test_a_ledger_locked_for_too_long_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger = SpendLedger(ledger_path(tmp_path))
    ledger.add(Decimal("0.01"))
    monkeypatch.setattr(spend, "LOCK_TIMEOUT_SECONDS", 0.05)
    # Another holder of the lock, as a stuck process would be.
    holder = os.open(ledger_path(tmp_path).with_name("spend.json.lock"), os.O_RDWR)
    try:
        assert spend._try_lock(holder)  # pyright: ignore[reportPrivateUsage]
        with pytest.raises(LedgerError, match="locked by another process"):
            ledger.add(Decimal("0.01"))
    finally:
        spend._unlock(holder)  # pyright: ignore[reportPrivateUsage]
        os.close(holder)
    assert ledger.add(Decimal("0.01")) == Decimal("0.02")


def test_the_ledger_stores_an_exact_decimal_string(tmp_path: Path) -> None:
    make_guard(tmp_path).record(Decimal("0.0025005"))
    document = json.loads(ledger_path(tmp_path).read_text(encoding="utf-8"))
    assert document["version"] == 1
    assert document["total_usd"] == "0.0025005"
    assert not list(ledger_path(tmp_path).parent.glob("*.tmp"))


def test_warns_once_when_the_total_reaches_80_percent(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    guard = make_guard(tmp_path, "1")
    with caplog.at_level(logging.WARNING, logger="ci_agent.spend"):
        assert guard.record(Decimal("0.79")).state is BudgetState.OK
        assert guard.record(Decimal("0.01")).state is BudgetState.WARNING
        guard.record(Decimal("0.05"))
    assert [record.getMessage() for record in caplog.records] == [
        "budget warning: the agent has spent $0.8000 of its $1.00 budget (80%)."
    ]


def test_refuses_new_calls_once_the_budget_is_used_up(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    guard = make_guard(tmp_path, "1")
    with caplog.at_level(logging.ERROR, logger="ci_agent.spend"):
        assert guard.record(Decimal("1")).state is BudgetState.EXHAUSTED
    assert "New calls are refused" in caplog.text
    with pytest.raises(BudgetExhaustedError, match=r"\$1.0000 of its \$1.00 budget"):
        guard.ensure_call_allowed()


def test_the_refusal_survives_a_restart_and_a_higher_budget_lifts_it(tmp_path: Path) -> None:
    make_guard(tmp_path, "1").record(Decimal("1.2"))
    with pytest.raises(BudgetExhaustedError):
        make_guard(tmp_path, "1").ensure_call_allowed()
    make_guard(tmp_path, "2").ensure_call_allowed()


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        "{}",
        '{"version": 2, "total_usd": "1"}',
        '{"version": 1, "total_usd": "-1"}',
        '{"version": 1, "total_usd": "NaN"}',
        '{"version": 1, "total_usd": "lots"}',
    ],
)
def test_an_unreadable_ledger_blocks_every_call(tmp_path: Path, content: str) -> None:
    ledger_path(tmp_path).parent.mkdir()
    ledger_path(tmp_path).write_text(content, encoding="utf-8")
    with pytest.raises(LedgerError, match="delete it to count from zero"):
        make_guard(tmp_path)


def test_a_cost_cannot_be_negative(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="negative"):
        SpendLedger(ledger_path(tmp_path)).add(Decimal("-0.01"))


def test_the_budget_must_be_positive(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="positive"):
        make_guard(tmp_path, "0")


def test_the_budget_comes_from_the_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CI_AGENT_BUDGET_USD", raising=False)
    assert load_settings(None).ci_agent_budget_usd == Decimal(20)
    monkeypatch.setenv("CI_AGENT_BUDGET_USD", "3.5")
    assert load_settings(None).ci_agent_budget_usd == Decimal("3.5")


def test_the_ledger_lives_in_a_git_ignored_folder() -> None:
    assert DEFAULT_LEDGER_PATH.parts[0] == "var"
    assert "var/" in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def make_budget(tmp_path: Path, limits: RepairLimits, budget: str = "20") -> RepairBudget:
    return RepairBudget(limits, make_guard(tmp_path, budget), clock=Clock())


def test_a_repair_counts_its_steps_and_its_cost(tmp_path: Path) -> None:
    repair = make_budget(tmp_path, RepairLimits())
    repair.check()
    repair.record_call(Decimal("0.01"))
    repair.record_call(Decimal("0.02"))
    assert (repair.steps, repair.cost_usd) == (2, Decimal("0.03"))
    assert SpendLedger(ledger_path(tmp_path)).total() == Decimal("0.03")


def test_a_repair_stops_at_its_step_limit(tmp_path: Path) -> None:
    repair = make_budget(tmp_path, RepairLimits(max_steps=2))
    for _ in range(2):
        repair.check()
        repair.record_call(Decimal("0.001"))
    with pytest.raises(LimitReachedError, match="limit of 2 steps") as caught:
        repair.check()
    assert caught.value.limit == "steps"


def test_a_repair_stops_at_its_cost_limit(tmp_path: Path) -> None:
    repair = make_budget(tmp_path, RepairLimits(max_cost_usd=Decimal("0.05")))
    repair.record_call(Decimal("0.04"))
    repair.check()
    repair.record_call(Decimal("0.02"))
    with pytest.raises(LimitReachedError, match=r"limit of \$0.05 for one repair") as caught:
        repair.check()
    assert caught.value.limit == "cost"


def test_a_repair_stops_at_its_time_limit(tmp_path: Path) -> None:
    clock = Clock()
    repair = RepairBudget(RepairLimits(max_duration_s=600), make_guard(tmp_path), clock=clock)
    clock.now += 599
    repair.check()
    clock.now += 1
    assert repair.elapsed_s == 600
    with pytest.raises(LimitReachedError, match="limit of 600 s") as caught:
        repair.check()
    assert caught.value.limit == "duration"


def test_a_repair_stops_when_the_total_budget_is_used_up(tmp_path: Path) -> None:
    repair = make_budget(tmp_path, RepairLimits(), budget="0.01")
    repair.record_call(Decimal("0.01"))
    with pytest.raises(LimitReachedError, match="budget used up") as caught:
        repair.check()
    assert caught.value.limit == "budget"


@pytest.mark.parametrize(
    "limits",
    [{"max_steps": 0}, {"max_cost_usd": Decimal(0)}, {"max_duration_s": -1.0}],
)
def test_repair_limits_must_be_positive(limits: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="positive"):
        RepairLimits(**limits)  # pyright: ignore[reportArgumentType]


def test_the_default_repair_limits_are_the_planned_ones() -> None:
    assert RepairLimits() == RepairLimits(30, Decimal("0.50"), 600.0)

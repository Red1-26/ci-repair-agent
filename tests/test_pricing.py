"""Tests for the price list and the cost of a call."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from ci_agent.pricing import (
    DEFAULT_PRICES_PATH,
    ModelPrice,
    PricingError,
    TokenUsage,
    call_cost,
    load_prices,
)

HAIKU = "claude-haiku-5-5"


@pytest.fixture(scope="module")
def haiku() -> ModelPrice:
    return load_prices().price(HAIKU)


def test_every_price_says_where_and_when_it_was_read() -> None:
    prices = load_prices()
    assert HAIKU in prices.models
    for price in prices.models.values():
        assert str(price.source) == "https://platform.claude.com/docs/en/about-claude/pricing"
        assert price.checked_on >= date(2026, 12, 5)


def test_prices_are_exact_decimals(haiku: ModelPrice) -> None:
    assert haiku.input == Decimal("0.10")
    assert haiku.cache_write_5m == Decimal("0.125")
    assert haiku.cache_read == Decimal("0.01")
    assert haiku.long_context_threshold_tokens == 100_000


def test_a_model_without_a_price_is_refused() -> None:
    with pytest.raises(PricingError, match=r"no price for 'claude-unknown'.*cannot be capped"):
        load_prices().price("claude-unknown")


def test_a_call_costs_its_tokens_at_their_rates(haiku: ModelPrice) -> None:
    usage = TokenUsage(input_tokens=10_000, output_tokens=2_000, cache_read_input_tokens=50_000)
    # 10k x 0.10 + 2k x 0.50 + 50k x 0.01, per million.
    assert call_cost(usage, haiku) == Decimal("0.0025")


def test_cache_writes_are_priced_by_their_duration(haiku: ModelPrice) -> None:
    usage = TokenUsage(
        cache_creation_input_tokens=30_000,
        cache_write_5m_tokens=20_000,
        cache_write_1h_tokens=10_000,
    )
    # 20k x 0.125 + 10k x 0.20, per million.
    assert call_cost(usage, haiku) == Decimal("0.0045")


@pytest.mark.parametrize(("five", "hour"), [(None, None), (20_000, None), (1, 1)])
def test_without_a_breakdown_that_adds_up_cache_writes_cost_the_dearer_rate(
    haiku: ModelPrice, five: int | None, hour: int | None
) -> None:
    usage = TokenUsage(
        cache_creation_input_tokens=30_000, cache_write_5m_tokens=five, cache_write_1h_tokens=hour
    )
    assert call_cost(usage, haiku) == Decimal("0.006")  # 30k x 0.20


def test_a_prompt_over_the_threshold_pays_long_context_rates_for_every_token(
    haiku: ModelPrice,
) -> None:
    at_threshold = TokenUsage(
        input_tokens=40_000, cache_read_input_tokens=60_000, output_tokens=1_000
    )
    over = TokenUsage(input_tokens=40_001, cache_read_input_tokens=60_000, output_tokens=1_000)
    assert at_threshold.prompt_tokens == 100_000
    # 40k x 0.10 + 60k x 0.01 + 1k x 0.50 = 4 + 0.6 + 0.5, per million.
    assert call_cost(at_threshold, haiku) == Decimal("0.0051")
    # 40,001 x 0.50 + 60k x 0.05 + 1k x 2.50 = 20.0005 + 3 + 2.5, per million.
    assert call_cost(over, haiku) == Decimal("0.0255005")


def test_cache_writes_count_in_the_prompt_length(haiku: ModelPrice) -> None:
    usage = TokenUsage(input_tokens=1, cache_creation_input_tokens=100_000)
    assert usage.prompt_tokens == 100_001
    assert call_cost(usage, haiku) == Decimal("0.1000005")  # 1 x 0.50 + 100k x 1.00


def test_a_model_without_long_context_rates_pays_the_same_at_any_length() -> None:
    sonnet = load_prices().price("claude-sonnet-5-5")
    usage = TokenUsage(input_tokens=500_000)
    assert call_cost(usage, sonnet) == Decimal("1.00")  # 500k x 2.00


def test_token_counts_cannot_be_negative() -> None:
    with pytest.raises(ValueError, match="negative"):
        TokenUsage(output_tokens=-1)


def test_usages_add_up() -> None:
    total = TokenUsage(1, 2, 3, 4, 4, 0) + TokenUsage(10, 20, 30, 40)
    assert total == TokenUsage(11, 22, 33, 44)


def test_a_threshold_without_its_rates_is_refused(tmp_path: Path) -> None:
    text = DEFAULT_PRICES_PATH.read_text("utf-8")
    broken = text.replace('[models."claude-haiku-5-5".long_context]', "[unused]", 1)
    (tmp_path / "prices.toml").write_text(broken, "utf-8")
    with pytest.raises(ValidationError, match="go together"):
        load_prices(tmp_path / "prices.toml")

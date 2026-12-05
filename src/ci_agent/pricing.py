"""List prices of the Claude models and the cost of each call, in US dollars.

Prices live in ``data/prices.toml``, each with the page it was read from and the day it was
checked. A call's cost is computed from the token counts its response reports (``usage``). Money
is ``Decimal`` throughout: prices are parsed as exact decimals, never as floats.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, model_validator

DEFAULT_PRICES_PATH = Path(__file__).resolve().parents[2] / "data" / "prices.toml"

_PER_MILLION = Decimal(1_000_000)


class PricingError(LookupError):
    """The price list has no entry for the model the agent is about to use."""


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class TokenRates(_Frozen):
    """US dollars per million tokens."""

    input: Decimal = Field(ge=0)
    output: Decimal = Field(ge=0)
    cache_write_5m: Decimal = Field(ge=0)
    cache_write_1h: Decimal = Field(ge=0)
    cache_read: Decimal = Field(ge=0)


class ModelPrice(TokenRates):
    source: HttpUrl
    checked_on: date
    #: Above this many prompt tokens, a request pays the ``long_context`` rates for all its tokens.
    long_context_threshold_tokens: int | None = Field(default=None, gt=0)
    long_context: TokenRates | None = None

    @model_validator(mode="after")
    def _long_context_complete(self) -> Self:
        if (self.long_context_threshold_tokens is None) != (self.long_context is None):
            raise ValueError("long_context_threshold_tokens and long_context go together")
        return self


class PriceList(_Frozen):
    models: dict[str, ModelPrice]

    def price(self, model: str) -> ModelPrice:
        try:
            return self.models[model]
        except KeyError:
            raise PricingError(
                f"no price for {model!r} in data/prices.toml: its spending cannot be capped; "
                f"priced models: {', '.join(self.models)}"
            ) from None


def load_prices(path: Path = DEFAULT_PRICES_PATH) -> PriceList:
    """Load and validate the price list."""
    with path.open("rb") as file:
        return PriceList.model_validate(tomllib.load(file, parse_float=Decimal))


@dataclass(frozen=True)
class TokenUsage:
    """Token counts of one response, as its ``usage`` field reports them.

    ``input_tokens`` excludes the prompt tokens read from or written to the cache: the API counts
    those separately. The cache writes are broken down by duration when the API says which
    (``usage.cache_creation``); otherwise they are priced at the dearer duration.
    """

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_write_5m_tokens: int | None = None
    cache_write_1h_tokens: int | None = None

    def __post_init__(self) -> None:
        counts = (
            self.input_tokens,
            self.output_tokens,
            self.cache_read_input_tokens,
            self.cache_creation_input_tokens,
            self.cache_write_5m_tokens or 0,
            self.cache_write_1h_tokens or 0,
        )
        if min(counts) < 0:
            raise ValueError("token counts cannot be negative")

    @property
    def prompt_tokens(self) -> int:
        """The prompt's length: what decides whether long-context prices apply."""
        return self.input_tokens + self.cache_read_input_tokens + self.cache_creation_input_tokens

    def __add__(self, other: TokenUsage) -> TokenUsage:
        """The totals of two responses, for a repair's report (not for pricing)."""
        return TokenUsage(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            cache_read_input_tokens=self.cache_read_input_tokens + other.cache_read_input_tokens,
            cache_creation_input_tokens=(
                self.cache_creation_input_tokens + other.cache_creation_input_tokens
            ),
        )


def call_cost(usage: TokenUsage, price: ModelPrice) -> Decimal:
    """The cost of one response, at the rates its prompt length calls for."""
    rates: TokenRates = price
    threshold = price.long_context_threshold_tokens
    if price.long_context is not None and threshold is not None and usage.prompt_tokens > threshold:
        rates = price.long_context
    per_million = (
        usage.input_tokens * rates.input
        + usage.output_tokens * rates.output
        + usage.cache_read_input_tokens * rates.cache_read
        + _cache_writes(usage, rates)
    )
    return per_million / _PER_MILLION


def _cache_writes(usage: TokenUsage, rates: TokenRates) -> Decimal:
    five = usage.cache_write_5m_tokens
    hour = usage.cache_write_1h_tokens
    if five is not None and hour is not None and five + hour == usage.cache_creation_input_tokens:
        return five * rates.cache_write_5m + hour * rates.cache_write_1h
    # No breakdown, or one that does not add up: the estimate errs on the expensive side.
    return usage.cache_creation_input_tokens * max(rates.cache_write_5m, rates.cache_write_1h)

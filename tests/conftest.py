"""Shared test setup: no test reaches the network (project rules: unit tests never touch it)."""

from __future__ import annotations

from collections.abc import Generator

import pytest

from network_guard import NetworkGuard


@pytest.fixture(scope="session", autouse=True)
def blocked_network() -> Generator[NetworkGuard]:
    """The guard, installed before any test or fixture runs, module-scoped ones included."""
    with pytest.MonkeyPatch.context() as patch:
        guard = NetworkGuard()
        guard.install(patch)
        yield guard


@pytest.fixture(autouse=True)
def network_guard(blocked_network: NetworkGuard) -> Generator[NetworkGuard]:
    """Fails the test that tried to reach the network, even if the code under test hid the error.

    Attempts made while a module-scoped fixture was set up count against the first test using it.
    """
    yield blocked_network
    attempts = list(blocked_network.attempts)
    blocked_network.attempts.clear()
    assert not attempts, f"a test tried to reach the network: {attempts}"

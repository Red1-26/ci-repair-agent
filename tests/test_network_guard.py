"""Tests for the network guard that every test runs under (see conftest.py)."""

from __future__ import annotations

import asyncio
import socket

import pytest

from network_guard import NetworkAccessError, NetworkGuard, is_this_machine


def test_a_dns_lookup_fails(network_guard: NetworkGuard) -> None:
    with pytest.raises(NetworkAccessError):
        socket.getaddrinfo("api.anthropic.com", 443)
    assert network_guard.attempts == ["api.anthropic.com:443"]
    # Attempted on purpose: do not fail the test for it.
    network_guard.attempts.clear()


def test_a_connection_to_an_address_fails(network_guard: NetworkGuard) -> None:
    with socket.socket() as sock, pytest.raises(NetworkAccessError):
        # 192.0.2.1 is reserved for documentation: nothing answers there anyway.
        sock.connect(("192.0.2.1", 443))
    assert network_guard.attempts == ["192.0.2.1:443"]
    network_guard.attempts.clear()


def test_this_machine_stays_reachable() -> None:
    left, right = socket.socketpair()
    with left, right:
        left.sendall(b"ping")
        assert right.recv(4) == b"ping"
    # An event loop starts: on Windows it opens a loopback socket for itself.
    asyncio.run(asyncio.sleep(0))


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("localhost", True),
        ("127.0.0.1", True),
        ("127.8.9.10", True),
        ("::1", True),
        (None, True),
        (b"127.0.0.1", True),
        ("api.github.com", False),
        ("10.0.0.1", False),
        ("2001:db8::1", False),
        ("localhost.example.com", False),
    ],
)
def test_only_loopback_counts_as_this_machine(host: object, expected: bool) -> None:
    assert is_this_machine(host) is expected

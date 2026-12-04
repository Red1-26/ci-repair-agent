"""Keeps the tests off the network: lookups and connections that would leave this machine fail.

``conftest.py`` installs the guard for the whole session. Loopback stays open: asyncio needs it on
Windows for its own wake-up socket. Every service the agent uses is reached by host name, so the
DNS lookup is the check that matters; ``socket.connect`` is guarded too, for addresses given as
numbers (asyncio's Windows event loop connects without it, so a bare address there gets through).
"""

from __future__ import annotations

import ipaddress
import socket
from typing import Any, cast

import pytest


class NetworkAccessError(RuntimeError):
    """A test tried to reach the network."""


def is_this_machine(host: object) -> bool:
    """Whether ``host`` names this machine: ``localhost`` or a loopback address."""
    if host is None:
        # getaddrinfo(None, port) looks up an address to listen on.
        return True
    if isinstance(host, bytes):
        host = host.decode("ascii", errors="replace")
    if not isinstance(host, str):
        return False
    if host in {"", "localhost"}:
        return True
    try:
        # An IPv6 scope ("fe80::1%eth0") is not part of the address.
        return ipaddress.ip_address(host.partition("%")[0]).is_loopback
    except ValueError:
        return False


class NetworkGuard:
    """Refuses lookups and connections that would leave this machine, and keeps a list of them."""

    def __init__(self) -> None:
        self.attempts: list[str] = []

    def install(self, patch: pytest.MonkeyPatch) -> None:
        real_getaddrinfo = socket.getaddrinfo
        real_connect = socket.socket.connect
        real_connect_ex = socket.socket.connect_ex

        def getaddrinfo(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
            self.check(host, port)
            return real_getaddrinfo(host, port, *args, **kwargs)

        def connect(sock: socket.socket, address: Any) -> None:
            self._check_address(sock, address)
            real_connect(sock, address)

        def connect_ex(sock: socket.socket, address: Any) -> int:
            self._check_address(sock, address)
            return real_connect_ex(sock, address)

        patch.setattr(socket, "getaddrinfo", getaddrinfo)
        patch.setattr(socket.socket, "connect", connect)
        patch.setattr(socket.socket, "connect_ex", connect_ex)

    def check(self, host: object, port: object) -> None:
        if not is_this_machine(host):
            self.attempts.append(f"{host}:{port}")
            raise NetworkAccessError(f"tests must not reach the network (tried {host}:{port})")

    def _check_address(self, sock: socket.socket, address: object) -> None:
        # Other families (Unix sockets) never leave the machine.
        if sock.family in (socket.AF_INET, socket.AF_INET6) and isinstance(address, tuple):
            host, port, *_ = cast(tuple[object, ...], address)
            self.check(host, port)

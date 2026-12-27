"""Ciò che vale per ogni prova del simulatore: niente rete, niente attese."""
from __future__ import annotations

import ipaddress
import socket
import sys
from pathlib import Path

import pytest

# Le prove usano le fatture e gli schemi delle altre: servono anche lanciando
# solo questa cartella.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from einvoice.transport import _http
from einvoice.transport._tokens import forget_tokens


class LeftTheMachine(AssertionError):
    """Una connessione, o una richiesta al DNS, verso un'altra macchina."""


def _is_here(address: object) -> bool:
    if not isinstance(address, tuple):
        return True  # un socket di famiglia Unix
    try:
        return ipaddress.ip_address(str(address[0]).partition("%")[0]).is_loopback
    except ValueError:
        return address[0] == "localhost"


@pytest.fixture(autouse=True)
def nothing_leaves_the_machine(monkeypatch):
    """Ogni strada verso la rete si ferma, tranne quella verso questa macchina."""
    connect, connect_ex, resolve = socket.socket.connect, socket.socket.connect_ex, socket.getaddrinfo

    def guarded(original):
        def call(self, address):
            if not _is_here(address):
                raise LeftTheMachine(f"connessione verso {address}")
            return original(self, address)
        return call

    def lookup(host, *args, **kwargs):
        if host is not None and not _is_here((host.decode() if isinstance(host, bytes) else host,)):
            raise LeftTheMachine(f"richiesta al DNS per {host}")
        return resolve(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", guarded(connect))
    monkeypatch.setattr(socket.socket, "connect_ex", guarded(connect_ex))
    monkeypatch.setattr(socket, "getaddrinfo", lookup)


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    """Le pause fra un tentativo e l'altro si contano, non si fanno."""
    pauses: list[float] = []

    async def pause(seconds: float) -> None:
        pauses.append(seconds)

    monkeypatch.setattr(_http, "_sleep", pause)
    return pauses


@pytest.fixture(autouse=True)
def fresh_tokens():
    forget_tokens()

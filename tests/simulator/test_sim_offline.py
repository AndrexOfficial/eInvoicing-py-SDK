"""Niente esce dalla macchina: nessun socket, nessun DNS, nessun proxy.

La guardia vale per tutta la cartella (``conftest.py``). Qui si prova che ferma
davvero, e che un giro intero passa anche quando i socket non esistono affatto.
"""
from __future__ import annotations

import smtplib
import socket
import ssl

import httpx
import pytest
from sim_tools import PROVIDERS, adapter, run, sale_for, send, shape_of

from einvoice.simulator import simulator_of


class SocketOpened(AssertionError):
    pass


@pytest.fixture
def no_sockets(monkeypatch):
    """Nemmeno verso questa macchina: aprire un socket è già un errore."""

    def refuse(*_args, **_kwargs):
        raise SocketOpened("socket aperto")

    # asyncio ne usa una coppia per svegliarsi: quella resta.
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", refuse)


@pytest.mark.parametrize("key", PROVIDERS)
def test_a_whole_round_opens_no_socket(key, no_sockets, monkeypatch):
    """Invio, stato, recupero e diagnosi, con un proxy nell'ambiente che nessuno deve usare."""
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://proxy.example:3128")
    transport = adapter(key, environment="simulator")
    result = send(transport, key)
    assert run(transport.fetch_status(result.provider_id)).environment == "simulator"
    assert run(transport.check()).sending == "simulated"
    run(transport.recover(*sale_for(key)))
    assert all(".invalid" in (exchange.request_headers.get("host") or ".invalid")
               for exchange in simulator_of(transport).log), "gli indirizzi simulati non esistono"


def test_the_guard_of_this_folder_stops_every_way_out():
    for attempt in (
            lambda: socket.create_connection(("192.0.2.1", 80), timeout=1),
            lambda: socket.create_connection(("fornitore.example", 443), timeout=1),
            lambda: socket.socket().connect_ex(("192.0.2.1", 80)),
            lambda: smtplib.SMTP("smtp.example", 25, timeout=1),
            lambda: httpx.get("https://fornitore.example/", trust_env=False)):
        with pytest.raises(AssertionError, match=r"DNS|connessione"):
            attempt()


def test_every_shape_is_in_the_round():
    assert {shape_of(key) for key in PROVIDERS} == {
        "aruba", "fattureincloud", "hub", "ksef", "pec", "sdicoop", "verifactu", "zucchetti"}

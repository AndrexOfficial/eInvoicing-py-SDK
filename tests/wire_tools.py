"""Un filo per le prove: risponde da un elenco e ricorda le richieste.

Si passa come ``wire=`` a un trasporto, che così usa lo stesso codice della
produzione senza rete e senza toccare i moduli del pacchetto.
"""
from __future__ import annotations

import json
from collections.abc import Callable
from datetime import date
from decimal import Decimal
from typing import Any

import httpx

from einvoice import Address, DocumentType, Invoice, LineItem, Party, get_renderer
from einvoice.formats.base import RenderedDocument

Reply = httpx.Response | Callable[[httpx.Request], httpx.Response]


def sale(number: str = "2026/0007", *, on: date = date(2026, 12, 26), renderer: str = "fatturapa",
         kind: DocumentType = DocumentType.INVOICE, **options: Any) -> tuple[RenderedDocument, Invoice]:
    """Una fattura qualunque e il suo file: gli argomenti di ``transmit``."""
    invoice = Invoice(
        number=number, date=on, document_type=kind,
        seller=Party(name="Trattoria da Mario", vat_number="01234567897",
                     address=Address("Via Roma 1", "20100", "Milano", "MI")),
        buyer=Party(name="ACME Srl", vat_number="09876543217",
                    address=Address("Via Verdi 9", "00100", "Roma", "RM")),
        lines=[LineItem.from_gross("Cena", 1, Decimal("122.00"), 22)])
    return get_renderer(renderer, **options).render(invoice), invoice


def ok(body: Any = None, status: int = 200, **headers: str) -> httpx.Response:
    """Una risposta JSON."""
    return httpx.Response(status, json=body if body is not None else {},
                          headers={k.replace("_", "-"): v for k, v in headers.items()})


def lost(kind: type[Exception] = httpx.ReadTimeout) -> Callable[[httpx.Request], httpx.Response]:
    """La risposta che non arriva."""
    def reply(request: httpx.Request) -> httpx.Response:
        raise kind("persa", request=request)  # type: ignore[call-arg]
    return reply


class ScriptedWire:
    """Un :class:`~einvoice.transport.wire.Wire` con le risposte già scritte.

    ``replies`` si consumano in ordine; ``routes`` rispondono per pezzo di
    indirizzo (``"POST /send"``), quante volte serve.
    """

    simulated = False

    def __init__(self, *replies: Reply, routes: dict[str, Reply] | None = None) -> None:
        self.replies = list(replies)
        self.routes = dict(routes or {})
        self.seen: list[httpx.Request] = []

    def _reply(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        for wanted, reply in self.routes.items():
            method, _, path = wanted.partition(" ")
            if request.method == method and request.url.path.endswith(path):
                return self._answer(reply, request)
        if not self.replies:
            raise AssertionError(f"richiesta non prevista: {request.method} {request.url}")
        return self._answer(self.replies.pop(0), request)

    @staticmethod
    def _answer(reply: Reply, request: httpx.Request) -> httpx.Response:
        if callable(reply):
            return reply(request)
        # La stessa risposta può servire più volte: se ne dà una copia.
        return httpx.Response(reply.status_code, content=reply.content, headers=reply.headers)

    def http(self, *, timeout: float = 30.0, verify: Any = True) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self._reply), timeout=timeout)

    def smtp(self, host: str, port: int, **_: Any) -> Any:
        raise AssertionError("SMTP non previsto")

    def imap(self, host: str, port: int, **_: Any) -> Any:
        raise AssertionError("IMAP non previsto")

    # ── leggere ciò che è partito ─────────────────────────────────────
    @property
    def calls(self) -> list[str]:
        return [f"{r.method} {r.url.raw_path.decode().partition('?')[0]}" for r in self.seen]

    def body(self, index: int = -1) -> Any:
        return json.loads(self.seen[index].content)

"""Ciò che succede a ogni connessione: l'indirizzo è ammesso, nessun redirect,
un evento per i log.

Avvolge il filo (la rete vera come quello passato da fuori) e i client che un
chiamante consegna già aperti: un adattatore non ha altra strada verso la rete.
"""
from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import Awaitable, Callable, Iterator
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl, urlsplit

from .events import observed, safe_path

if TYPE_CHECKING:
    from ._gate import Gate

__all__ = ["Departure", "GuardedClient", "GuardedWire", "Traffic", "counted", "leaving"]


@dataclass
class Traffic:
    """Che cosa è partito durante una chiamata a un adattatore."""

    asked: int = 0
    documents: int = 0


#: Una per chiamata: due invii nello stesso momento non si contano a vicenda.
_TRAFFIC: ContextVar[Traffic | None] = ContextVar("einvoice_traffic", default=None)


@contextlib.contextmanager
def counted() -> Iterator[Traffic]:
    """Conta ciò che parte da qui in poi, chiamate annidate comprese."""
    outer, inner = _TRAFFIC.get(), Traffic()
    _TRAFFIC.set(inner)
    try:
        yield inner
    finally:
        _TRAFFIC.set(outer)
        if outer is not None:
            outer.asked += inner.asked
            outer.documents += inner.documents


def leaving(*, document: bool) -> None:
    """Una richiesta sta per partire. ``document``: ne porta uno."""
    traffic = _TRAFFIC.get()
    if traffic is not None:
        traffic.asked += 1
        traffic.documents += document


class Departure:
    """La partenza di un documento da un thread, che continua anche quando chi lo
    aspettava ha smesso. Dopo :meth:`stop` il documento o era già partito, ed è
    contato, o non parte più."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stopped = False

    def leave(self) -> None:
        """Il documento parte adesso.

        :raises asyncio.CancelledError: l'invio è stato interrotto prima.
        """
        with self._lock:
            if self._stopped:
                raise asyncio.CancelledError
            leaving(document=True)

    def stop(self) -> None:
        with self._lock:
            self._stopped = True


class GuardedClient:
    """Un client HTTP che chiede il permesso prima di ogni richiesta."""

    def __init__(self, inner: Any, gate: Gate):
        self._inner = inner
        self._gate = gate
        #: Il numero del tentativo, per l'evento: lo scrive chi ripete.
        self.attempt = 1
        #: La richiesta porta un documento. ``None`` = lo dice il metodo.
        self.sends: bool | None = None

    async def __aenter__(self) -> GuardedClient:
        await self._inner.__aenter__()
        return self

    async def __aexit__(self, *exc: Any) -> Any:
        return await self._inner.__aexit__(*exc)

    async def aclose(self) -> None:
        await self._inner.aclose()

    async def request(self, method: str, url: str, **kwargs: Any) -> Any:
        return await self._send(self._inner.request, method, str(url), (method, url), kwargs)

    async def post(self, url: str, **kwargs: Any) -> Any:
        return await self._send(self._inner.post, "POST", str(url), (url,), kwargs)

    async def _send(self, call: Callable[..., Awaitable[Any]], method: str, url: str,
                    args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        gate = self._gate
        gate.check(url)
        parts, params = urlsplit(url), kwargs.get("params")
        if params is None:  # quando ci sono, httpx li mette al posto della query dell'indirizzo
            params = dict(parse_qsl(parts.query))
        body = kwargs.get("json") if kwargs.get("json") is not None else kwargs.get("data")
        # Un client passato da fuori può avere intestazioni sue.
        for headers in (getattr(self._inner, "headers", None), kwargs.get("headers")):
            gate.check_host(url, headers)
        gate.check_key(kwargs.get("headers"))
        gate.check_parameter(method, url, kwargs.get("headers"), params, body)
        if getattr(self._inner, "follow_redirects", False):
            # Un client passato da fuori può seguire i redirect: porterebbe
            # credenziali e documento su un indirizzo mai controllato.
            kwargs["follow_redirects"] = False
        leaving(document=self.sends if self.sends is not None else method.upper() not in ("GET", "HEAD"))
        with observed(gate.emit, transport=gate.name, environment=str(gate.named),
                      method=method, host=parts.hostname or "",
                      path=safe_path(parts.path, gate.private_values()),
                      attempt=self.attempt) as outcome:
            response = await call(*args, **kwargs)
            outcome.status = getattr(response, "status_code", None)
        return response


class GuardedWire:
    """Un filo che apre solo verso gli indirizzi ammessi."""

    def __init__(self, gate: Gate):
        self._gate = gate
        self.simulated = gate.inner.simulated

    def http(self, *, timeout: float, verify: Any = True) -> GuardedClient:
        return GuardedClient(self._gate.inner.http(timeout=timeout, verify=verify), self._gate)

    def smtp(self, host: str, port: int, *, timeout: float, security: str, context: Any) -> Any:
        self._gate.check_mail(host)
        leaving(document=False)
        return self._gate.inner.smtp(host, port, timeout=timeout, security=security, context=context)

    def imap(self, host: str, port: int, *, timeout: float, security: str, context: Any) -> Any:
        self._gate.check_mail(host)
        leaving(document=False)
        return self._gate.inner.imap(host, port, timeout=timeout, security=security, context=context)

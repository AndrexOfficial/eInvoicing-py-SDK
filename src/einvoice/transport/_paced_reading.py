"""La lettura di tutte le fatture ricevute, da chi ammette poche richieste.

``received`` si ferma quando il fornitore dice «troppe richieste». Dove il limite arriva dopo
poche fatture, chi riparte riscarica ogni volta le prime e alle altre non arriva mai: qui si
aspetta che il limite passi e si riprende dal punto in cui si era. Una chiamata sola solleva
:class:`~einvoice.errors.RateLimited`, come per tutti gli altri.
"""
from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import date, datetime
from functools import partial
from typing import ClassVar, TypeVar

from ..errors import RateLimited
from . import _http
from .base import Transport
from .inbound import ReceivedDocument

__all__ = ["PacedReading"]

_T = TypeVar("_T")


class PacedReading(Transport):
    """Un trasporto il cui ``received`` aspetta il suo turno."""

    #: L'attesa più lunga, in secondi: quella del limite che il fornitore pubblica. Oltre,
    #: decide chi chiama.
    _longest_wait: ClassVar[float] = 0.0

    async def _in_turn(self, read: Callable[[], Awaitable[_T]]) -> _T:
        """La risposta di ``read``. Al limite si aspetta e si riprova, una volta.

        :raises RateLimited: non è bastato, o il limite è un altro. Insistere lo allungherebbe.
        """
        try:
            return await read()
        except RateLimited as exc:
            if exc.retry_after is None or exc.retry_after > self._longest_wait:
                raise
            wait = exc.retry_after
        await _http._sleep(wait)
        return await read()

    async def _entries(self, since: date | datetime | None, seen: set[str], *,
                       at_once: bool) -> AsyncIterator[ReceivedDocument]:
        """Le voci mai viste, una pagina alla volta. Chi conferma legge prima l'elenco intero,
        come per tutti gli altri: sono poche richieste."""
        if at_once:
            async for entry in super()._entries(since, seen, at_once=True):
                yield entry
            return
        after: str | None = None
        while True:
            page = await self._in_turn(partial(self.list_received, after=after, since=since))
            for entry in page.documents:
                if entry.provider_id not in seen:
                    yield entry
            if page.next is None or page.next == after:
                return
            after = page.next

    async def _downloaded(self, entry: ReceivedDocument) -> ReceivedDocument:
        return await self._in_turn(partial(super()._downloaded, entry))

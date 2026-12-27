"""Le credenziali dentro il percorso, per il fornitore che le vuole lì.

L'adattatore scrive il percorso con le parole della documentazione
(``/upload/apiKey/password/2``): è ciò che leggono gli errori, gli eventi e ``raw``. I valori
prendono il loro posto qui, sotto i controlli dell'ambiente, un attimo prima della connessione.

Restano fuori anche dalla riga che ``httpx`` scrive da sé per ogni richiesta, dall'errore di rete che
porta con sé la richiesta, e da una risposta che ripete l'indirizzo.
"""
from __future__ import annotations

import logging
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from .._guard import GuardedClient, GuardedWire
from .._http import _import_httpx, redact, require_tls

if TYPE_CHECKING:
    from .._gate import Gate

__all__ = ["KeyedPathWire"]

#: I valori della chiamata in corso: due chiamate insieme non si mascherano a vicenda.
_HIDDEN: ContextVar[tuple[str, ...]] = ContextVar("einvoice_path_credentials", default=())
#: Da quanti caratteri un valore si nasconde anche da solo, e da quanti il percorso si cerca in una
#: risposta riuscita: più corto potrebbe essere un pezzo di un file in base64.
_SHORT, _LONG = 4, 12
#: Intestazioni che parlano di un corpo che qui è già stato letto e riscritto.
_FRAMING = frozenset({"content-encoding", "content-length", "transfer-encoding"})


class _Masking(logging.Filter):
    """La riga di ``httpx`` senza ciò che l'indirizzo di questa chiamata porta di segreto."""

    def filter(self, record: logging.LogRecord) -> bool:
        hidden = _HIDDEN.get()
        if hidden:
            record.msg, record.args = redact(record.getMessage(), list(hidden)), ()
        return True


_MASKING = _Masking()


@contextmanager
def _unlogged(hidden: tuple[str, ...]) -> Iterator[None]:
    logging.getLogger("httpx").addFilter(_MASKING)  # aggiungerlo due volte non fa niente
    mark = _HIDDEN.set(hidden)
    try:
        yield
    finally:
        _HIDDEN.reset(mark)


class _KeyedClient:
    """Un client che mette le credenziali al posto delle parole."""

    def __init__(self, inner: Any, values: Mapping[str, str]) -> None:
        self._inner = inner
        self._words = "/" + "/".join(values)
        self._written = "/" + "/".join(quote(value, safe="") for value in values.values())
        # Un valore di due lettere da solo cancellerebbe mezza risposta: lui si nasconde nel
        # percorso, insieme agli altri.
        alone = {text for value in values.values() for text in (value, quote(value, safe="")) if len(text) >= _SHORT}
        paths = {self._written, "/" + "/".join(values.values())}
        self._hidden = tuple(sorted({*paths, *alone}, key=len, reverse=True))
        self._paths = tuple(path for path in paths if len(path) >= _LONG)

    # Ciò che il cancello guarda di un client passato da fuori.
    @property
    def headers(self) -> Any:
        return getattr(self._inner, "headers", None)

    @property
    def follow_redirects(self) -> bool:
        return bool(getattr(self._inner, "follow_redirects", False))

    async def __aenter__(self) -> _KeyedClient:
        await self._inner.__aenter__()
        return self

    async def __aexit__(self, *exc: Any) -> Any:
        return await self._inner.__aexit__(*exc)

    async def aclose(self) -> None:
        await self._inner.aclose()

    async def post(self, url: str, **sent: Any) -> Any:
        return await self.request("POST", url, **sent)

    async def request(self, method: str, url: str, **sent: Any) -> Any:
        """:raises ProviderConfigError: l'indirizzo non è cifrato."""
        require_tls(url)
        with _unlogged(self._hidden):
            try:
                response = await self._inner.request(method, url.replace(self._words, self._written, 1), **sent)
            except Exception as exc:
                self._forget(exc, method, url)
                raise
        return self._clean(response)

    def _forget(self, exc: Exception, method: str, url: str) -> None:
        """Un errore di rete porta la richiesta con sé: qui resta quella con le parole."""
        exc.args = tuple(redact(part, list(self._hidden)) if isinstance(part, str) else part for part in exc.args)
        httpx = _import_httpx()
        if isinstance(exc, httpx.RequestError):
            exc.request = httpx.Request(method, url)

    def _clean(self, response: Any) -> Any:
        """La risposta senza le credenziali. In un sì in JSON, che può portare un file, si cerca solo
        il percorso intero."""
        content, where = response.content, response.headers.get("Location") or ""
        fine = response.status_code < 300 and content.lstrip()[:1] in (b"{", b"[")
        for value in self._paths if fine else self._hidden:
            content = content.replace(value.encode("utf-8"), b"***")
        told = redact(where, list(self._hidden))
        if (content, told) == (response.content, where):
            return response
        headers = {name: value for name, value in response.headers.items() if name.lower() not in _FRAMING}
        return _import_httpx().Response(
            response.status_code, content=content, headers={**headers, **({"location": told} if where else {})})


class KeyedPathWire(GuardedWire):
    """Il filo di un trasporto che porta le credenziali nel percorso.

    ``values`` va dalle parole della documentazione ai valori, nell'ordine in cui stanno
    nell'indirizzo.
    """

    def __init__(self, gate: Gate, values: Mapping[str, str]) -> None:
        super().__init__(gate)
        self._values = dict(values)

    def http(self, *, timeout: float, verify: Any = True) -> GuardedClient:
        client = self._gate.inner.http(timeout=timeout, verify=verify)
        return GuardedClient(_KeyedClient(client, self._values), self._gate)

"""Le letture che un adattatore fa a modo suo.

:mod:`einvoice.transport._http` ripete da sé una lettura in GET, quando il servizio cade per un
momento. Una in POST non la distingue da un invio: la ripete l'adattatore, che sa che non scrive
niente.

Chi crea la fattura campo per campo ne scrive lui il file. Si legge appena emessa, e da lì un errore
non è più un invio fallito.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TypeVar

from ...errors import ProviderError, ProviderUnreachable, RateLimited
from .. import _http
from ..base import SubmissionResult

__all__ = ["read_again", "with_written_pdf"]

_T = TypeVar("_T")


async def read_again(ask: Callable[[], Awaitable[_T]]) -> _T:
    """La risposta di ``ask``, coi tentativi e le pause di una lettura in GET."""
    attempt = 0
    while True:
        try:
            return await ask()
        except (ProviderUnreachable, RateLimited) as exc:
            wait = _http._backoff(attempt) if exc.retry_after is None else exc.retry_after
            if attempt >= _http.DEFAULT_RETRIES or wait > _http._MAX_RETRY_AFTER:
                raise
        await _http._sleep(wait)
        attempt += 1


async def with_written_pdf(result: SubmissionResult, read: Callable[[str], Awaitable[bytes]], *,
                           what: str = "PDF", method: str = "written_pdf") -> SubmissionResult:
    """``result`` di una fattura emessa, col PDF che ha scritto il fornitore in ``transmitted``. Se non
    arriva la fattura resta emessa, e il messaggio dice di prenderlo dopo. ``what`` e ``method`` valgono per
    chi scrive un file di un altro tipo."""
    try:
        result.transmitted = await read(str(result.provider_id))
    except ProviderError as exc:
        result.raw = {**result.raw, f"{what.lower()}_error": str(exc)}
        result.message = f"{result.message} Il {what} non è arrivato: prenderlo con {method}."
    return result

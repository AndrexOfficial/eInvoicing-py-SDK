"""Un evento per ogni richiesta che parte, per i log e le metriche.

    def record(event):
        metrics.timing("einvoice", event.duration, tags=[event.transport, event.environment])

    TransportConfig(name="aruba", …, on_request=record)

L'evento dice metodo, host, percorso, stato, durata, tentativo e ambiente. Non
porta intestazioni, corpo, parametri né identificativi: i segmenti del percorso
che sono dati diventano ``{…}``. Lo stesso contenuto va al logger
``einvoice.transport``, livello ``INFO``.

``httpx`` scrive da sé una riga per richiesta con l'indirizzo intero, compresi
gli identificativi: ``logging.getLogger("httpx").setLevel(logging.WARNING)`` la
spegne.
"""
from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from typing import Any

__all__ = ["RequestEvent", "RequestListener", "safe_path", "logger"]

logger = logging.getLogger("einvoice.transport")
logging.getLogger("einvoice").addHandler(logging.NullHandler())

#: Un segmento che appartiene all'API: lettere, trattini, e le versioni (``v2``,
#: ``ws2.0``, ``rev2``). Tutto il resto è un dato: un numero, un UUID, un nome.
_WORD = re.compile(r"^(?:[A-Za-z][A-Za-z_-]{0,39}|[A-Za-z]{0,4}\d{1,2}\.\d{1,2}|[A-Za-z]{1,4}\d{1,2})$")


@dataclass(frozen=True)
class RequestEvent:
    """Una richiesta, senza i suoi dati."""

    transport: str
    environment: str
    #: ``GET``, ``POST``… oppure ``SMTP`` e ``IMAP`` per la PEC.
    method: str
    host: str
    #: Il percorso con gli identificativi al posto di ``{…}``, senza query.
    path: str
    #: Lo stato HTTP (o il codice SMTP). ``None`` = nessuna risposta.
    status: int | None
    #: Secondi, fino alla risposta o al guasto.
    duration: float
    #: Il numero del tentativo, da 1.
    attempt: int = 1
    #: Il tipo del guasto (``ReadTimeout``), mai il suo testo.
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


RequestListener = Callable[[RequestEvent], None]


def safe_path(path: str, data: tuple[str, ...] = ()) -> str:
    """``path`` senza query e con i dati al posto di ``{…}``.

    ``data`` sono i valori della configurazione da nascondere comunque (l'id
    dell'azienda).
    """
    clean = path.split("?", 1)[0].split("#", 1)[0]
    return "/".join(segment if not segment or (segment not in data and _WORD.match(segment))
                    else "{…}" for segment in clean.split("/"))


class _Outcome:
    """Lo stato della risposta, scritto da chi l'ha ricevuta."""

    status: int | None = None


@contextmanager
def observed(emit: Callable[[RequestEvent], None], *, transport: str, environment: str,
             method: str, host: str, path: str = "", attempt: int = 1) -> Iterator[_Outcome]:
    """Misura una richiesta e ne emette l'evento, riuscita o no."""
    outcome = _Outcome()
    started = time.monotonic()
    error: str | None = None
    try:
        yield outcome
    except BaseException as exc:
        error = type(exc).__name__
        raise
    finally:
        emit(RequestEvent(transport=transport, environment=environment, method=method.upper(),
                          host=host, path=path, status=outcome.status,
                          duration=time.monotonic() - started, attempt=attempt, error=error))


def deliver(event: RequestEvent, listener: RequestListener | None) -> None:
    """L'evento al logger e a chi ascolta. Un ascoltatore che si rompe non
    ferma un invio e non lo fa sembrare fallito."""
    logger.info("%s %s %s%s -> %s (%.3f s, tentativo %d, %s)", event.transport, event.method,
                event.host, event.path, event.status if event.status is not None else event.error,
                event.duration, event.attempt, event.environment,
                extra={"einvoice_request": event.to_dict()})
    if listener is None:
        return
    try:
        listener(event)
    except Exception:
        logger.warning("on_request ha sollevato un'eccezione: ignorata", exc_info=True)

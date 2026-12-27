"""Un avviso a chi usa il pacchetto."""
from __future__ import annotations

import sys
import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from .errors import EInvoiceWarning

__all__ = ["notice", "silent"]

_SILENT: ContextVar[bool] = ContextVar("einvoice_silent", default=False)


@contextmanager
def silent() -> Iterator[None]:
    """Nessun avviso: il pacchetto sta guardando che cosa farebbe una configurazione, e
    chi l'ha scritta non sta mandando niente."""
    token = _SILENT.set(True)
    try:
        yield
    finally:
        _SILENT.reset(token)


def notice(message: str, kind: type[EInvoiceWarning] = EInvoiceWarning) -> None:
    """Un avviso che indica la riga di chi usa il pacchetto, non una qui dentro."""
    if _SILENT.get():
        return
    frame, level = sys._getframe(1), 2
    package = __name__.partition(".")[0]
    while frame.f_back is not None and str(frame.f_globals.get("__name__")).partition(".")[0] == package:
        frame, level = frame.f_back, level + 1
    warnings.warn(message, kind, stacklevel=level)

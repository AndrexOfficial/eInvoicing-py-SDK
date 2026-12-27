"""Quando una risposta a una fattura è arrivata al fornitore.

Un sito risponde 200 a qualunque percorso, e lo fa anche una pagina di manutenzione. Preso per un sì, un rifiuto
mai partito sembrerebbe dato.
"""
from __future__ import annotations

from typing import Any

from ...errors import ProviderError

__all__ = ["require_taken"]


def require_taken(name: str, answer: dict[str, Any], mark: object) -> None:
    """``mark`` è il campo che il fornitore promette a chi risponde a una fattura.

    :raises ProviderError: manca, e non si sa se la risposta è arrivata.
    """
    if not mark:
        raise ProviderError(f"{name}: non si sa se la risposta è arrivata. Ciò che è tornato non ha la forma "
                            "documentata: guardare gli stati della fattura prima di ripeterla.", raw=answer)

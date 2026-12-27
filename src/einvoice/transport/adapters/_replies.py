"""Quando al posto del fornitore risponde chi sta in mezzo.

Un servizio fermo, o il filtro di una rete, risponde 200 con una pagina web o con niente. Presa per buona, una fattura
mai arrivata sembrerebbe inviata, e una pagina si conserverebbe al posto di un allegato.
"""
from __future__ import annotations

from typing import Any

from ...errors import ProviderError
from .._hub_inbound import document_bytes
from ..generic_hub import require_identifier

__all__ = ["file_bytes", "require_identifier"]

_PAGES = (".html", ".htm")


def file_bytes(name: str, answer: dict[str, Any], called: str) -> bytes:
    """I byte del file ``called``, che può essere di qualunque tipo, come sono arrivati.

    :raises ProviderError: al suo posto c'è una pagina web.
    """
    content = bytes(answer["_content"])
    if content.lstrip()[:1] == b"<" and document_bytes(content) is None and not called.lower().endswith(_PAGES):
        raise ProviderError(f"{name}: al posto di un file è arrivata una pagina web. Riprovare più tardi.")
    return content

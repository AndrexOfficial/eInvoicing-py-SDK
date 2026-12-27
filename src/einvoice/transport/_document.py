"""La fattura dentro il file, per chi porta solo quello.

Un prodotto che ha già scritto e conservato il documento passa a ``transmit`` i
byte e, al posto della fattura, un oggetto che risponde solo a ``validate()``.
Dove un canale ha bisogno di un dato (il numero per cercare un invio, le righe
per un'API che riceve i dati) lo rilegge da lì.
"""
from __future__ import annotations

from typing import Any

from ..errors import ValidationError
from ..formats.base import RenderedDocument
from ..models import Invoice

__all__ = ["document_in", "invoice_in"]


def invoice_in(rendered: RenderedDocument) -> Invoice:
    """La fattura scritta nel file, firmato o no.

    :raises ValidationError: il file non si legge.
    """
    from ..parsing import parse_invoice
    from ..signer import unwrap_signed_file

    try:
        _, content = unwrap_signed_file(rendered.filename, rendered.content)
    except ValueError as exc:
        raise ValidationError(f"La busta firmata del file non si apre ({exc})") from exc
    return parse_invoice(content)


def document_in(rendered: RenderedDocument, invoice: Any) -> Invoice:
    """``invoice``, se è una fattura; altrimenti quella del file."""
    return invoice if isinstance(invoice, Invoice) else invoice_in(rendered)

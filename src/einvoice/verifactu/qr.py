"""The VERI*FACTU QR code: the verification URL and how it is printed.

Source: AEAT, «Detalle de las especificaciones técnicas del código QR de la
factura y de la URL del servicio de cotejo» v0.5.0 (10/12/2025), read on
2026-12-08, which repeats arts. 20 and 21 of Orden HAC/1177/2024:

* the URL carries exactly four parameters — ``nif``, ``numserie``, ``fecha``
  (DD-MM-AAAA) and ``importe`` (dot as decimal separator, at most two
  decimals) — URL-encoded in UTF-8 (``&`` in a number becomes ``%26``);
* ISO/IEC 18004:2015, error correction level **M**, printed between 30×30 and
  40×40 mm with at least 2 mm (6 recommended) of white margin;
* above the code the text «QR tributario:», below it, for a VERI*FACTU
  system, «Factura verificable en la sede electrónica de la AEAT» or
  «VERI*FACTU», in a type no smaller than the rest of the invoice; first page
  only, at the top.

Producing the URL needs nothing; drawing the code uses ``segno`` (extra
``[verifactu]``), imported inside :func:`qr_svg` / :func:`qr_png`. A host that
already draws QR codes can take :func:`qr_url` and use its own library, as
long as it keeps level M.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any
from urllib.parse import urlencode

from ..errors import EInvoiceError, ValidationError
from .records import InvoiceRecord, amount_text

__all__ = [
    "QR_BASE_URLS", "QR_HEADER", "VERIFACTU_LEGEND", "VERIFIABLE_LEGEND",
    "qr_url", "qr_url_for", "qr_svg", "qr_png", "QR_ERROR_LEVEL", "QrUnavailable",
]


class QrUnavailable(EInvoiceError, RuntimeError):
    """Drawing the code was asked for and ``segno`` is not installed. The URL
    (:func:`qr_url`) is always available."""

#: The cotejo service for systems that issue verifiable invoices (§5.1).
QR_BASE_URLS = {
    "production": "https://www2.agenciatributaria.gob.es/wlpl/TIKE-CONT/ValidarQR",
    "test": "https://prewww2.aeat.es/wlpl/TIKE-CONT/ValidarQR",
}
#: Printed above the code, always.
QR_HEADER = "QR tributario:"
#: Printed below the code by a VERI*FACTU system (either one of the two).
VERIFACTU_LEGEND = "VERI*FACTU"
VERIFIABLE_LEGEND = "Factura verificable en la sede electrónica de la AEAT"
#: ISO/IEC 18004 error correction level the Order requires.
QR_ERROR_LEVEL = "M"


def qr_url(nif: str, number: str, issue_date: date, total: Decimal | str, *,
           production: bool = True) -> str:
    """The cotejo URL of one invoice.

    ``total`` is the record's ``ImporteTotal``. Never add the ``formato``
    parameter here: the specification forbids it in the URL printed in the QR.

    :raises ValidationError: a value outside what the specification allows.
    """
    nif = (nif or "").strip().upper()
    if len(nif) != 9:
        raise ValidationError(f"QR VERI*FACTU: NIF di {len(nif)} caratteri (ne servono 9)")
    number = (number or "").strip()
    if not 1 <= len(number) <= 60 or not all(32 <= ord(ch) <= 126 for ch in number):
        raise ValidationError(
            "QR VERI*FACTU: numserie non valido (1–60 caratteri ASCII stampabili)")
    amount = amount_text(Decimal(str(total)))
    if len(amount.lstrip("-").split(".")[0]) > 12:
        raise ValidationError(f"QR VERI*FACTU: importo {amount} oltre 12 cifre intere")
    base = QR_BASE_URLS["production" if production else "test"]
    query = urlencode({"nif": nif, "numserie": number,
                       "fecha": issue_date.strftime("%d-%m-%Y"), "importe": amount})
    return f"{base}?{query}"


def qr_url_for(record: InvoiceRecord, *, production: bool = True) -> str:
    """The cotejo URL of a registration record."""
    return qr_url(record.invoice.issuer_nif, record.invoice.number, record.invoice.issue_date,
                  record.total_amount, production=production)


def _segno() -> Any:
    try:
        import segno
    except ImportError as exc:
        raise QrUnavailable(
            "disegnare il QR richiede 'segno': pip install einvoice[verifactu] "
            "(oppure usare qr_url() con la propria libreria, livello di correzione M)"
        ) from exc
    return segno


def qr_svg(url: str, *, scale: int = 4, border: int = 4) -> str:
    """The QR code of ``url`` as SVG, error correction level M (and never
    boosted: ``boost_error=False`` keeps the level the Order fixes)."""
    code = _segno().make_qr(url, error=QR_ERROR_LEVEL.lower(), boost_error=False)
    result: str = code.svg_inline(scale=scale, border=border)
    return result


def qr_png(url: str, *, scale: int = 8, border: int = 4) -> bytes:
    """The QR code of ``url`` as PNG bytes, error correction level M."""
    import io

    code = _segno().make_qr(url, error=QR_ERROR_LEVEL.lower(), boost_error=False)
    buffer = io.BytesIO()
    code.save(buffer, kind="png", scale=scale, border=border)
    return buffer.getvalue()

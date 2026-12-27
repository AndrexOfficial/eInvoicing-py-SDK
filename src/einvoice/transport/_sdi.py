"""What every direct channel to SdI shares: the file name, and the receipts.

The PEC and SdICoop transports talk to the Sistema di Interscambio without an
intermediary in between, so the checks an intermediary would do on our behalf
happen here — before the file leaves, because SdI answers a wrong name with a
rejection (00001) that costs a round trip and, on PEC, a day.

Sources (read 08/12/2026): *Specifiche tecniche relative al Sistema di
Interscambio* versione 1.8.4, in force from 15/05/2026,
https://www.fatturapa.gov.it/export/documenti/Specifiche-tecniche-relative-al-Sistema-di-Interscambio-versione-1.8.4.pdf
— §2.2 (file names), §3.1 (channels and sizes).
"""
from __future__ import annotations

import re
from collections.abc import Iterable

from ..errors import ValidationError
from ..lifecycle import Notification
from ..notifications import SdiReceipt
from .base import (
    STATUS_ACCEPTED,
    STATUS_DELIVERED,
    STATUS_NOT_DELIVERED,
    STATUS_PENDING,
    STATUS_REJECTED,
)

#: §3.1.1: «Il messaggio con relativi allegati non deve superare la dimensione
#: di 30 megabyte». Counted on the encoded message, in decimal megabytes: the
#: stricter of the two readings, because the limit is the PEC provider's and a
#: message over it is not delivered at all.
PEC_MAX_MESSAGE_BYTES = 30 * 1000 * 1000
#: §3.1.2: «La dimensione massima del file allegato al messaggio deve essere di
#: 5 megabyte» on SdICoop (and on the web upload, §3.1.5).
SDICOOP_MAX_FILE_BYTES = 5 * 1000 * 1000

#: §2.2: country code, the transmitter's identifier, "_", a progressive of up to
#: five characters [a-zA-Z0-9], and ``.xml`` / ``.xml.p7m`` / ``.zip``.
_SDI_NAME = re.compile(
    r"^(?P<country>[A-Za-z]{2})(?P<ident>[A-Za-z0-9]{2,28})_(?P<prog>[A-Za-z0-9]{1,5})"
    r"\.(?P<ext>xml|xml\.p7m|zip)$",
    re.IGNORECASE,
)

#: The suffix SdI gives its messages: ``IT01234567890_00001_RC_001.xml``.
_RECEIPT_NAME = re.compile(r"_(RC|NS|MC|NE|DT|AT|EC|SE|MT)_[A-Za-z0-9]{1,3}\.xml$", re.IGNORECASE)


def check_sdi_filename(name: str) -> str:
    """Return ``name`` if SdI would accept it as a file name, raise otherwise.

    :raises ValidationError: with the rule that is broken. For Italy the
        identifier is 11 to 16 characters (a partita IVA or a codice fiscale);
        elsewhere 2 to 28.
    """
    found = _SDI_NAME.match(name or "")
    if not found:
        raise ValidationError(
            f"Nome file {name!r} non valido per SdI: serve "
            "<paese><identificativo>_<progressivo fino a 5 caratteri>.xml|.xml.p7m|.zip "
            "(specifiche tecniche SdI §2.2). SdI lo scarterebbe con 00001."
        )
    if found["country"].upper() == "IT" and not 11 <= len(found["ident"]) <= 16:
        raise ValidationError(
            f"Nome file {name!r} non valido per SdI: con codice paese IT "
            "l'identificativo del trasmittente ha da 11 a 16 caratteri (§2.2)."
        )
    return name


def is_receipt_filename(name: str | None) -> bool:
    """``…_RC_001.xml`` and the like: a message from SdI, not an invoice."""
    return bool(name and _RECEIPT_NAME.search(name))


def is_invoice_filename(name: str | None) -> bool:
    """An invoice file as SdI forwards it (``.xml`` or ``.xml.p7m``)."""
    return bool(name and _SDI_NAME.match(name) and not is_receipt_filename(name)
                and not name.lower().endswith(".zip"))


def status_of_receipt(receipt: SdiReceipt) -> str:
    """The normalized transport status a receipt puts the invoice in."""
    kind = receipt.kind
    if kind == "RC":
        return STATUS_DELIVERED
    if kind == "NS":
        return STATUS_REJECTED
    if kind in ("MC", "AT"):
        return STATUS_NOT_DELIVERED
    if kind == "DT":
        return STATUS_ACCEPTED
    if kind in ("NE", "EC"):
        return STATUS_ACCEPTED if receipt.positive else STATUS_REJECTED
    return STATUS_PENDING


#: How far along a receipt is. The network delivers out of order (an RC read
#: after the NE that followed it), so the answer to "where is this invoice" is
#: the furthest receipt, not the last one read.
_RANK = {"MC": 1, "RC": 2, "AT": 3, "NS": 4, "NE": 5, "DT": 5, "EC": 5}


#: «Nome file duplicato» (controlli SdI, codice 00002).
_REPEATED_NAME = "00002"
#: Le ricevute che parlano di una fattura ricevuta, non di una mandata.
_ABOUT_RECEIVED = frozenset({"MT", "SE"})


def is_repeated_name(receipt: SdiReceipt) -> bool:
    """Uno scarto che dice «questo nome l'ho già ricevuto»: riguarda il secondo
    file con quel nome, e il primo resta com'è. Gli altri codici che lo
    accompagnano (00404, la stessa fattura) parlano anche loro del secondo."""
    return receipt.kind == "NS" and any(str(error.code) == _REPEATED_NAME for error in receipt.errors)


def receipt_notification(receipt: SdiReceipt) -> Notification:
    """La notifica di una ricevuta arrivata su un canale diretto: lì un invio si
    riconosce dal nome del file, che è il suo ``provider_id``."""
    notification = receipt.to_notification()
    if receipt.kind not in _ABOUT_RECEIVED:
        notification.provider_id = notification.provider_id or receipt.filename
    return notification


def furthest_receipt(receipts: Iterable[SdiReceipt]) -> SdiReceipt | None:
    """The receipt that says the most about the invoice, or ``None``.

    Ties (two receipts of the same rank) go to the later one. A refusal of a
    repeated file name does not count: it is about the second sending.
    """
    best: SdiReceipt | None = None
    for receipt in receipts:
        rank = _RANK.get(receipt.kind, 0)
        if rank == 0 or is_repeated_name(receipt):
            continue
        if best is None:
            best = receipt
            continue
        best_rank = _RANK.get(best.kind, 0)
        try:
            later = receipt.at is not None and best.at is not None and receipt.at >= best.at
        except TypeError:  # one with a time zone, one without: no order to trust
            later = False
        if rank > best_rank or (rank == best_rank and later):
            best = receipt
    return best


__all__ = [
    "PEC_MAX_MESSAGE_BYTES",
    "SDICOOP_MAX_FILE_BYTES",
    "check_sdi_filename",
    "is_receipt_filename",
    "is_invoice_filename",
    "status_of_receipt",
    "furthest_receipt",
    "is_repeated_name",
    "receipt_notification",
]

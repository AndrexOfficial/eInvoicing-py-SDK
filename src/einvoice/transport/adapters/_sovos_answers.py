"""La risposta a una fattura francese per Sovos: un messaggio di ciclo di vita nella sua busta.

Le regole stanno sotto https://docs.sovos.com/en/e-invoicing/compliance-network-implementation-guide/france/,
lette il 2026-12-26: ``create-a-document/lifecycle-status-body``, ``lifecycles/submit-lifecycle-statuses`` e
``lifecycles/retrieving-e-invoices-lifecycle``.

* Il profilo del messaggio è quello della norma, ``urn.cpro.gouv.fr:1p0:CDV:invoice``. Due di quelle pagine lo
  scrivono coi due punti (``urn:cpro…``).
* Chi rifiuta o sospende dà anche una spiegazione: «The buyer must give a reason code and a comment».
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from functools import partial

from ..._clock import european_clock
from ...errors import ValidationError
from ...formats.base import RenderedDocument
from ..base import idempotency_key
from ._french_invoice import FrenchInvoice
from ._lifecycle import amounts_of, lifecycle_message, message_name
from ._sovos_envelope import Company, enveloped_status

__all__ = ["COLLECTED", "EXPLAINED", "SealedAnswer", "sealed_answer"]

#: Le risposte che dà una parte sola: chi compra dice di aver pagato, chi vende di aver incassato.
_PAID, COLLECTED = "211", "212"
#: Gli stati da spiegare con una nota.
EXPLAINED = frozenset({"208", "210"})
#: Un istante qualunque: con lui due messaggi uguali restano uguali, a qualunque ora partano.
_ANY_TIME = datetime(2000, 1, 1, tzinfo=UTC)


@dataclass(frozen=True)
class SealedAnswer:
    """Una risposta pronta da mandare."""

    envelope: bytes
    #: La chiave di idempotenza: la stessa per la stessa risposta, a qualunque ora parta.
    key: str
    #: Come si chiama nelle notifiche (``SenderDocumentId``).
    reference: str


def sealed_answer(invoice: FrenchInvoice, code: str, company: Company, *, reason: str, note: str,
                  amount: Decimal | None, on: date | None, system: str, at: datetime,
                  received_at: datetime | None = None) -> SealedAnswer:
    """La risposta di un'azienda a una fattura.

    :param code: lo stato, col suo codice francese.
    :raises ValidationError: questa risposta la dà l'altra parte, o alla fattura manca un dato che il messaggio
        deve portare.
    """
    giver = {_PAID: invoice.buyer, COLLECTED: invoice.seller}.get(code, invoice.recipient)
    if giver.siren != company.number:
        raise ValidationError("Sovos: questa risposta la dà l'altra parte della fattura, o l'azienda configurata non è "
                              "fra le due.")
    buys = giver is invoice.buyer
    write = partial(lifecycle_message, invoice, code, from_buyer=buys, reason=reason, note=note,
                    amounts=amounts_of(invoice, code, amount, on or european_clock(at, 1).date()))
    key = idempotency_key(RenderedDocument("CDAR", write(at=_ANY_TIME), "application/xml", "status.xml"),
                          company.country, company.number)
    reference = f"{invoice.number}-{code}-{key[:8]}"
    return SealedAnswer(enveloped_status(
        write(at=at, received_at=received_at), company, (invoice.seller if buys else invoice.buyer).address,
        name=message_name(invoice, code, at), reference=reference, system=system, at=at), key, reference)

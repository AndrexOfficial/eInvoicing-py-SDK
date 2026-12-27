"""Ciò che risponde la rete di Peppol a una fattura inviata.

Sono messaggi ``ApplicationResponse`` di UBL, e arrivano come una fattura, a volte nella stessa
coda. Ce n'è di due specie, e lo stesso codice non dice la stessa cosa:

* l'**Invoice Response** è di chi compra e cita il numero della fattura: ``AP`` è l'approvazione;
* il **Message Level Response** è di chi ha ricevuto il file per lui e cita la busta: ``AP`` vuol
  dire solo che il file ha passato i controlli.

I codici, letti il 2026-12-26: https://docs.peppol.eu/poacc/upgrade-3/codelist/UNCL4343-T111/ e
https://docs.peppol.eu/poacc/upgrade-3/codelist/UNCL4343/; i messaggi in
https://docs.peppol.eu/poacc/upgrade-3/syntax/InvoiceResponse/tree/ e …/syntax/MLR/tree/.
"""
from __future__ import annotations

import xml.etree.ElementTree as ET
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

from ..._xml import parse_untrusted
from ..base import STATUS_ACCEPTED, STATUS_DELIVERED, STATUS_REJECTED, STATUS_UNKNOWN

__all__ = ["BUYER_WORDS", "NetworkAnswer", "answer_read"]

_UBL = "urn:oasis:names:specification:ubl:schema:xsd:"
_ROOT = f"{{{_UBL}ApplicationResponse-2}}ApplicationResponse"
_CBC, _CAC = f"{{{_UBL}CommonBasicComponents-2}}", f"{{{_UBL}CommonAggregateComponents-2}}"
_FROM_BUYER = "urn:fdc:peppol.eu:poacc:trns:invoice_response:"
#: I codici di chi compra e la risposta che dicono (:data:`~einvoice.transport.inbound.RESPONSES`).
BUYER_WORDS = {"AB": "acknowledged", "IP": "in_process", "UQ": "under_query", "CA": "partly_accepted",
               "AP": "accepted", "RE": "refused", "PD": "paid"}
_NETWORK_WORDS = {"AB": "acknowledged", "AP": "acknowledged", "RE": "refused"}
#: Finché chi compra non decide la fattura resta consegnata.
_STATUSES = {"acknowledged": STATUS_DELIVERED, "in_process": STATUS_DELIVERED, "under_query": STATUS_DELIVERED,
             "partly_accepted": STATUS_ACCEPTED, "accepted": STATUS_ACCEPTED, "paid": STATUS_ACCEPTED,
             "refused": STATUS_REJECTED}


@dataclass(frozen=True)
class NetworkAnswer:
    """La risposta a una fattura inviata."""

    #: L'identificativo che ha nella coda: serve a toglierla di lì.
    provider_id: str
    #: Il numero della fattura, in una risposta di chi compra.
    number: str = ""
    #: L'identificativo della busta con cui era partita, in una risposta della rete.
    envelope_id: str = ""
    #: Una di :data:`~einvoice.transport.inbound.RESPONSES`; vuoto per un codice sconosciuto.
    response: str = ""
    #: Lo stato in cui mette la fattura: ``delivered``, ``accepted``, ``rejected``, ``unknown``.
    status: str = STATUS_UNKNOWN
    #: Il codice com'è scritto (``AP``).
    code: str = ""
    #: Il motivo, a parole.
    message: str = ""
    at: datetime | None = None
    #: Il messaggio com'è arrivato.
    content: bytes = field(default=b"", repr=False)
    #: Perché non si legge; vuoto se è andato tutto bene.
    problem: str = ""
    raw: dict[str, Any] = field(default_factory=dict, repr=False)


def answer_read(told: NetworkAnswer, content: bytes) -> NetworkAnswer:
    """``told`` con ciò che dice il messaggio, da solo o nella sua busta. Uno che non si legge
    porta ``problem``."""
    told = replace(told, content=content)
    try:
        root = parse_untrusted(content)
    except ET.ParseError:
        return replace(told, problem="Il messaggio non è un XML")
    found = root if root.tag == _ROOT else root.find(_ROOT)
    said = found.find(f"{_CAC}DocumentResponse") if found is not None else None
    if found is None or said is None:
        return replace(told, problem="Il messaggio non è la risposta a una fattura")
    from_buyer = found.findtext(f"{_CBC}CustomizationID", "").strip().startswith(_FROM_BUYER)
    code = said.findtext(f"{_CAC}Response/{_CBC}ResponseCode", "").strip()
    response = (BUYER_WORDS if from_buyer else _NETWORK_WORDS).get(code, "")
    about = said.findtext(f"{_CAC}DocumentReference/{_CBC}ID", "").strip()
    return replace(told, number=about if from_buyer else "", envelope_id="" if from_buyer else about, code=code,
                   response=response, status=_STATUSES.get(response, STATUS_UNKNOWN),
                   message="; ".join(dict.fromkeys(_reasons(said))))


def _reasons(said: ET.Element) -> Iterator[str]:
    """I testi che spiegano la risposta: quello generale, poi uno per ogni motivo."""
    response = f"{_CAC}Response/"
    for path in (f"{response}{_CBC}Description", f"{response}{_CAC}Status/{_CBC}StatusReason",
                 f"{_CAC}LineResponse/{response}{_CBC}Description"):
        yield from (element.text.strip() for element in said.iterfind(path) if element.text and element.text.strip())

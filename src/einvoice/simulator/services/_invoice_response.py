"""Una Invoice Response di Peppol, letta e controllata come fa chi la riceve.

Le regole sono quelle di https://docs.peppol.eu/poacc/upgrade-3/rules/T111/ e …/rules/T111-basic/,
lette il 2026-12-26. Il file si rilegge da capo: niente del codice di chi lo scrive.
"""
from __future__ import annotations

from collections.abc import Iterable
from xml.etree import ElementTree

from ..._xml import parse_untrusted
from ..arrivals import SimulatedArrival
from .elements import child, local_name, text

__all__ = ["read_response"]

_ROOT = "{urn:oasis:names:specification:ubl:schema:xsd:ApplicationResponse-2}ApplicationResponse"
_STATUSES = ("AB", "AP", "RE", "IP", "UQ", "CA", "PD")
_LISTS = {"OPStatusReason": ("NON", "REF", "LEG", "REC", "QUA", "DEL", "PRI", "QTY", "ITM", "PAY", "UNR", "FIN", "PPD",
                             "OTH"),
          "OPStatusAction": ("NOA", "PIN", "NIN", "CNF", "CNP", "CNA", "OTH")}
_KINDS = {"CustomizationID": "urn:fdc:peppol.eu:poacc:trns:invoice_response:3",
          "ProfileID": "urn:fdc:peppol.eu:poacc:bis:invoice_response:3"}
#: Gli elementi della radice, nell'ordine dello schema.
_ORDER = ("CustomizationID", "ProfileID", "ID", "IssueDate", "IssueTime", "Note", "SenderParty", "ReceiverParty",
          "DocumentResponse")


def read_response(content: bytes, arrived: Iterable[SimulatedArrival]) -> tuple[SimulatedArrival, dict[str, str]]:
    """A quale fattura arrivata risponde il messaggio, e che cosa dice: ``word`` è il codice, poi
    ``reason``, ``note`` e ``date``.

    :raises ValueError: una regola non è rispettata, o quella fattura non è arrivata.
    """
    try:
        root = parse_untrusted(content)
    except ElementTree.ParseError as exc:
        raise ValueError(f"il file non è un XML: {exc}") from exc
    names = [local_name(one) for one in root]
    if root.tag != _ROOT or names != [name for name in _ORDER if name in names]:
        raise ValueError("non è una ApplicationResponse con gli elementi del modello, nel loro ordine (T111)")
    for name in ("CustomizationID", "ProfileID", "ID", "IssueDate", "SenderParty", "ReceiverParty"):
        if name not in names or (name in _KINDS and text(root, name) != _KINDS[name]):
            raise ValueError(f"{name}: manca, o non è quello della transazione T111")
    for role in ("SenderParty", "ReceiverParty"):
        address = child(root, role, "EndpointID")
        if address is None or not address.get("schemeID") or not text(root, role, "PartyLegalEntity",
                                                                       "RegistrationName"):
            raise ValueError(f"{role}: serve l'indirizzo elettronico col suo schema, e il nome")
    told = _response(root)
    return _answered(root, arrived), told


def _response(root: ElementTree.Element) -> dict[str, str]:
    answer = child(root, "DocumentResponse", "Response")
    word = text(answer, "ResponseCode")
    status = child(answer, "Status")
    code = child(status, "StatusReasonCode")
    reason, listed = text(status, "StatusReasonCode"), code.get("listID", "") if code is not None else ""
    note = text(status, "StatusReason") or text(root, "Note")
    if word not in _STATUSES:
        raise ValueError(f"PEPPOL-T111-B03001: stato «{word}» sconosciuto")
    if reason and reason not in _LISTS.get(listed, ()):
        raise ValueError(f"PEPPOL-T111-B03301: il motivo «{reason}» non è nell'elenco «{listed}»")
    if word in ("CA", "UQ", "RE") and not reason:
        raise ValueError(f"PEPPOL-T111-R001: lo stato {word} vuole un motivo")
    if reason == "PPD" and (word != "PD" or not note):
        raise ValueError("PEPPOL-T111-R004 e R005: PPD va con PD e con una spiegazione")
    since = text(answer, "EffectiveDate")
    return {"word": word, **({"reason": reason} if reason else {}), **({"note": note} if note else {}),
            **({"date": since} if since else {})}


def _answered(root: ElementTree.Element, arrived: Iterable[SimulatedArrival]) -> SimulatedArrival:
    """La fattura citata, mandata da chi riceve la risposta."""
    reference = child(root, "DocumentResponse", "DocumentReference")
    number, seller = text(reference, "ID"), text(root, "ReceiverParty", "PartyLegalEntity", "RegistrationName")
    if not number or not text(reference, "DocumentTypeCode"):
        raise ValueError("DocumentReference: servono il numero e il tipo della fattura")
    for arrival in arrived:
        invoice = arrival.invoice
        if invoice is not None and (invoice.number, invoice.seller.name) == (number, seller):
            return arrival
    raise ValueError("nessuna fattura arrivata ha questo numero e questo venditore")

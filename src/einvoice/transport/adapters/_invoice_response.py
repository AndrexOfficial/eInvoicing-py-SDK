"""La risposta di chi compra a una fattura ricevuta, nella forma di Peppol.

È una Invoice Response, un ``ApplicationResponse`` di UBL che torna a chi ha mandato la fattura.
Chi risponde, a chi e su che cosa si legge nella fattura ricevuta, UBL o CII: indirizzi
elettronici, nomi, numero, data e tipo di documento.

La stessa risposta alla stessa fattura, nello stesso giorno, dà lo stesso file con lo stesso
numero, e un fornitore che riconosce le ripetizioni la riconosce. Per questo l'ora, che è
facoltativa, non c'è. Un importo non ha un posto nel messaggio: si scrive nella nota.

Le pagine, lette il 2026-12-26, sono sotto https://docs.peppol.eu/poacc/upgrade-3/:
profiles/63-invoiceresponse (§6), syntax/InvoiceResponse/tree, rules/T111, codelist/UNCL4343-T111,
codelist/OPStatusReason, codelist/OPStatusAction.
"""
from __future__ import annotations

import hashlib
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime

from ..._xml import parse_untrusted, serialize
from ...errors import ValidationError
from ...formats.base import xml_text
from ..generic_hub import GenericHubTransport
from ..inbound import RESPONSES
from ._answers import BUYER_WORDS

__all__ = ["Answer", "check_answer", "written_answer"]

_UBL = "urn:oasis:names:specification:ubl:schema:xsd:"
_UNECE = "urn:un:unece:uncefact:data:standard:"
_PREFIXES = {"": f"{_UBL}ApplicationResponse-2", "cac": f"{_UBL}CommonAggregateComponents-2",
             "cbc": f"{_UBL}CommonBasicComponents-2"}
_READ = {"cac": _PREFIXES["cac"], "cbc": _PREFIXES["cbc"], "rsm": f"{_UNECE}CrossIndustryInvoice:100",
         "ram": f"{_UNECE}ReusableAggregateBusinessInformationEntity:100", "udt": f"{_UNECE}UnqualifiedDataType:100"}
_SPECIFICATION = "urn:fdc:peppol.eu:poacc:trns:invoice_response:3"
_PROCESS = "urn:fdc:peppol.eu:poacc:bis:invoice_response:3"

_CODES = {ours: theirs for theirs, ours in BUYER_WORDS.items()}
#: PEPPOL-T111-R001: queste vogliono il codice di un motivo.
_EXPLAINED = frozenset({"under_query", "partly_accepted", "refused"})
#: Pagata in parte: R004 e R005 la vogliono con «paid» e con una spiegazione.
_PARTLY_PAID = "PPD"
#: Il codice di un motivo → il suo elenco: perché, e che cosa ci si aspetta da chi vende.
_REASONS = {
    **dict.fromkeys(("NON", "REF", "LEG", "REC", "QUA", "DEL", "PRI", "QTY", "ITM", "PAY", "UNR", "FIN", _PARTLY_PAID,
                     "OTH"), "OPStatusReason"),
    **dict.fromkeys(("NOA", "PIN", "NIN", "CNF", "CNP", "CNA"), "OPStatusAction")}


@dataclass(frozen=True)
class Answer:
    """Una Invoice Response da mandare."""

    #: Il suo numero, un UUID.
    key: str
    content: bytes
    #: A chi va: l'indirizzo elettronico di chi ha mandato la fattura (``0007:5567321707``).
    to: str


# ── leggere la fattura ─────────────────────────────────────────────────


@dataclass(frozen=True)
class _Places:
    """Dove una sintassi scrive ciò che serve."""

    number: str
    day: str
    kind: str
    seller: str
    buyer: str
    address: str
    names: tuple[str, ...]


_IN_UBL = _Places("cbc:ID", "cbc:IssueDate", "cbc:InvoiceTypeCode", "cac:AccountingSupplierParty/cac:Party",
                  "cac:AccountingCustomerParty/cac:Party", "cbc:EndpointID",
                  ("cac:PartyLegalEntity/cbc:RegistrationName", "cac:PartyName/cbc:Name"))
_HEADER, _DEAL = "rsm:ExchangedDocument", "rsm:SupplyChainTradeTransaction/ram:ApplicableHeaderTradeAgreement"
_IN_CII = _Places(f"{_HEADER}/ram:ID", f"{_HEADER}/ram:IssueDateTime/udt:DateTimeString", f"{_HEADER}/ram:TypeCode",
                  f"{_DEAL}/ram:SellerTradeParty", f"{_DEAL}/ram:BuyerTradeParty",
                  "ram:URIUniversalCommunication/ram:URIID", ("ram:Name",))
_SYNTAXES = {f"{{{_UBL}Invoice-2}}Invoice": _IN_UBL,
             f"{{{_UBL}CreditNote-2}}CreditNote": replace(_IN_UBL, kind="cbc:CreditNoteTypeCode"),
             f"{{{_READ['rsm']}}}CrossIndustryInvoice": _IN_CII}


@dataclass(frozen=True)
class _Party:
    scheme: str
    address: str
    name: str


@dataclass(frozen=True)
class _Subject:
    """La fattura a cui si risponde."""

    number: str
    day: str
    kind: str
    seller: _Party
    buyer: _Party


def _subject(content: bytes) -> _Subject:
    """:raises ValidationError: il file non è una fattura UBL o CII, o le manca qualcosa."""
    try:
        root = parse_untrusted(content)
    except ET.ParseError as exc:
        raise ValidationError("La fattura ricevuta non è un XML leggibile: non si può rispondere.") from exc
    places = _SYNTAXES.get(root.tag)
    if places is None:
        raise ValidationError("Con Peppol si risponde a una fattura in UBL o in CII, e questa è in un altro formato.")
    day = _text(root, places.day)
    found = _Subject(
        number=_text(root, places.number), kind=_text(root, places.kind),
        day=f"{day[:4]}-{day[4:6]}-{day[6:8]}" if day.isdigit() and len(day) == 8 else day[:10],
        seller=_party(root.find(places.seller, _READ), places), buyer=_party(root.find(places.buyer, _READ), places))
    missing = [name for name, value in (
        ("il numero", found.number), ("il tipo di documento", found.kind),
        ("l'indirizzo elettronico di chi vende", found.seller.scheme and found.seller.address),
        ("il nome di chi vende", found.seller.name),
        ("l'indirizzo elettronico di chi compra", found.buyer.scheme and found.buyer.address),
        ("il nome di chi compra", found.buyer.name)) if not value]
    if missing:
        raise ValidationError(f"Per rispondere con Peppol alla fattura ricevuta manca {missing[0]}.")
    return found


def _party(found: ET.Element | None, places: _Places) -> _Party:
    if found is None:
        return _Party("", "", "")
    address = found.find(places.address, _READ)
    names = (_text(found, path) for path in places.names)
    return _Party(scheme=(address.get("schemeID") or "").strip() if address is not None else "",
                  address=_text(found, places.address), name=next(filter(None, names), ""))


def _text(element: ET.Element, path: str) -> str:
    return (element.findtext(path, "", _READ) or "").strip()


# ── scrivere la risposta ───────────────────────────────────────────────


def check_answer(hub: GenericHubTransport, response: str, reason: str, note: str) -> None:
    """Ciò che si sa prima di scaricare la fattura.

    :raises ValueError: la risposta o il motivo sono sconosciuti, o manca ciò che una regola vuole.
    :raises NotSupported: fra le risposte di Peppol questa non c'è.
    """
    if response not in RESPONSES:
        raise ValueError(f"risposta {response!r} sconosciuta: {', '.join(RESPONSES)}")
    if response not in _CODES:
        raise hub._not_supported("respond", f"{RESPONSES[response]}» non c'è fra le risposte che manda: «"
                                 + "», «".join(RESPONSES[known] for known in _CODES))
    if response in _EXPLAINED and not reason:
        raise ValueError(f"{hub.name}: la risposta «{RESPONSES[response]}» vuole un motivo (reason)")
    if reason and reason not in _REASONS:
        raise ValueError(f"{hub.name}: il motivo (reason) è un codice di Peppol: {', '.join(_REASONS)}")
    if reason == _PARTLY_PAID and (response != "paid" or not note):
        raise ValueError(f"{hub.name}: il motivo {_PARTLY_PAID} va con «{RESPONSES['paid']}» e con una spiegazione "
                         "a parole (note)")


def written_answer(invoice: bytes, response: str, *, reason: str = "", note: str = "", on: date | None = None,
                   at: datetime) -> Answer:
    """La risposta a ``invoice``, il file ricevuto, dopo :func:`check_answer`. ``on`` è il giorno da
    cui vale, ``at`` adesso.

    :raises ValidationError: nella fattura manca ciò che una risposta deve dire.
    """
    subject, code, today = _subject(invoice), _CODES[response], at.astimezone(UTC).date().isoformat()
    since = on.isoformat() if on is not None else ""
    said = "\n".join(("einvoice", subject.number, subject.day, subject.kind, *_known(subject.seller),
                      *_known(subject.buyer), code, reason, note, since, today))
    key = str(uuid.UUID(bytes=hashlib.sha256(said.encode("utf-8")).digest()[:16], version=4))

    root = ET.Element("ApplicationResponse")
    for name, value in (("CustomizationID", _SPECIFICATION), ("ProfileID", _PROCESS), ("ID", key),
                        ("IssueDate", today), ("Note", "" if reason else note)):
        if value:
            _add(root, f"cbc:{name}", value)
    for name, party in (("cac:SenderParty", subject.buyer), ("cac:ReceiverParty", subject.seller)):
        element = _add(root, name)
        _add(element, "cbc:EndpointID", party.address, schemeID=party.scheme)
        _add(_add(element, "cac:PartyLegalEntity"), "cbc:RegistrationName", party.name)
    about = _add(root, "cac:DocumentResponse")
    answer = _add(about, "cac:Response")
    _add(answer, "cbc:ResponseCode", code)
    if since:
        _add(answer, "cbc:EffectiveDate", since)
    if reason:
        status = _add(answer, "cac:Status")
        _add(status, "cbc:StatusReasonCode", reason, listID=_REASONS[reason])
        if note:
            _add(status, "cbc:StatusReason", note)
    reference = _add(about, "cac:DocumentReference")
    for name, value in (("ID", subject.number), ("IssueDate", subject.day), ("DocumentTypeCode", subject.kind)):
        if value:
            _add(reference, f"cbc:{name}", value)
    return Answer(key, serialize(root, _PREFIXES), ":".join(_known(subject.seller)))


def _known(party: _Party) -> tuple[str, str]:
    return party.scheme, party.address


def _add(parent: ET.Element, name: str, value: str | None = None, **attributes: str) -> ET.Element:
    child = ET.SubElement(parent, name, attributes)
    if value is not None:
        child.text = xml_text(value)
    return child

"""La risposta a una fattura nel formato di Pagero: PUF Invoice Response 1.0.

È un ``ApplicationResponse`` UBL, da inviare come un documento. Chi compra risponde a una fattura
ricevuta (``invoice_response``); chi vende dice che una inviata è stata incassata
(``document_status``). A quale fattura si riferisce lo dice l'identificativo che ha in Pagero.

I codici sono quelli di Peppol, e in Francia quelli della riforma: ogni motivo vale per certe
risposte, e un rifiuto o una sospensione vogliono anche una spiegazione. In Turchia il numero della
risposta segue una serie dell'amministrazione, che da qui non si può assegnare.

Le pagine, lette il 2026-12-26: https://pagero.github.io/puf-invoice-response/ (§2.5, §3, §4, §5) e
https://pagero.github.io/puf-code-lists/ (PUF-016, PUF-019). L'ordine degli elementi è quello degli
esempi e degli schemi di https://github.com/pagero/puf-invoice-response.
"""
from __future__ import annotations

import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from ..._clock import european_clock
from ..._xml import serialize
from ...errors import ProviderError, ValidationError
from ...formats.base import xml_text
from .._fields import identifier, read_path
from ..inbound import RESPONSES

__all__ = ["Amount", "Subject", "answers_to", "check_answer", "subject_of", "written_response"]

_UBL = "urn:oasis:names:specification:ubl:schema:xsd:"
_PUF = "urn:pagero:ExtensionComponent:1.0"
_NAMESPACES = {"": f"{_UBL}ApplicationResponse-2", "cac": f"{_UBL}CommonAggregateComponents-2",
               "cbc": f"{_UBL}CommonBasicComponents-2", "ext": f"{_UBL}CommonExtensionComponents-2", "puf": _PUF}
_BUYER_SAYS, _SELLER_SAYS = (f"urn:pagero.com:puf:{kind}:1.0" for kind in ("invoice_response", "document_status"))
#: PUF-019, per sottotipo del documento (https://pagero.github.io/partners/apis/document-types/).
_TYPE_CODES = {"Credit": "381", "Debit": "380", "DebitNote": "383", "Corrective": "384", "Prepayment": "386"}

_COLLECTED = "collected"
#: PUF-016. In Francia «presa in carico» è IP (204), una fattura sospesa ON_HOLD (208), una
#: contestata UQ (207), un pagamento disposto PAYMENT_INITIATED (211).
_CODES = {"acknowledged": "AB", "in_process": "IP", "under_query": "UQ", "partly_accepted": "CA", "accepted": "AP",
          "refused": "RE", "paid": "PD", _COLLECTED: "PAYMENT_RECEIVED"}
_FRENCH_CODES = {**_CODES, "acknowledged": "IP", "under_query": "ON_HOLD", "disputed": "UQ",
                 "partly_accepted": "PARTIALLY_ACCEPTED", "paid": "PAYMENT_INITIATED"}
#: Le risposte che vogliono un motivo: la regola PEPPOL-T111-R001, e in Francia la tabella 13.
_EXPLAINED = frozenset({"under_query", "disputed", "partly_accepted", "refused"})
#: Tabella 14: in Francia queste vogliono anche una spiegazione a parole, come un incasso annullato.
_IN_WORDS = frozenset({"under_query", "refused"})
_REASON_LISTS = {
    **dict.fromkeys(("NON", "REF", "LEG", "REC", "QUA", "DEL", "PRI", "QTY", "ITM", "PAY", "UNR", "FIN", "PPD",
                     "OTH"), "OPStatusReason"),
    **dict.fromkeys(("NOA", "PIN", "NIN", "CNF", "CNP", "CNA"), "OPStatusAction")}
#: Tabella 13: i motivi francesi, con le risposte che li ammettono (206, 207, 208, 210).
_PART, _DISPUTE, _HOLD, _NO = "partly_accepted", "disputed", "under_query", "refused"
_FRENCH_REASONS: dict[str, tuple[str, ...]] = {
    **dict.fromkeys(("MONTANTTOTAL_ERR", "CALCUL_ERR", "NON_CONFORME", "DOUBLON", "DEST_ERR", "TRANSAC_INC",
                     "EMMET_INC", "CONTRAT_TERM", "DOUBLE_FACT", "ADR_ERR", "TX_TVA_ERR"), (_DISPUTE, _NO)),
    **dict.fromkeys(("CMD_ERR", "REF_CT_ABSENT"), (_PART, _DISPUTE, _HOLD, _NO)),
    **dict.fromkeys(("SIRET_ERR", "CODE_ROUTAGE_ERR", "REF_ERR"), (_PART, _DISPUTE, _HOLD)),
    **dict.fromkeys(("PU_ERR", "REM_ERR", "QTE_ERR", "ART_ERR", "MODPAI_ERR", "QUALITE_ERR", "LIVR_INCOMP",
                     "AUTRE"), (_PART, _DISPUTE)),
    "COORD_BANC_ERR": (_DISPUTE, _HOLD), "JUSTIF_ABS": (_HOLD,)}
#: Tabella 12: che cosa dice un importo, IVA compresa, per ogni risposta che ne porta uno.
_AMOUNTS = {_COLLECTED: "MEN", "paid": "MPA", "partly_accepted": "MAPTTC"}


@dataclass(frozen=True)
class Subject:
    """La fattura a cui si risponde, coi dati che ne dà Pagero."""

    #: L'identificativo nella Document API.
    document_id: str
    number: str
    issued_on: str
    #: Il codice del tipo di documento, vuoto se non si ricava.
    kind: str
    #: Chi l'ha mandata e chi l'ha ricevuta.
    sender: str
    receiver: str
    countries: frozenset[str]

    @property
    def french(self) -> bool:
        """Le due parti sono in Francia: valgono i codici della riforma."""
        return self.countries == {"FR"}

    @property
    def turkish(self) -> bool:
        return "TR" in self.countries


@dataclass(frozen=True)
class Amount:
    """Una parte dell'importo, IVA compresa. ``rate`` è l'aliquota, dove serve."""

    value: Decimal
    currency: str
    rate: Decimal | None = None


def subject_of(told: Mapping[str, Any]) -> Subject:
    """I dati di un documento della Document API.

    :raises ProviderError: manca l'identificativo o il numero.
    """
    key, number = identifier(told.get("id")), identifier(read_path(told, "documentInfo.documentIdentifier"))
    if key is None or number is None:
        raise ProviderError("Pagero: la risposta non dice a quale fattura rispondere.", raw=dict(told))
    parties = [f"documentInfo.{side}Party" for side in ("sender", "receiver")]
    names = [identifier(read_path(told, f"{party}.name")) or "" for party in parties]
    countries = (identifier(read_path(told, f"{party}.address.countryCode")) for party in parties)
    return Subject(document_id=key, number=number, issued_on=str(read_path(told, "documentInfo.issueDate") or "")[:10],
                   kind=_TYPE_CODES.get(str(read_path(told, "documentInfo.documentSubType")), ""),
                   sender=names[0], receiver=names[1], countries=frozenset(code.upper() for code in countries if code))


def answers_to(subject: Subject) -> Mapping[str, str]:
    """Le risposte che si possono dare a questa fattura, col loro codice."""
    return _FRENCH_CODES if subject.french else _CODES


def check_answer(response: str, reason: str) -> None:
    """Ciò che si sa prima di guardare la fattura.

    :raises ValueError: la risposta o il motivo sono sconosciuti, o il motivo manca.
    """
    if response not in RESPONSES:
        raise ValueError(f"risposta {response!r} sconosciuta: {', '.join(RESPONSES)}")
    if response in _EXPLAINED and not reason:
        raise ValueError(f"Pagero: la risposta «{RESPONSES[response]}» vuole un motivo (reason)")
    if reason and reason not in _REASON_LISTS and reason not in _FRENCH_REASONS:
        raise ValueError(f"Pagero: il motivo (reason) è un codice di Peppol, {', '.join(_REASON_LISTS)}, o della "
                         f"riforma francese: {', '.join(_FRENCH_REASONS)}")


def _check(subject: Subject, response: str, reason: str, note: str, amounts: Sequence[Amount]) -> None:
    """Motivo e spiegazione sono quelli che la risposta vuole nel paese della fattura."""
    said = RESPONSES[response]
    known: Mapping[str, Any] = _FRENCH_REASONS if subject.french else _REASON_LISTS
    if reason and reason not in known:
        where = "fra due parti francesi il motivo (reason) è un codice della riforma" if subject.french else \
            "fuori dalla Francia il motivo (reason) è un codice di Peppol"
        raise ValidationError(f"Pagero: {where}: {', '.join(known)}")
    if reason and subject.french and response not in _FRENCH_REASONS[reason]:
        raise ValidationError(f"Pagero: il motivo {reason} non va con «{said}», va con «"
                              + "», «".join(RESPONSES[one] for one in _FRENCH_REASONS[reason]) + "»")
    negative = " con un importo negativo" if any(amount.value < 0 for amount in amounts) else ""
    if subject.french and not note and (response in _IN_WORDS or negative):
        raise ValidationError(f"Pagero: in Francia la risposta «{said}»{negative} vuole anche una spiegazione a "
                              "parole (note)")


def written_response(subject: Subject, response: str, *, key: str, reason: str = "", note: str = "",
                     amounts: Sequence[Amount] = (), paid_on: date | None = None, at: datetime) -> bytes:
    """Il documento da inviare, per una risposta di :func:`answers_to`. ``key`` è il suo numero, mai
    usato prima. L'ora è quella dell'Europa centrale. Gli importi viaggiano solo in Francia: altrove
    il formato non ha un codice per dirli.

    :raises ValidationError: il motivo non va con la risposta, o manca la spiegazione.
    """
    _check(subject, response, reason, note, amounts)
    selling, now = response == _COLLECTED, european_clock(at, 1)
    root = ET.Element("ApplicationResponse")
    for name in ("cbc:CustomizationID", "cbc:ProfileID"):
        _add(root, name, _SELLER_SAYS if selling else _BUYER_SAYS)
    _add(root, "cbc:ID", key)
    _add(root, "cbc:IssueDate", now.date().isoformat())
    _add(root, "cbc:IssueTime", f"{now:%H:%M:%S}")
    said = amounts if subject.french and response in _AMOUNTS else ()
    if note and not reason and not said:
        _add(root, "cbc:Note", note)
    # Risponde chi ha ricevuto la fattura; dell'incasso avvisa chi l'ha mandata.
    parties = (subject.sender, subject.receiver) if selling else (subject.receiver, subject.sender)
    for name, party in zip(("cac:SenderParty", "cac:ReceiverParty"), parties, strict=True):
        _add(_add(_add(root, name), "cac:PartyLegalEntity"), "cbc:RegistrationName", party)
    about = _add(root, "cac:DocumentResponse")
    answer = _add(about, "cac:Response")
    matched = _add(_extension(answer, "ResponseExtension"), "puf:DocumentMatchingID")
    _add(matched, f"puf:{'sender' if selling else 'receiver'}DocumentUUID", subject.document_id)
    _add(answer, "cbc:ResponseCode", answers_to(subject)[response])
    if reason or said:
        status = _add(answer, "cac:Status")
        if said:
            _amounts(status, _AMOUNTS[response], said, paid_on)
        _explained(status, subject, reason, note)
    reference = _add(about, "cac:DocumentReference")
    _add(reference, "cbc:ID", subject.number)
    for name, value in (("cbc:IssueDate", subject.issued_on), ("cbc:DocumentTypeCode", subject.kind)):
        if value:
            _add(reference, name, value)
    return serialize(root, _NAMESPACES)


def _explained(status: ET.Element, subject: Subject, reason: str, note: str) -> None:
    """Il motivo. In Francia la spiegazione va anche nella nota dello stato, che lì è di legge."""
    if note and (subject.french or not reason):
        _add(status, "cbc:Description", note)
    if reason:
        _add(status, "cbc:StatusReasonCode", reason, listID=_REASON_LISTS.get(reason, "OPStatusReason"))
        if note:
            _add(status, "cbc:StatusReason", note)


def _amounts(status: ET.Element, kind: str, amounts: Sequence[Amount], paid_on: date | None) -> None:
    listed = _add(_extension(status, "StatusExtension"), "puf:Clarifications")
    for amount in amounts:
        one = _add(listed, "puf:Clarification")
        _add(one, "puf:TypeCode", kind)
        if paid_on is not None:
            _add(one, "puf:ValueDate", paid_on.isoformat())
        if amount.rate is not None:
            _add(one, "puf:ValuePercent", format(amount.rate.normalize(), "f"))
        _add(one, "puf:ValueAmount", f"{amount.value:.2f}")
        _add(one, "puf:ValueAmountCurrency", amount.currency)


def _extension(parent: ET.Element, name: str) -> ET.Element:
    """Uno dei contenitori che Pagero aggiunge a UBL, ancora vuoto."""
    extension = _add(_add(parent, "ext:UBLExtensions"), "ext:UBLExtension")
    _add(extension, "ext:ExtensionURI", f"{_PUF}:PageroExtension:{name}")
    return _add(_add(_add(extension, "ext:ExtensionContent"), "puf:PageroExtension"), f"puf:{name}")


def _add(parent: ET.Element, name: str, value: str | None = None, **attributes: str) -> ET.Element:
    child = ET.SubElement(parent, name, attributes)
    if value is not None:
        child.text = xml_text(value)
    return child

"""I messaggi di ciclo di vita francesi (CDAR) dalla parte della piattaforma: li scrive e li controlla.

Gli elementi sono quelli degli esempi e le regole quelle di ``BR-FR-CDV-Schematron-CDAR.sch``, in
https://github.com/fnfempe/France_RFE sotto ``FNFE_RFE_INVOICE``, letti il 2026-12-26. Si rileggono apposta
senza il codice degli adattatori: un suo errore deve farsi vedere.

Sono nostri, perché la rete simulata non li dice, i motivi dei rifiuti: sempre gli stessi due.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date, datetime
from xml.sax.saxutils import escape

from ..._clock import european_clock
from ..._xml import parse_untrusted
from ...errors import EInvoiceError
from ...models import Party
from ...parsing import parse_invoice
from ...transport.inbound import invoices_in

__all__ = ["Answer", "Traded", "Trader", "answer_in", "is_lifecycle", "message_about", "traded", "traded_if_any"]

_SPACES = {name: f"urn:un:unece:uncefact:data:standard:{long}:100" for name, long in {
    "rsm": "CrossDomainAcknowledgementAndResponse", "ram": "ReusableAggregateBusinessInformationEntity",
    "udt": "UnqualifiedDataType", "qdt": "QualifiedDataType"}.items()}
_ROOT = f"{{{_SPACES['rsm']}}}CrossDomainAcknowledgementAndResponse"
_PROFILE = "urn.cpro.gouv.fr:1p0:CDV:invoice"
#: I tipi di una fattura che chi compra emette al posto di chi vende.
_SELF_BILLED = frozenset({"389", "501", "500", "471", "473", "261", "502"})

#: Il nome di uno stato e il suo numero in UNTDID 1373.
_NAMED = {
    "200": ("Déposée", "10"), "201": ("Emise par la plateforme", "51"), "202": ("Reçue de la plateforme", "43"),
    "203": ("Mise à disposition", "48"), "204": ("Prise en charge", "45"), "205": ("Approuvée", "1"),
    "210": ("Refusée", "50"), "211": ("Paiement transmis", "47"), "212": ("Encaissée", "47"), "213": ("Rejetée", "8"),
}
#: Quelli che scrivono le piattaforme: di chi manda, e di chi riceve.
_BY_SENDING, _BY_RECEIVING = frozenset({"200", "201"}), frozenset({"202", "203", "213"})
#: Quelli che scrivono le aziende: chi riceve la fattura, chi l'ha mandata, chi compra, chi vende.
_BY_RECIPIENT, _BY_SENDER = frozenset({"204", "205", "206", "207", "208", "210"}), frozenset({"209"})
_BY_BUYER, _BY_SELLER = "211", "212"
#: I motivi che si danno qui, col nome della norma.
_REJECTED, _COPY, _REFUSED = "REJ_SEMAN", "DOUBLON", "CMD_ERR"
_REASONS = {_REJECTED: "Rejet sémantique", _COPY: "Facture en doublon (déjà émise / réçue)",
            _REFUSED: "N° de commande incorrect ou manquant"}

_ON_LINES = "PU_ERR REM_ERR QTE_ERR ART_ERR MODPAI_ERR QUALITE_ERR LIVR_INCOMP"
_ON_REFERENCES = "CMD_ERR SIRET_ERR CODE_ROUTAGE_ERR REF_CT_ABSENT REF_ERR"
_ON_THE_INVOICE = ("TX_TVA_ERR MONTANTTOTAL_ERR CALCUL_ERR NON_CONFORME DOUBLON DEST_ERR TRANSAC_INC EMMET_INC "
                   "CONTRAT_TERM DOUBLE_FACT ADR_ERR")
_ALLOWED = {
    "206": f"AUTRE {_ON_REFERENCES} {_ON_LINES}", "208": f"JUSTIF_ABS COORD_BANC_ERR {_ON_REFERENCES}",
    "207": f"AUTRE COORD_BANC_ERR DEST_INC {_ON_THE_INVOICE} {_ON_REFERENCES} {_ON_LINES}",
    "210": f"{_ON_THE_INVOICE} CMD_ERR REF_CT_ABSENT"}
_AMOUNTS = frozenset({"MEN", "MPA", "RAP", "ESC", "RAB", "REM", "MAP", "MAPTTC", "MNA", "MNATTC", "CBB", "DIV", "DVA",
                      "MAJ"})


# ── la fattura di cui si parla ─────────────────────────────────────────


@dataclass(frozen=True)
class Trader:
    """Chi vende o chi compra."""

    name: str
    siren: str
    address: str


@dataclass(frozen=True)
class Traded:
    """Una fattura come la nomina un messaggio."""

    number: str
    issued_on: date
    #: Il tipo (BT-3).
    kind: str
    seller: Trader
    buyer: Trader

    @property
    def self_billed(self) -> bool:
        return self.kind in _SELF_BILLED


def traded(content: bytes) -> Traded:
    """I dati della fattura in un file.

    :raises ValueError: non è una UBL, una CII o un PDF che ne porti una.
    """
    try:
        xml = invoices_in(content, "facture.pdf")[0][1]
        invoice, root = parse_invoice(xml), parse_untrusted(xml)
    except (EInvoiceError, ET.ParseError) as exc:
        raise ValueError("file: non è una fattura che si legga") from exc
    kind = next((one.text or "" for one in root.iter() if one.tag.rpartition("}")[2] in (
        "InvoiceTypeCode", "CreditNoteTypeCode", "TypeCode")), "")
    if not kind:
        raise ValueError("file: non è una fattura UBL o CII")
    return Traded(str(invoice.number), invoice.date, kind.strip(), _trader(invoice.seller), _trader(invoice.buyer))


def traded_if_any(content: bytes) -> Traded | None:
    """:func:`traded`, o ``None`` per un file qualunque, fatto arrivare da chi prova."""
    try:
        return traded(content)
    except ValueError:
        return None


def _trader(party: Party) -> Trader:
    """Il SIREN è il numero di registro, l'inizio dell'indirizzo francese o la coda della partita IVA."""
    address = (party.endpoint_id or "") if party.endpoint_scheme == "0225" else ""
    vat = party.normalized_vat() if party.vat_number and party.country_code == "FR" else ""
    siren = next((one for one in (party.registration_number or "", address[:9], vat[-9:])
                  if re.fullmatch(r"\d{9}", one)), "")
    return Trader(party.display_name(), siren, party.endpoint_id or f"{siren}_STATUTS")


# ── ciò che la piattaforma racconta ────────────────────────────────────


def message_about(invoice: Traded, code: str, at: datetime, *, note: str = "", copy: bool = False) -> bytes:
    """Il messaggio di uno stato. ``copy`` è il rifiuto di una fattura mandata due volte: lo scrive la
    piattaforma di chi manda, e chi riceve non ne sa niente."""
    seller, buyer = (("SE", invoice.seller), ("BY", invoice.buyer))
    sender, recipient = (buyer, seller) if invoice.self_billed else (seller, buyer)
    named, number = _NAMED[code]
    issuer = ""
    if code in _BY_SENDING or copy:
        told = [sender]
    elif code in _BY_RECEIVING:
        told = [sender, recipient]
    else:
        writer = {_BY_BUYER: buyer, _BY_SELLER: seller}.get(code, recipient)
        issuer, told = _party(*writer, reached=False), [buyer if writer is seller else seller]
    when = f"{european_clock(at, 1):%Y%m%d%H%M%S}"
    reason = {"213": _COPY if copy else _REJECTED, "210": _REFUSED}.get(code, "")
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rsm:CrossDomainAcknowledgementAndResponse {" ".join(f'xmlns:{name}="{uri}"' for name, uri in _SPACES.items())}>
<rsm:ExchangedDocumentContext>
<ram:BusinessProcessSpecifiedDocumentContextParameter><ram:ID>REGULATED</ram:ID></ram:BusinessProcessSpecifiedDocumentContextParameter>
<ram:GuidelineSpecifiedDocumentContextParameter><ram:ID>{_PROFILE}</ram:ID></ram:GuidelineSpecifiedDocumentContextParameter>
</rsm:ExchangedDocumentContext>
<rsm:ExchangedDocument>
<ram:ID>{escape(invoice.number)}_{code}_{when}</ram:ID>
<ram:Name>{escape(invoice.number)} {named}</ram:Name>
{_instant("IssueDateTime", when)}
<ram:SenderTradeParty><ram:RoleCode>WK</ram:RoleCode></ram:SenderTradeParty>
<ram:IssuerTradeParty>{issuer or "<ram:RoleCode>WK</ram:RoleCode>"}</ram:IssuerTradeParty>
{"".join(f"<ram:RecipientTradeParty>{_party(*one)}</ram:RecipientTradeParty>" for one in told)}
</rsm:ExchangedDocument>
<rsm:AcknowledgementDocument>
<ram:MultipleReferencesIndicator><udt:Indicator>false</udt:Indicator></ram:MultipleReferencesIndicator>
<ram:TypeCode>{23 if issuer else 305}</ram:TypeCode>
{_instant("IssueDateTime", when)}
<ram:ReferenceReferencedDocument>
<ram:IssuerAssignedID>{escape(invoice.number)}</ram:IssuerAssignedID>
<ram:StatusCode>{number}</ram:StatusCode>
<ram:TypeCode>{invoice.kind}</ram:TypeCode>
<ram:FormattedIssueDateTime>{_day(invoice.issued_on)}</ram:FormattedIssueDateTime>
<ram:ProcessConditionCode>{code}</ram:ProcessConditionCode>
<ram:ProcessCondition>{named}</ram:ProcessCondition>
<ram:IssuerTradeParty><ram:GlobalID schemeID="0002">{invoice.seller.siren}</ram:GlobalID></ram:IssuerTradeParty>
{_why(reason, note) if reason else ""}
</ram:ReferenceReferencedDocument>
</rsm:AcknowledgementDocument>
</rsm:CrossDomainAcknowledgementAndResponse>
""".encode()


def _instant(name: str, when: str) -> str:
    return f'<ram:{name}><udt:DateTimeString format="204">{when}</udt:DateTimeString></ram:{name}>'


def _day(day: date) -> str:
    return f'<qdt:DateTimeString format="102">{day:%Y%m%d}</qdt:DateTimeString>'


def _party(role: str, trader: Trader, reached: bool = True) -> str:
    where = ('<ram:URIUniversalCommunication><ram:URIID schemeID="0225">'
             f"{escape(trader.address)}</ram:URIID></ram:URIUniversalCommunication>") if reached else ""
    return (f'<ram:GlobalID schemeID="0002">{trader.siren}</ram:GlobalID><ram:Name>{escape(trader.name)}</ram:Name>'
            f"<ram:RoleCode>{role}</ram:RoleCode>{where}")


def _why(reason: str, note: str) -> str:
    return (f"<ram:SpecifiedDocumentStatus><ram:ReasonCode>{reason}</ram:ReasonCode>"
            f"<ram:Reason>{_REASONS[reason]}</ram:Reason><ram:SequenceNumeric>1</ram:SequenceNumeric>"
            f"<ram:IncludedNote><ram:Content>{escape(note)}</ram:Content></ram:IncludedNote>"
            "</ram:SpecifiedDocumentStatus>")


# ── ciò che l'azienda risponde ─────────────────────────────────────────


@dataclass(frozen=True)
class Answer:
    """Uno stato che l'azienda dà a una fattura."""

    code: str
    #: ``BY`` se risponde chi compra, ``SE`` se è chi vende.
    role: str
    issuer: str
    number: str
    issued_on: str
    seller: str
    #: Ciò che l'accompagna: ``reason``, ``note``, ``amount``.
    about: dict[str, str]

    def names(self, invoice: Traded) -> bool:
        """Parla di questa fattura."""
        return (self.number, self.issued_on, self.seller) == (
            invoice.number, f"{invoice.issued_on:%Y%m%d}", invoice.seller.siren)

    def comes_from(self, invoice: Traded, *, received: bool) -> bool:
        """La dà la parte giusta di questa fattura, che l'azienda ha ricevuto o mandato."""
        sells = received == invoice.self_billed
        writer = invoice.seller if sells else invoice.buyer
        return (self.role, self.issuer) == ("SE" if sells else "BY", writer.siren) and _gives(
            self.code, sells=sells, received=received)


def is_lifecycle(content: bytes) -> bool:
    """Il file è un messaggio di ciclo di vita."""
    try:
        return parse_untrusted(content).tag == _ROOT
    except (ET.ParseError, ValueError):
        return False


def answer_in(content: bytes) -> Answer:
    """Il messaggio di un'azienda, letto e controllato.

    :raises ValueError: non rispetta una regola, che è scritta nell'errore.
    """
    try:
        root = parse_untrusted(content)
    except (ET.ParseError, ValueError) as exc:
        raise ValueError("file: non è XML") from exc
    if root.tag != _ROOT:
        raise ValueError("file: non è un messaggio di ciclo di vita (CDAR)")
    told = root.find("rsm:AcknowledgementDocument", _SPACES)
    about = root.find("rsm:AcknowledgementDocument/ram:ReferenceReferencedDocument", _SPACES)
    _need(told is not None and about is not None, "BR-FR-CDV-10", "manca la fattura di cui si parla")
    assert told is not None and about is not None  # l'ha detto la riga sopra
    code, role = _text(about, "ram:ProcessConditionCode"), _header(root)
    _need(_text(told, "ram:TypeCode") == "23", "BR-FR-CDV-09", "TypeCode di chi compra o vende è 23")
    _need(code in {*_BY_RECIPIENT, *_BY_SENDER, _BY_BUYER, _BY_SELLER}, "XP Z12-012",
          f"lo stato {code} non lo scrive un'azienda")
    number, day = _text(about, "ram:IssuerAssignedID"), _text(about, "ram:FormattedIssueDateTime/qdt:DateTimeString")
    seller = _text(about, "ram:IssuerTradeParty/ram:GlobalID[@schemeID='0002']")
    _need(bool(number), "BR-FR-CDV-10", "manca il numero della fattura")
    _need(re.fullmatch(r"\d{8}", day) is not None, "BR-FR-CDV-11", "manca la data della fattura")
    _need(re.fullmatch(r"\d{9}", seller) is not None, "BR-FR-CDV-13", "manca il SIREN di chi vende")
    return Answer(code, role, _text(root, "rsm:ExchangedDocument/ram:IssuerTradeParty/ram:GlobalID"), number, day,
                  seller, _details(about, code))


def _gives(code: str, *, sells: bool, received: bool) -> bool:
    """Chi vende o compra una fattura, e l'ha ricevuta o mandata, le può dare questo stato."""
    if code in (_BY_BUYER, _BY_SELLER):
        return sells == (code == _BY_SELLER)
    return received == (code in _BY_RECIPIENT)


def _header(root: ET.Element) -> str:
    """Il ruolo di chi scrive, dopo aver controllato l'intestazione."""
    header = root.find("rsm:ExchangedDocument", _SPACES)
    context = "rsm:ExchangedDocumentContext/ram:{}SpecifiedDocumentContextParameter/ram:ID"
    _need(_text(root, context.format("Guideline")) == _PROFILE, "BR-FR-CDV-02", "il profilo è un altro")
    _need(_text(root, context.format("BusinessProcess")) == "REGULATED", "BR-FR-CDV-CL-01", "serve REGULATED")
    _need(header is not None and bool(_text(header, "ram:ID")), "BR-FR-CDV-03", "manca l'identificativo")
    assert header is not None  # l'ha detto la riga sopra
    for at in ("rsm:ExchangedDocument", "rsm:AcknowledgementDocument"):
        written = _text(root, f"{at}/ram:IssueDateTime/udt:DateTimeString[@format='204']")
        _need(re.fullmatch(r"\d{14}", written) is not None, "BR-FR-CDV-04", "manca l'istante del messaggio")
    _need(bool(_text(header, "ram:SenderTradeParty/ram:RoleCode")), "BR-FR-CDV-06", "manca il ruolo di chi manda")
    role = _text(header, "ram:IssuerTradeParty/ram:RoleCode")
    _need(role in ("BY", "SE"), "BR-FR-CDV-CL-03", "chi scrive è BY o SE")
    _need(bool(_text(header, "ram:IssuerTradeParty/ram:GlobalID")), "BR-FR-CDV-07", "manca il SIREN di chi scrive")
    others = [one for one in header.findall("ram:RecipientTradeParty", _SPACES) if _text(one, "ram:RoleCode") != "DFH"]
    _need(bool(others) and all(_text(one, "ram:URIUniversalCommunication/ram:URIID[@schemeID='0225']")
                               for one in others), "BR-FR-CDV-08", "manca l'indirizzo elettronico del destinatario")
    return role


def _details(about: ET.Element, code: str) -> dict[str, str]:
    """Il motivo, la nota e l'importo, con le regole dello stato."""
    detail = about.find("ram:SpecifiedDocumentStatus", _SPACES)
    reason = _text(detail, "ram:ReasonCode")
    _need(detail is None or bool(_text(detail, "ram:SequenceNumeric")), "BR-FR-CDV-16", "manca SequenceNumeric")
    _need(bool(reason) or code not in _ALLOWED, "BR-FR-CDV-15", f"lo stato {code} vuole un motivo")
    _need(not reason or reason in _ALLOWED.get(code, "").split(), "BR-FR-CDV-CL-09",
          f"il motivo {reason} non va con lo stato {code}")
    amounts = detail.findall("ram:SpecifiedDocumentCharacteristic", _SPACES) if detail is not None else []
    _need(all(_text(one, "ram:TypeCode") in _AMOUNTS and _text(one, "ram:ValueAmount") for one in amounts),
          "BR-FR-CDV-CL-11", "un importo non ha il tipo o il valore")
    cashed = [one for one in amounts if _text(one, "ram:TypeCode") == "MEN"]
    _need(code != "212" or (bool(cashed) and all(_text(one, "ram:ValuePercent") for one in cashed)), "BR-FR-CDV-14",
          "un incasso vuole l'importo di ogni aliquota")
    told = {"reason": reason, "note": _text(detail, "ram:IncludedNote/ram:Content"),
            "amount": " + ".join(_text(one, "ram:ValueAmount") for one in amounts)}
    return {name: value for name, value in told.items() if value}


def _need(kept: bool, rule: str, why: str) -> None:
    if not kept:
        raise ValueError(f"{rule}: {why}")


def _text(parent: ET.Element | None, path: str) -> str:
    return " ".join((parent.findtext(path, "", _SPACES) if parent is not None else "").split())

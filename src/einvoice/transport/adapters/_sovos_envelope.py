"""La busta di Sovos: un'intestazione e, dentro, il documento in Base64. Porta una fattura, o uno stato di
una fattura francese.

La forma sta sotto https://docs.sovos.com/en/e-invoicing/compliance-network-implementation-guide/,
letta il 2026-12-26: ``getting-started/create-a-document/`` (``standard-business-document-header`` e
``sovos-document``) per tutti, poi ``germany/create-a-document``, ``italy/create-a-document``,
``france/create-a-document`` con ``invoice-body`` e ``lifecycle-status-body``.

Gli elementi hanno gli stessi nomi della busta di Peppol (:mod:`._sbdh`) e dicono altro: il paese,
l'azienda, il gestionale, il formato del file. Una fattura già scritta Sovos la prende per questi tre
paesi; per gli altri vuole il suo formato.
"""
from __future__ import annotations

import base64
import re
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from ..._xml import read_root, serialize
from ...errors import ProviderConfigError, ValidationError
from ...formats.base import RenderedDocument
from ...formats.cii import RAM, RSM
from ...formats.fatturapa import FATTURAPA_NS
from ...formats.ubl import CAC, CBC, CN_NS, INV_NS
from ...models import Invoice, Party
from .._document import document_in
from ._french_invoice import BILLING_MODES, FRENCH_ADDRESS, warn_of_refusals
from ._sbdh import NAMESPACE

__all__ = ["Company", "company_of", "enveloped", "enveloped_status"]

_PREFIXES = {"sbd": NAMESPACE, "svs": "http://www.sovos.com/namespaces/sovosDocument",
             "enc": "http://www.sovos.com/namespaces/base64Document"}
_NAMES = {"cac": CAC, "cbc": CBC, "rsm": RSM, "ram": RAM}
_UBL, _UBL_CREDIT_NOTE, _CII = f"{{{INV_NS}}}Invoice", f"{{{CN_NS}}}CreditNote", f"{{{RSM}}}CrossIndustryInvoice"
_FATTURAPA = f"{{{FATTURAPA_NS}}}FatturaElettronica"
_SIGNATURE = "{http://www.w3.org/2000/09/xmldsig#}Signature"

#: Come si scrive il numero di un'azienda. Per l'Italia sono le undici cifre senza «IT», per la Francia il
#: SIREN, che sta anche in un SIRET e in una partita IVA. Per la Germania resta com'è: può essere una
#: USt-IdNr o una Steuernummer.
_NUMBERS = {"DE": re.compile(r"(\S+)"), "FR": re.compile(r"(?:FR(?:[0-9A-Z]{2})?)?(\d{9})(?:\d{5})?"),
            "IT": re.compile(r"(?:IT)?(\d{11})")}
#: Quante cifre può avere una Steuernummer, e nessun numero francese o italiano.
_GERMAN_ONLY = re.compile(r"\d{10}|\d{13}")

#: Dove una UBL e una CII dicono le regole che seguono (BT-24), il processo (BT-23) e l'indirizzo
#: elettronico di chi compra (BT-49).
_UBL_PLACES = ("cbc:CustomizationID", "cbc:ProfileID", "cac:AccountingCustomerParty/cac:Party/cbc:EndpointID")
_CONTEXT = "rsm:ExchangedDocumentContext/ram:{}SpecifiedDocumentContextParameter/ram:ID"
_CII_PLACES = (_CONTEXT.format("Guideline"), _CONTEXT.format("BusinessProcess"),
               "rsm:SupplyChainTradeTransaction/ram:ApplicableHeaderTradeAgreement/ram:BuyerTradeParty/"
               "ram:URIUniversalCommunication/ram:URIID")
_CII_CREDIT_NOTE = "381"

_EN16931 = re.compile(r"urn:cen\.eu:en16931:2017")
_EXTENDED_FR = re.compile(r".*extended-ctc-fr.*", re.IGNORECASE)
_PEPPOL = re.compile(r".*:peppol\.eu:2017:poacc:billing:3\.0")
_XRECHNUNG = re.compile(r".*:xrechnung_3\.\d.*")
#: Il nome che Sovos dà a ogni formato (``Mapping.InputSchema``), dalle regole che il documento dichiara.
_SCHEMAS = {
    "DE": ((_UBL, _PEPPOL, "ALL-PEPPOLBISUBL-3.0-INVOICE-1.0"), (_UBL, _XRECHNUNG, "DE-CIUS-UBL-INVOICE-1.0"),
           (_CII, _XRECHNUNG, "DE-CIUS-CII-INVOICE-1.0")),
    "FR": ((_UBL, _EN16931, "FR-CIUSUBL-1.0-INVOICE-1.0"), (_UBL, _EXTENDED_FR, "FR-CIUSUBLEXTENDED-1.0-INVOICE-1.0"),
           (_CII, _EN16931, "FR-CIUSCII-1.0-INVOICE-1.0"), (_CII, _EXTENDED_FR, "FR-CIUSCIIEXTENDED-1.0-INVOICE-1.0")),
}
_WANTED = {"DE": "una UBL Peppol BIS 3.0, o una XRechnung 3.0 in UBL o in CII",
           "FR": "una UBL o una CII che dichiara «urn:cen.eu:en16931:2017», o EXTENDED-CTC-FR",
           "IT": "una FatturaPA ordinaria (get_renderer('fatturapa'))"}

#: Un indirizzo elettronico francese (schema 0225).
_FRENCH_ADDRESS = re.compile(r"\d{9}(_\S+)?")
_CATEGORIES = {"FPR12": "B2B", "FPA12": "B2G"}
_FATTURAPA_RULES = ("https://www.fatturapa.gov.it/it/norme-e-regole/documentazione-fattura-elettronica/"
                    "formato-fatturapa/")
_FATTURAPA_VERSION = "1.2.3"

_PROCESS = "BusinessProcess"
#: Gli ambiti di ogni paese, nell'ordine della sua pagina.
_SCOPES = {
    "DE": "Country CompanyCode SenderDocumentId SenderSystemId ProcessType BusinessProcess BusinessCategory "
          "Mapping.InputSchema",
    "FR": "Country CompanyCode ProcessType BusinessProcess SenderDocumentId SenderSystemId BusinessCategory "
          "Mapping.InputSchema",
    "IT": "Country Mapping.OutputSchema Version MetaSchema SenderSystemId CompanyCode SenderDocumentId "
          "Mapping.TransformDocument ProcessType BusinessProcess BusinessCategory SubSchema",
}


@dataclass(frozen=True)
class Company:
    """L'azienda configurata: il paese, e il numero come lo scrive Sovos."""

    country: str
    number: str


def company_of(company_id: str | None, country: str | None = None) -> Company:
    """L'azienda, da ``company_id``. Il paese è ``country`` o, senza, le due lettere con cui il numero
    comincia. Una Steuernummer di dieci o tredici cifre si riconosce da sola.

    :raises ProviderConfigError: il paese non è fra quelli, o il numero non ha la forma del paese.
    """
    number = "".join(str(company_id or "").split()).upper()
    where = str(country or ("DE" if _GERMAN_ONLY.fullmatch(number) else number[:2])).strip().upper()
    shape = _NUMBERS.get(where)
    if shape is None:
        raise ProviderConfigError(
            "Sovos: serve il paese dell'azienda. Si scrive all'inizio di 'company_id' (DE…, FR…, IT…) o in "
            "extra['country']. Una fattura già scritta Sovos la prende solo da questi tre: agli altri paesi chiede "
            "il suo formato.")
    found = shape.fullmatch(number)
    if found is None:
        raise ProviderConfigError(f"Sovos: 'company_id' non ha la forma di un numero fiscale del paese {where}.")
    return Company(where, found[1])


def enveloped(rendered: RenderedDocument, invoice: Invoice, company: Company, *, reference: str, system: str,
              at: datetime) -> bytes:
    """Il documento nella sua busta, coi valori che il paese dell'azienda vuole.

    L'ora è quella dell'inizio del giorno: lo stesso documento mandato due volte dà lo stesso corpo, e la
    chiave di idempotenza vale.

    :param reference: come il gestionale chiama il documento (``SenderDocumentId``). Torna nelle notifiche.
    :param system: il nome del gestionale presso Sovos (``SenderSystemId``).
    :raises ValidationError: il file non è fra quelli che Sovos prende per quel paese, o gli manca ciò che
        serve a consegnarlo.
    """
    about = _DESCRIBED[company.country](read_root(rendered.content), rendered, invoice)
    return _sealed(about, rendered.content, company, reference=reference, system=system, at=at,
                   file=(reference if company.country == "FR" else "1", "invoice.xml"))


def enveloped_status(content: bytes, company: Company, receiver: str, *, name: str, reference: str, system: str,
                     at: datetime) -> bytes:
    """Lo stato di una fattura francese nella sua busta: quella di una fattura, senza il nome del formato.

    :param receiver: l'indirizzo elettronico dell'altra parte.
    :param name: l'identificativo del messaggio.
    """
    return _sealed(_About(INV_NS, "2.1", "Invoice", receiver, {"BusinessCategory": "B2B"}), content, company,
                   reference=reference, system=system, at=at, file=(name, "status.xml"))


def _sealed(about: _About, content: bytes, company: Company, *, reference: str, system: str, at: datetime,
            file: tuple[str, str]) -> bytes:
    """:param file: l'identificativo e il nome del file."""
    root = ET.Element("sbd:StandardBusinessDocument")
    header = ET.SubElement(root, "sbd:StandardBusinessDocumentHeader")
    _add(header, "sbd:HeaderVersion", "1.0")
    for side, number in (("Sender", company.number), ("Receiver", about.receiver)):
        _add(ET.SubElement(header, f"sbd:{side}"), "sbd:Identifier", number).set("Authority", company.country)
    identification = ET.SubElement(header, "sbd:DocumentIdentification")
    for name, value in (("Standard", about.standard), ("TypeVersion", about.version),
                        ("InstanceIdentifier", reference), ("Type", about.kind), ("MultipleType", "false"),
                        ("CreationDateAndTime", f"{at:%Y-%m-%d}T00:00:00Z")):
        _add(identification, f"sbd:{name}", value)
    values = {"Country": company.country, "CompanyCode": company.number, "SenderDocumentId": reference,
              "SenderSystemId": system, "ProcessType": "Outbound", _PROCESS: "Default", **about.scopes}
    business = ET.SubElement(header, "sbd:BusinessScope")
    for kind in _SCOPES[company.country].split():
        if kind in values:
            _scope(business, kind, values[kind], company.country)
    _embed(root, content, *file)
    return serialize(root, _PREFIXES)


# ── che cosa dice il file ──────────────────────────────────────────────


@dataclass(frozen=True)
class _About:
    """Ciò che l'intestazione dice del documento, oltre a chi lo manda."""

    standard: str
    version: str
    kind: str
    #: Il numero di chi compra, o il suo indirizzo.
    receiver: str
    #: Gli ambiti che dipendono dal documento.
    scopes: dict[str, str]


def _wrong_file(country: str) -> ValidationError:
    return ValidationError(f"Sovos: per il paese {country} il file deve essere {_WANTED[country]}, e questo è altro.")


def _read(root: ET.Element, country: str) -> tuple[str, str, ET.Element | None]:
    """Di una fattura UBL o CII il nome del formato presso Sovos, il processo e l'indirizzo di chi compra.

    :raises ValidationError: per quel paese Sovos non prende questo formato.
    """
    kind = _UBL if root.tag == _UBL_CREDIT_NOTE else root.tag
    rules, process, address = (root.find(place, _NAMES) for place in (_CII_PLACES if kind == _CII else _UBL_PLACES))
    schema = next((name for tag, declared, name in _SCHEMAS[country]
                   if tag == kind and declared.fullmatch(_text(rules))), None)
    if schema is None:
        raise _wrong_file(country)
    return schema, _text(process), address


def _german(root: ET.Element, rendered: RenderedDocument, invoice: Invoice) -> _About:
    schema, _process, address = _read(root, "DE")
    if address is None or not _text(address) or address.get("schemeID") == "EM":
        raise ValidationError(
            "Sovos: in Germania la consegna passa da Peppol, e nel file manca l'indirizzo elettronico di chi compra "
            "(endpoint_id ed endpoint_scheme). Quella per e-mail chiede campi di Sovos, che questo pacchetto non "
            "scrive.")
    code = _text(root.find("rsm:ExchangedDocument/ram:TypeCode", _NAMES))
    credit_note = root.tag == _UBL_CREDIT_NOTE or code == _CII_CREDIT_NOTE
    buyer = document_in(rendered, invoice).buyer
    return _About(CN_NS if credit_note else INV_NS, "2.1", "CreditNote" if credit_note else "Invoice",
                  buyer.tax_company_id() or buyer.normalized_tax_code(),
                  {"BusinessCategory": "B2B", "Mapping.InputSchema": schema})


def _french(root: ET.Element, rendered: RenderedDocument, _invoice: Invoice) -> _About:
    if root.tag == _UBL_CREDIT_NOTE:
        raise ValidationError("Sovos: per la Francia non è scritto come si dichiara una nota di credito UBL. "
                              "Mandarla in CII.")
    schema, process, address = _read(root, "FR")
    if process not in BILLING_MODES:
        raise ValidationError("Sovos: una fattura francese dice il suo «cadre de facturation» (B1, S1, M1…) al posto "
                              "del processo: ProfileID in una UBL, BT-23 in una CII. In questo file non c'è.")
    if (address is None or address.get("schemeID") != FRENCH_ADDRESS
            or _FRENCH_ADDRESS.fullmatch(_text(address)) is None):
        raise ValidationError("Sovos: nel file manca l'indirizzo elettronico francese di chi compra, con lo schema "
                              "0225: il SIREN, da solo o seguito da «_» e dal SIRET o da un suffisso.")
    warn_of_refusals("Sovos", rendered.content)
    return _About(INV_NS, "2.1", "Invoice", _text(address), {"BusinessCategory": "B2B", "Mapping.InputSchema": schema})


def _italian(root: ET.Element, rendered: RenderedDocument, invoice: Invoice) -> _About:
    if root.tag != _FATTURAPA:
        raise _wrong_file("IT")
    if root.find(f".//{_SIGNATURE}") is not None:
        raise ValidationError("Sovos: la FatturaPA la firma Sovos, e una già firmata non la prende.")
    header = "FatturaElettronicaHeader/"
    if root.find(f"{header}TerzoIntermediarioOSoggettoEmittente") is not None:
        raise ValidationError("Sovos: il blocco TerzoIntermediarioOSoggettoEmittente lo mette Sovos. Togliere "
                              "l'intermediario dalla fattura.")
    category = _CATEGORIES.get(_text(root.find(f"{header}DatiTrasmissione/FormatoTrasmissione")))
    if category is None:
        raise _wrong_file("IT")
    buyer = document_in(rendered, invoice).buyer
    return _About(_FATTURAPA_RULES, _FATTURAPA_VERSION, "FatturaPA", _italian_number(buyer), {
        "Mapping.OutputSchema": "FatturaPA", "Version": _FATTURAPA_VERSION, "MetaSchema": "",
        "Mapping.TransformDocument": "LEGAL-TO-SCI_INVOICE", "BusinessCategory": category, "SubSchema": ""})


def _italian_number(buyer: Party) -> str:
    """La partita IVA di chi compra, senza «IT», o il codice fiscale; di un cliente estero, il suo numero."""
    if buyer.country_code == "IT":
        return buyer.normalized_vat() or buyer.normalized_tax_code()
    return buyer.tax_company_id() or buyer.normalized_tax_code()


_DESCRIBED: dict[str, Callable[[ET.Element, RenderedDocument, Invoice], _About]] = {
    "DE": _german, "FR": _french, "IT": _italian}


def _text(element: ET.Element | None) -> str:
    return (element.text or "").strip() if element is not None else ""


# ── scrivere ───────────────────────────────────────────────────────────


def _scope(parent: ET.Element, kind: str, value: str, country: str) -> None:
    """Un ambito. Il valore sta in ``Identifier``; in Francia sta in ``InstanceIdentifier``, che c'è
    sempre."""
    scope = ET.SubElement(parent, "sbd:Scope")
    _add(scope, "sbd:Type", kind)
    french = country == "FR" and kind != _PROCESS
    _add(scope, "sbd:InstanceIdentifier", value if french else "")
    if kind == _PROCESS:
        _add(ET.SubElement(scope, "sbd:BusinessService"), "sbd:BusinessServiceName", value)
    elif not french:
        _add(scope, "sbd:Identifier", value)


def _embed(root: ET.Element, content: bytes, file_id: str, name: str) -> None:
    legal = ET.SubElement(ET.SubElement(root, "svs:SovosDocument"), "svs:SovosLegalDocument")
    embedded = _add(ET.SubElement(legal, "enc:Base64Document"), "enc:EmbeddedDocument",
                    base64.b64encode(content).decode("ascii"))
    embedded.attrib = {"id": file_id, "fileName": name, "mimeCode": "application/xml"}


def _add(parent: ET.Element, name: str, value: str) -> ET.Element:
    child = ET.SubElement(parent, name)
    child.text = value
    return child

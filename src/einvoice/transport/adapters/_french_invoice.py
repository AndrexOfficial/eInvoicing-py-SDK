"""Ciò che una fattura francese dice di sé: chi la manda, a chi, con quali regole.

I messaggi di ciclo di vita nominano una fattura coi suoi dati, e una piattaforma respinge quella a cui
manca ciò che la riforma chiede. Si legge dal file che viaggia: una UBL, una CII, o il PDF Factur-X che ne
porta una.

Le regole sono quelle di FNFE-MPE, versione 1.4.0.4 (``BR-FR-Flux2-Schematron-UBL.sch`` e ``-CII.sch``, in
https://github.com/fnfempe/France_RFE sotto ``FNFE_RFE_INVOICE``), lette il 2026-12-26. Qui ci sono quelle
che una fattura scritta per un altro paese non rispetta; quelle sul contenuto stanno in ``_french_rules.py``.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal, InvalidOperation

from ..._notice import notice
from ..._xml import read_root
from ...errors import ValidationError
from ...formats.base import InvoiceRenderer
from ...formats.cii import RSM
from ...formats.ubl import CN_NS, INV_NS, UblRenderer
from ...models import Invoice
from .._hub_inbound import on_day
from ..inbound import invoices_in
from ._french_rules import CII_PLACES, FRENCH_ADDRESS, NAMES, NUMBER, SIREN, UBL_PLACES, coded_notes, flaws_of, told

__all__ = ["BILLING_MODES", "FRENCH_ADDRESS", "SELF_BILLED", "FrenchInvoice", "FrenchParty", "french_invoice_in",
           "refusals", "specimen_renderer", "warn_of_refusals"]

#: Lo schema del SIREN (BT-30-1, BT-47-1).
_SIREN = "0002"
#: Il «cadre de facturation» (BT-23), la lista chiusa di BR-FR-08.
BILLING_MODES = frozenset({"B1", "S1", "M1", "B2", "S2", "M2", "S3", "B4", "S4", "M4", "S5", "S6", "B7", "S7", "B8",
                           "S8", "M8", "B9", "S9", "M9"})
#: I tipi (BT-3) di una fattura che chi compra emette al posto di chi vende (BR-FR-21).
SELF_BILLED = frozenset({"389", "501", "500", "471", "473", "261", "502"})
#: Le note che ci devono essere (BR-FR-05), e che cosa dicono.
_NOTES = {"PMT": "le spese di recupero", "PMD": "la penale per il ritardo", "AAB": "lo sconto, o che non c'è"}
#: I loro testi in una prova generale. Quelli veri sono le condizioni di chi vende.
_SPECIMEN_NOTES = {"PMT": "Indemnité forfaitaire pour frais de recouvrement : 40 euros.",
                   "PMD": "Pénalités de retard : trois fois le taux d'intérêt légal.",
                   "AAB": "Pas d'escompte pour paiement anticipé."}
#: La nota che dice di che operazione si tratta, e quella di chi sta fuori dalla riforma.
_TREATMENT, _OUT_OF_SCOPE = "BAR", "OUTOFSCOPE"
#: Una partita IVA francese.
_VAT = re.compile(r"FR[0-9A-Z]{2}\d{9}")

_UBL_ROOTS = (f"{{{INV_NS}}}Invoice", f"{{{CN_NS}}}CreditNote")
_CII_ROOT = f"{{{RSM}}}CrossIndustryInvoice"


@dataclass(frozen=True)
class FrenchParty:
    """Chi vende o chi compra."""

    name: str
    #: Il numero con cui è registrato, se è un SIREN (BT-30, BT-47).
    registered: str
    #: L'indirizzo elettronico (BT-34, BT-49) e il suo schema.
    address: str
    scheme: str
    country: str
    #: La partita IVA (BT-31, BT-48), se è francese.
    vat: str = ""

    @property
    def is_french_company(self) -> bool:
        """Un'impresa francese: ha un SIREN o una partita IVA. Un privato non li ha."""
        return self.country == "FR" and bool(self.siren or self.vat)

    @property
    def siren(self) -> str:
        """Il SIREN: quello scritto, o le nove cifre con cui comincia un indirizzo francese. Vuoto se manca."""
        found = self.registered or (self.address[:9] if self.scheme == FRENCH_ADDRESS else "")
        return found if SIREN.fullmatch(found) else ""


@dataclass(frozen=True)
class FrenchInvoice:
    """I dati di una fattura che servono a mandarla e a parlarne dopo."""

    #: ``CII``, ``UBL`` o ``Factur-X``: le parole della norma XP Z12-013.
    syntax: str
    number: str
    issued_on: date | None
    #: Il tipo di documento (BT-3).
    kind: str
    currency: str
    #: Il «cadre de facturation» (BT-23).
    mode: str
    #: Le note che hanno un codice (BT-21), col loro testo.
    notes: dict[str, str]
    seller: FrenchParty
    buyer: FrenchParty
    #: Il totale di ogni aliquota, IVA compresa, e quanto resta da pagare (BT-115).
    totals: dict[Decimal, Decimal] = field(default_factory=dict)
    payable: Decimal = Decimal(0)
    #: Che cosa non va nel suo contenuto, per le regole di ``_french_rules.py``.
    flaws: tuple[str, ...] = ()

    @property
    def self_billed(self) -> bool:
        return self.kind in SELF_BILLED

    @property
    def sender(self) -> FrenchParty:
        """Chi la manda: chi vende, o chi compra se la emette lui."""
        return self.buyer if self.self_billed else self.seller

    @property
    def recipient(self) -> FrenchParty:
        return self.seller if self.self_billed else self.buyer


def french_invoice_in(content: bytes) -> FrenchInvoice:
    """I dati della fattura in un file.

    :raises ValidationError: il file non è una UBL, una CII o un PDF che ne porti una.
    """
    in_pdf = content.startswith(b"%PDF")
    root = read_root(invoices_in(content, "facture.pdf")[0][1] if in_pdf else content)
    if root.tag in _UBL_ROOTS:
        invoice, places = _from_ubl(root), UBL_PLACES
    elif root.tag == _CII_ROOT:
        invoice, places = _from_cii(root, "Factur-X" if in_pdf else "CII"), CII_PLACES
    else:
        raise ValidationError("Una piattaforma francese prende una fattura UBL (get_renderer('ubl')), CII "
                              "(get_renderer('cii')) o un PDF Factur-X, e questo file è altro.")
    return replace(invoice, flaws=flaws_of(root, places, invoice))


def refusals(invoice: FrenchInvoice) -> list[str]:
    """Perché una piattaforma francese respinge questa fattura. Vuoto se non si vede niente, o se le regole
    non valgono: chi vende non è in Francia, o l'operazione è fuori dalla riforma."""
    if invoice.seller.country != "FR" or invoice.notes.get(_TREATMENT) == _OUT_OF_SCOPE:
        return []
    checks = (
        (NUMBER.fullmatch(invoice.number), "il numero ha più di 35 caratteri, o altri oltre a lettere, cifre e "
                                           "«+-_/» (BR-FR-01, BR-FR-02)"),
        (invoice.mode in BILLING_MODES, "manca il «cadre de facturation» (B1, S1, M1…): va in BT-23, cioè ProfileID "
                                        "in una UBL (BR-FR-08)"),
        (SIREN.fullmatch(invoice.seller.registered),
         f"manca il SIREN di chi vende: nove cifre, con lo schema {_SIREN} (BR-FR-10)"),
        (invoice.buyer.address, "manca l'indirizzo elettronico di chi compra (BR-FR-12)"),
        (invoice.seller.address, "manca l'indirizzo elettronico di chi vende (BR-FR-13)"),
        *((code in invoice.notes, f"manca la nota {code}, che dice {what} (BR-FR-05)")
          for code, what in _NOTES.items()))
    return [*(why for kept, why in checks if not kept), *invoice.flaws]


def specimen_renderer(invoice: Invoice) -> InvoiceRenderer | None:
    """Con che cosa si scrive una prova generale fra due imprese francesi: la UBL della riforma, per beni ancora
    da pagare. ``None`` se non lo sono."""
    if not invoice.seller.country_code == invoice.buyer.country_code == "FR" or not invoice.buyer.vat_number:
        return None
    return UblRenderer(customization="urn:cen.eu:en16931:2017", process="B1", notes=_SPECIMEN_NOTES)


def warn_of_refusals(name: str, content: bytes) -> None:
    """Avvisa se una fattura fra imprese francesi non è come la riforma la vuole.

    La fattura parte lo stesso: la versione delle regole che usa la piattaforma può essere un'altra. Un file che
    non è una UBL, una CII o un Factur-X non si giudica.
    """
    try:
        invoice = french_invoice_in(content)
    except ValidationError:
        return
    why = refusals(invoice) if invoice.buyer.is_french_company else []
    if why:
        notice(f"{name}: per le regole francesi (FNFE-MPE, versione 1.4.0.4) questa fattura fra imprese non è in "
               f"regola: {'; '.join(why)}. Parte lo stesso, e la piattaforma può respingerla.")


# ── leggere ────────────────────────────────────────────────────────────


def _party(parent: ET.Element | None, paths: tuple[str, str, str, str, str]) -> FrenchParty:
    if parent is None:
        return FrenchParty("", "", "", "", "")
    name, number, address, country, vat = paths
    registered = next((one.text or "" for one in parent.findall(number, NAMES) if one.get("schemeID") == _SIREN), "")
    given = parent.find(address, NAMES)
    taxed = ((one.text or "").strip() for one in parent.findall(vat, NAMES))
    return FrenchParty(told(parent, name), registered.strip(), told(parent, address),
                       given.get("schemeID", "") if given is not None else "", told(parent, country),
                       next(filter(_VAT.fullmatch, taxed), ""))


def _number(text: str) -> Decimal:
    """Un importo o un'aliquota; 0 dove manca."""
    try:
        return Decimal(text or 0)
    except InvalidOperation as exc:
        raise ValidationError("Un'aliquota o un importo della fattura non è un numero") from exc


def _totals(parts: Iterator[tuple[str, str, str]]) -> dict[Decimal, Decimal]:
    """Aliquota → imponibile e imposta insieme."""
    found: dict[Decimal, Decimal] = {}
    for rate, taxable, tax in parts:
        found[_number(rate)] = found.get(_number(rate), Decimal(0)) + _number(taxable) + _number(tax)
    return found


_UBL_PARTY = ("cac:PartyLegalEntity/cbc:RegistrationName", "cac:PartyLegalEntity/cbc:CompanyID", "cbc:EndpointID",
              "cac:PostalAddress/cac:Country/cbc:IdentificationCode", "cac:PartyTaxScheme/cbc:CompanyID")
_CII_PARTY = ("ram:Name", "ram:SpecifiedLegalOrganization/ram:ID", "ram:URIUniversalCommunication/ram:URIID",
              "ram:PostalTradeAddress/ram:CountryID", "ram:SpecifiedTaxRegistration/ram:ID")


def _from_ubl(root: ET.Element) -> FrenchInvoice:
    return FrenchInvoice(
        "UBL", told(root, "cbc:ID"), on_day(told(root, "cbc:IssueDate")),
        told(root, "cbc:InvoiceTypeCode") or told(root, "cbc:CreditNoteTypeCode"),
        told(root, "cbc:DocumentCurrencyCode"), told(root, "cbc:ProfileID"),
        dict(coded_notes(root, UBL_PLACES)),
        _party(root.find("cac:AccountingSupplierParty/cac:Party", NAMES), _UBL_PARTY),
        _party(root.find("cac:AccountingCustomerParty/cac:Party", NAMES), _UBL_PARTY),
        _totals((told(part, "cac:TaxCategory/cbc:Percent"), told(part, "cbc:TaxableAmount"),
                 told(part, "cbc:TaxAmount")) for part in root.findall("cac:TaxTotal/cac:TaxSubtotal", NAMES)),
        _number(told(root, "cac:LegalMonetaryTotal/cbc:PayableAmount")))


def _from_cii(root: ET.Element, syntax: str) -> FrenchInvoice:
    document = root.find("rsm:ExchangedDocument", NAMES)
    trade = root.find("rsm:SupplyChainTradeTransaction", NAMES)
    agreement = trade.find("ram:ApplicableHeaderTradeAgreement", NAMES) if trade is not None else None
    settled = trade.find("ram:ApplicableHeaderTradeSettlement", NAMES) if trade is not None else None
    if document is None or agreement is None or settled is None:
        raise ValidationError("La fattura CII non è completa: mancano le parti o i totali")
    return FrenchInvoice(
        syntax, told(document, "ram:ID"), on_day(told(document, "ram:IssueDateTime/udt:DateTimeString")),
        told(document, "ram:TypeCode"), told(settled, "ram:InvoiceCurrencyCode"),
        told(root, "rsm:ExchangedDocumentContext/ram:BusinessProcessSpecifiedDocumentContextParameter/ram:ID"),
        dict(coded_notes(root, CII_PLACES)),
        _party(agreement.find("ram:SellerTradeParty", NAMES), _CII_PARTY),
        _party(agreement.find("ram:BuyerTradeParty", NAMES), _CII_PARTY),
        _totals((told(part, "ram:RateApplicablePercent"), told(part, "ram:BasisAmount"),
                 told(part, "ram:CalculatedAmount")) for part in settled.findall("ram:ApplicableTradeTax", NAMES)),
        _number(told(settled, "ram:SpecifiedTradeSettlementHeaderMonetarySummation/ram:DuePayableAmount")))

"""Le regole di ogni rete, rifatte sul documento.

Per SdI le regole sono i controlli dell'Appendice 1 (:mod:`einvoice.mock.sdi`).
Per le altre reti un documento è prima di tutto un EN 16931 — UBL o CII — e
sopra quello ogni rete aggiunge le sue: Peppol BIS, XRechnung in Germania,
NLCIUS nei Paesi Bassi, la CIUS-RO in Romania.

Qui si rilegge il **file**, non il modello: i totali dichiarati, gli
identificativi scritti, gli elementi presenti. È ciò che un validatore vero
riceve, ed è lì che un modello corretto può diventare un documento rifiutato.

**Cosa copre.** Le regole di calcolo e di presenza di EN 16931 che decidono
quasi tutti i rifiuti (BR-01…BR-16, BR-CO-10…BR-CO-26, le regole per categoria
IVA), le regole Peppol che ogni access point applica, e per i profili nazionali
quelle che dipendono dai dati della fattura. **Non è uno Schematron**: le
regole sono centinaia, e un documento che passa di qui può ancora essere
rifiutato da un validatore completo. Quello che dice è il contrario: un
documento fermato qui sarebbe fermato anche là.

I codici sono quelli ufficiali dove la regola ne ha uno. Dove la regola è vera
ma il suo identificativo ufficiale non è fra quelli che il pacchetto può citare
con certezza, il codice comincia con ``MOCK-``.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from xml.etree import ElementTree as ET

from .._xml import parse_untrusted
from ..countries import (
    CIUS_RO_CUSTOMIZATION,
    NLCIUS_CUSTOMIZATION,
    PEPPOL_CUSTOMIZATION,
    XRECHNUNG_CUSTOMIZATION,
    profile_for,
)
from .model import Finding
from .workflows import Workflow

__all__ = ["EnDocument", "EnParty", "read_en16931", "check_en16931", "check_network_rules"]

_CENT = Decimal("0.01")
#: Le categorie IVA che vogliono un motivo di esenzione, col prefisso della
#: loro famiglia di regole (BR-E-10, BR-AE-10, BR-IC-10, BR-G-10, BR-O-10).
_EXEMPT_FAMILIES = {"E": "E", "AE": "AE", "K": "IC", "G": "G", "O": "O"}
_XRECHNUNG_TYPES = frozenset({"326", "380", "384", "389", "381", "875", "876", "877"})
_PEPPOL_PROCESS = re.compile(r"urn:fdc:peppol\.eu:2017:poacc:billing:\d{2}:1\.0")
_RO_COUNTY = re.compile(r"RO-[A-Z]{1,2}")
_RO_SECTOR = re.compile(r"SECTOR[1-6]")


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child(el: ET.Element | None, name: str) -> ET.Element | None:
    if el is None:
        return None
    return next((c for c in el if _local(c.tag) == name), None)


def _find(el: ET.Element | None, path: str) -> ET.Element | None:
    for name in path.split("/"):
        el = _child(el, name)
        if el is None:
            return None
    return el


def _findall(el: ET.Element | None, path: str) -> list[ET.Element]:
    *parents, last = path.split("/")
    for name in parents:
        el = _child(el, name)
    if el is None:
        return []
    return [c for c in el if _local(c.tag) == last]


def _text(el: ET.Element | None, path: str) -> str | None:
    found = _find(el, path)
    if found is None or found.text is None:
        return None
    return found.text.strip() or None


def _dec(value: str | None) -> Decimal | None:
    if value is None:
        return None
    try:
        return Decimal(value)
    except InvalidOperation:
        return None


def _q2(value: Decimal) -> Decimal:
    return value.quantize(_CENT, rounding=ROUND_HALF_UP)


@dataclass
class EnParty:
    name: str | None = None
    endpoint: str | None = None
    endpoint_scheme: str | None = None
    street: str | None = None
    city: str | None = None
    postcode: str | None = None
    subdivision: str | None = None
    country: str | None = None
    vat_id: str | None = None
    legal_id: str | None = None
    legal_id_scheme: str | None = None
    has_address: bool = False
    contact_name: str | None = None
    contact_phone: str | None = None
    contact_email: str | None = None


@dataclass
class EnLine:
    line_id: str | None
    quantity: Decimal | None
    net: Decimal | None
    price: Decimal | None
    base_quantity: Decimal | None
    name: str | None
    category: str | None
    percent: Decimal | None
    allowances: Decimal = Decimal("0")
    charges: Decimal = Decimal("0")


@dataclass
class EnDocument:
    """Ciò che un documento EN 16931 dichiara, letto dal file."""

    syntax: str
    credit_note: bool = False
    customization: str | None = None
    profile: str | None = None
    number: str | None = None
    issue_date: str | None = None
    type_code: str | None = None
    currency: str | None = None
    buyer_reference: str | None = None
    order_reference: str | None = None
    due_date: str | None = None
    payment_terms: str | None = None
    payment_means: str | None = None
    seller: EnParty = field(default_factory=EnParty)
    buyer: EnParty = field(default_factory=EnParty)
    lines: list[EnLine] = field(default_factory=list)
    #: ``(è una maggiorazione, importo, categoria, percentuale)``
    allowances: list[tuple[bool, Decimal, str | None, Decimal | None]] = field(default_factory=list)
    #: ``(imponibile, imposta, categoria, percentuale, motivo di esenzione)``
    breakdown: list[tuple[Decimal | None, Decimal | None, str | None, Decimal | None,
                          str | None]] = field(default_factory=list)
    tax_total: Decimal | None = None
    line_total: Decimal | None = None
    allowance_total: Decimal | None = None
    charge_total: Decimal | None = None
    tax_exclusive: Decimal | None = None
    tax_inclusive: Decimal | None = None
    prepaid: Decimal | None = None
    rounding: Decimal | None = None
    payable: Decimal | None = None


# ── lettura ───────────────────────────────────────────────────────────────


def _ubl_party(el: ET.Element | None) -> EnParty:
    party = EnParty()
    if el is None:
        return party
    endpoint = _child(el, "EndpointID")
    if endpoint is not None:
        party.endpoint = (endpoint.text or "").strip() or None
        party.endpoint_scheme = endpoint.get("schemeID")
    address = _child(el, "PostalAddress")
    party.has_address = address is not None
    party.street = _text(address, "StreetName")
    party.city = _text(address, "CityName")
    party.postcode = _text(address, "PostalZone")
    party.subdivision = _text(address, "CountrySubentity")
    party.country = _text(address, "Country/IdentificationCode")
    for scheme in _findall(el, "PartyTaxScheme"):
        if (_text(scheme, "TaxScheme/ID") or "VAT") in ("VAT", "GST", "STT"):
            party.vat_id = party.vat_id or _text(scheme, "CompanyID")
    legal = _child(el, "PartyLegalEntity")
    party.name = _text(legal, "RegistrationName") or _text(el, "PartyName/Name")
    company = _child(legal, "CompanyID")
    if company is not None and (company.text or "").strip():
        party.legal_id = (company.text or "").strip()
        party.legal_id_scheme = company.get("schemeID")
    contact = _child(el, "Contact")
    party.contact_name = _text(contact, "Name")
    party.contact_phone = _text(contact, "Telephone")
    party.contact_email = _text(contact, "ElectronicMail")
    return party


def _read_ubl(root: ET.Element) -> EnDocument:
    credit = _local(root.tag) == "CreditNote"
    doc = EnDocument(syntax="ubl", credit_note=credit)
    doc.customization = _text(root, "CustomizationID")
    doc.profile = _text(root, "ProfileID")
    doc.number = _text(root, "ID")
    doc.issue_date = _text(root, "IssueDate")
    doc.type_code = _text(root, "CreditNoteTypeCode" if credit else "InvoiceTypeCode")
    doc.currency = _text(root, "DocumentCurrencyCode")
    doc.buyer_reference = _text(root, "BuyerReference")
    doc.order_reference = _text(root, "OrderReference/ID")
    doc.due_date = _text(root, "DueDate") or _text(root, "PaymentMeans/PaymentDueDate")
    doc.payment_terms = _text(root, "PaymentTerms/Note")
    doc.payment_means = _text(root, "PaymentMeans/PaymentMeansCode")
    doc.seller = _ubl_party(_find(root, "AccountingSupplierParty/Party"))
    doc.buyer = _ubl_party(_find(root, "AccountingCustomerParty/Party"))

    for ac in _findall(root, "AllowanceCharge"):
        amount = _dec(_text(ac, "Amount"))
        if amount is not None:
            doc.allowances.append((
                _text(ac, "ChargeIndicator") == "true", amount,
                _text(ac, "TaxCategory/ID"), _dec(_text(ac, "TaxCategory/Percent"))))
    # Il TaxTotal nella valuta del documento è il primo; un secondo, se c'è,
    # è l'imposta nella valuta di contabilità e non ha ripartizione.
    totals = _findall(root, "TaxTotal")
    if totals:
        doc.tax_total = _dec(_text(totals[0], "TaxAmount"))
        for sub in _findall(totals[0], "TaxSubtotal"):
            doc.breakdown.append((
                _dec(_text(sub, "TaxableAmount")), _dec(_text(sub, "TaxAmount")),
                _text(sub, "TaxCategory/ID"), _dec(_text(sub, "TaxCategory/Percent")),
                _text(sub, "TaxCategory/TaxExemptionReason")
                or _text(sub, "TaxCategory/TaxExemptionReasonCode")))
    money = _child(root, "LegalMonetaryTotal")
    doc.line_total = _dec(_text(money, "LineExtensionAmount"))
    doc.allowance_total = _dec(_text(money, "AllowanceTotalAmount"))
    doc.charge_total = _dec(_text(money, "ChargeTotalAmount"))
    doc.tax_exclusive = _dec(_text(money, "TaxExclusiveAmount"))
    doc.tax_inclusive = _dec(_text(money, "TaxInclusiveAmount"))
    doc.prepaid = _dec(_text(money, "PrepaidAmount"))
    doc.rounding = _dec(_text(money, "PayableRoundingAmount"))
    doc.payable = _dec(_text(money, "PayableAmount"))

    for line in _findall(root, "CreditNoteLine" if credit else "InvoiceLine"):
        entry = EnLine(
            line_id=_text(line, "ID"),
            quantity=_dec(_text(line, "CreditedQuantity" if credit else "InvoicedQuantity")),
            net=_dec(_text(line, "LineExtensionAmount")),
            price=_dec(_text(line, "Price/PriceAmount")),
            base_quantity=_dec(_text(line, "Price/BaseQuantity")),
            name=_text(line, "Item/Name"),
            category=_text(line, "Item/ClassifiedTaxCategory/ID"),
            percent=_dec(_text(line, "Item/ClassifiedTaxCategory/Percent")),
        )
        for ac in _findall(line, "AllowanceCharge"):
            amount = _dec(_text(ac, "Amount")) or Decimal("0")
            if _text(ac, "ChargeIndicator") == "true":
                entry.charges += amount
            else:
                entry.allowances += amount
        doc.lines.append(entry)
    return doc


def _cii_party(el: ET.Element | None) -> EnParty:
    party = EnParty()
    if el is None:
        return party
    party.name = _text(el, "Name")
    address = _child(el, "PostalTradeAddress")
    party.has_address = address is not None
    party.street = _text(address, "LineOne")
    party.city = _text(address, "CityName")
    party.postcode = _text(address, "PostcodeCode")
    party.subdivision = _text(address, "CountrySubDivisionName")
    party.country = _text(address, "CountryID")
    uri = _find(el, "URIUniversalCommunication/URIID")
    if uri is not None:
        party.endpoint = (uri.text or "").strip() or None
        party.endpoint_scheme = uri.get("schemeID")
    for registration in _findall(el, "SpecifiedTaxRegistration"):
        ident = _child(registration, "ID")
        if ident is not None and ident.get("schemeID") == "VA":
            party.vat_id = (ident.text or "").strip() or None
    legal = _find(el, "SpecifiedLegalOrganization/ID")
    if legal is not None and (legal.text or "").strip():
        party.legal_id = (legal.text or "").strip()
        party.legal_id_scheme = legal.get("schemeID")
    contact = _child(el, "DefinedTradeContact")
    party.contact_name = _text(contact, "PersonName") or _text(contact, "DepartmentName")
    party.contact_phone = _text(contact, "TelephoneUniversalCommunication/CompleteNumber")
    party.contact_email = _text(contact, "EmailURIUniversalCommunication/URIID")
    return party


def _read_cii(root: ET.Element) -> EnDocument:
    doc = EnDocument(syntax="cii")
    doc.customization = _text(
        root, "ExchangedDocumentContext/GuidelineSpecifiedDocumentContextParameter/ID")
    doc.profile = _text(
        root, "ExchangedDocumentContext/BusinessProcessSpecifiedDocumentContextParameter/ID")
    doc.number = _text(root, "ExchangedDocument/ID")
    doc.type_code = _text(root, "ExchangedDocument/TypeCode")
    doc.credit_note = doc.type_code == "381"
    doc.issue_date = _text(root, "ExchangedDocument/IssueDateTime/DateTimeString")
    trade = _child(root, "SupplyChainTradeTransaction")
    agreement = _child(trade, "ApplicableHeaderTradeAgreement")
    settlement = _child(trade, "ApplicableHeaderTradeSettlement")
    doc.buyer_reference = _text(agreement, "BuyerReference")
    doc.order_reference = _text(agreement, "BuyerOrderReferencedDocument/IssuerAssignedID")
    doc.seller = _cii_party(_child(agreement, "SellerTradeParty"))
    doc.buyer = _cii_party(_child(agreement, "BuyerTradeParty"))
    doc.currency = _text(settlement, "InvoiceCurrencyCode")
    doc.payment_means = _text(settlement, "SpecifiedTradeSettlementPaymentMeans/TypeCode")
    doc.due_date = _text(settlement, "SpecifiedTradePaymentTerms/DueDateDateTime/DateTimeString")
    doc.payment_terms = _text(settlement, "SpecifiedTradePaymentTerms/Description")

    for ac in _findall(settlement, "SpecifiedTradeAllowanceCharge"):
        amount = _dec(_text(ac, "ActualAmount"))
        if amount is not None:
            doc.allowances.append((
                _text(ac, "ChargeIndicator/Indicator") == "true", amount,
                _text(ac, "CategoryTradeTax/CategoryCode"),
                _dec(_text(ac, "CategoryTradeTax/RateApplicablePercent"))))
    for tax in _findall(settlement, "ApplicableTradeTax"):
        doc.breakdown.append((
            _dec(_text(tax, "BasisAmount")), _dec(_text(tax, "CalculatedAmount")),
            _text(tax, "CategoryCode"), _dec(_text(tax, "RateApplicablePercent")),
            _text(tax, "ExemptionReason") or _text(tax, "ExemptionReasonCode")))
    money = _child(settlement, "SpecifiedTradeSettlementHeaderMonetarySummation")
    doc.line_total = _dec(_text(money, "LineTotalAmount"))
    doc.allowance_total = _dec(_text(money, "AllowanceTotalAmount"))
    doc.charge_total = _dec(_text(money, "ChargeTotalAmount"))
    doc.tax_exclusive = _dec(_text(money, "TaxBasisTotalAmount"))
    doc.tax_total = _dec(_text(money, "TaxTotalAmount"))
    doc.tax_inclusive = _dec(_text(money, "GrandTotalAmount"))
    doc.prepaid = _dec(_text(money, "TotalPrepaidAmount"))
    doc.rounding = _dec(_text(money, "RoundingAmount"))
    doc.payable = _dec(_text(money, "DuePayableAmount"))

    for item in _findall(trade, "IncludedSupplyChainTradeLineItem"):
        line_settlement = _child(item, "SpecifiedLineTradeSettlement")
        entry = EnLine(
            line_id=_text(item, "AssociatedDocumentLineDocument/LineID"),
            quantity=_dec(_text(item, "SpecifiedLineTradeDelivery/BilledQuantity")),
            net=_dec(_text(
                line_settlement, "SpecifiedTradeSettlementLineMonetarySummation/LineTotalAmount")),
            price=_dec(_text(
                item, "SpecifiedLineTradeAgreement/NetPriceProductTradePrice/ChargeAmount")),
            base_quantity=_dec(_text(
                item, "SpecifiedLineTradeAgreement/NetPriceProductTradePrice/BasisQuantity")),
            name=_text(item, "SpecifiedTradeProduct/Name"),
            category=_text(line_settlement, "ApplicableTradeTax/CategoryCode"),
            percent=_dec(_text(line_settlement, "ApplicableTradeTax/RateApplicablePercent")),
        )
        for ac in _findall(line_settlement, "SpecifiedTradeAllowanceCharge"):
            amount = _dec(_text(ac, "ActualAmount")) or Decimal("0")
            if _text(ac, "ChargeIndicator/Indicator") == "true":
                entry.charges += amount
            else:
                entry.allowances += amount
        doc.lines.append(entry)
    return doc


def read_en16931(content: bytes) -> EnDocument | None:
    """Il documento come lo legge un validatore, o ``None`` se non è UBL né CII."""
    try:
        root = parse_untrusted(content)
    except ET.ParseError:
        return None
    name = _local(root.tag)
    if name in ("Invoice", "CreditNote"):
        return _read_ubl(root)
    if name == "CrossIndustryInvoice":
        return _read_cii(root)
    return None


# ── le regole ─────────────────────────────────────────────────────────────


class _Rules:
    def __init__(self, rule_set: str) -> None:
        self.rule_set = rule_set
        self.findings: list[Finding] = []

    def add(self, code: str, message: str, *, location: str | None = None,
            hint: str = "", severity: str = "error", rule_set: str | None = None) -> None:
        self.findings.append(Finding(code=code, message=message, hint=hint,
                                     rule_set=rule_set or self.rule_set,
                                     severity=severity, location=location))

    def require(self, value: object, code: str, message: str, *,
                location: str | None = None, hint: str = "") -> None:
        if value in (None, "", []):
            self.add(code, message, location=location, hint=hint)


def check_en16931(doc: EnDocument) -> list[Finding]:
    """Le regole di EN 16931 che decidono la maggior parte dei rifiuti."""
    r = _Rules("en16931")
    r.require(doc.customization, "BR-01", "Manca l'identificativo della specifica (BT-24)")
    r.require(doc.number, "BR-02", "Manca il numero della fattura (BT-1)")
    r.require(doc.issue_date, "BR-03", "Manca la data di emissione (BT-2)")
    r.require(doc.type_code, "BR-04", "Manca il codice del tipo di documento (BT-3)")
    r.require(doc.currency, "BR-05", "Manca la valuta del documento (BT-5)")
    r.require(doc.seller.name, "BR-06", "Manca il nome del venditore (BT-27)")
    r.require(doc.buyer.name, "BR-07", "Manca il nome dell'acquirente (BT-44)")
    if not doc.seller.has_address:
        r.add("BR-08", "Manca l'indirizzo del venditore (BG-5)")
    r.require(doc.seller.country, "BR-09", "Manca il paese del venditore (BT-40)")
    if not doc.buyer.has_address:
        r.add("BR-10", "Manca l'indirizzo dell'acquirente (BG-8)")
    r.require(doc.buyer.country, "BR-11", "Manca il paese dell'acquirente (BT-55)")
    r.require(doc.line_total, "BR-12", "Manca la somma dei netti di riga (BT-106)")
    r.require(doc.tax_exclusive, "BR-13", "Manca il totale senza IVA (BT-109)")
    r.require(doc.tax_inclusive, "BR-14", "Manca il totale con IVA (BT-112)")
    r.require(doc.payable, "BR-15", "Manca l'importo da pagare (BT-115)")
    if not doc.lines:
        r.add("BR-16", "Il documento non ha righe (BG-25)")
    if not (doc.seller.vat_id or doc.seller.legal_id):
        r.add("BR-CO-26", "Il venditore non ha né un identificativo IVA né un "
                          "identificativo legale (BT-29, BT-30, BT-31)")

    net_sum = Decimal("0")
    by_category: dict[tuple[str, str], Decimal] = {}
    for line in doc.lines:
        where = f"riga {line.line_id or '?'}"
        r.require(line.line_id, "BR-21", "Riga senza identificativo (BT-126)", location=where)
        r.require(line.quantity, "BR-22", "Riga senza quantità (BT-129)", location=where)
        r.require(line.net, "BR-24", "Riga senza importo netto (BT-131)", location=where)
        r.require(line.name, "BR-25", "Riga senza nome dell'articolo (BT-153)", location=where)
        r.require(line.price, "BR-26", "Riga senza prezzo netto (BT-146)", location=where)
        if line.price is not None and line.price < 0:
            r.add("BR-27", "Il prezzo netto dell'articolo non può essere negativo (BT-146)",
                  location=where)
        r.require(line.category, "BR-CO-04",
                  "Riga senza categoria IVA (BT-151)", location=where)
        if line.net is None:
            continue
        net_sum += line.net
        rate = line.percent if line.percent is not None else Decimal("0")
        key = (line.category or "", f"{rate:.2f}")
        by_category[key] = by_category.get(key, Decimal("0")) + line.net
        if line.category == "S" and rate <= 0:
            r.add("BR-S-05", "Una riga in categoria S deve avere un'aliquota maggiore di zero",
                  location=where)
        if line.category in ("Z", "E", "AE", "K", "G") and rate != 0:
            family = _EXEMPT_FAMILIES.get(line.category, "Z")
            r.add(f"BR-{family}-05", f"Una riga in categoria {line.category} deve avere "
                                     "aliquota zero", location=where)

    allowance_sum = sum((a for charge, a, _c, _p in doc.allowances if not charge), Decimal("0"))
    charge_sum = sum((a for charge, a, _c, _p in doc.allowances if charge), Decimal("0"))
    for charge, amount, category, percent in doc.allowances:
        rate = percent if percent is not None else Decimal("0")
        key = (category or "", f"{rate:.2f}")
        by_category[key] = by_category.get(key, Decimal("0")) + (amount if charge else -amount)

    def differs(a: Decimal | None, b: Decimal | None) -> bool:
        return a is not None and b is not None and _q2(a) != _q2(b)

    if differs(doc.line_total, net_sum):
        r.add("BR-CO-10", f"La somma dei netti di riga è {net_sum:.2f}, il documento "
                          f"dichiara {doc.line_total}")
    if differs(doc.allowance_total or Decimal("0"), allowance_sum):
        r.add("BR-CO-11", f"Gli sconti di documento sommano {allowance_sum:.2f}, il "
                          f"documento dichiara {doc.allowance_total or 0}")
    if differs(doc.charge_total or Decimal("0"), charge_sum):
        r.add("BR-CO-12", f"Le maggiorazioni di documento sommano {charge_sum:.2f}, il "
                          f"documento dichiara {doc.charge_total or 0}")
    if doc.line_total is not None and doc.tax_exclusive is not None:
        expected = doc.line_total - (doc.allowance_total or 0) + (doc.charge_total or 0)
        if differs(doc.tax_exclusive, expected):
            r.add("BR-CO-13", f"Il totale senza IVA dovrebbe essere {expected:.2f}, il "
                              f"documento dichiara {doc.tax_exclusive}")
    breakdown_tax = sum((tax for _b, tax, _c, _p, _r in doc.breakdown if tax is not None),
                        Decimal("0"))
    if not doc.breakdown:
        r.add("BR-CO-18", "Il documento non ha una ripartizione IVA (BG-23)")
    elif differs(doc.tax_total, breakdown_tax):
        r.add("BR-CO-14", f"L'imposta delle categorie somma {breakdown_tax:.2f}, il "
                          f"documento dichiara {doc.tax_total}")
    if doc.tax_exclusive is not None and doc.tax_inclusive is not None:
        expected = doc.tax_exclusive + (doc.tax_total or Decimal("0"))
        if differs(doc.tax_inclusive, expected):
            r.add("BR-CO-15", f"Il totale con IVA dovrebbe essere {expected:.2f}, il "
                              f"documento dichiara {doc.tax_inclusive}")
    if doc.tax_inclusive is not None and doc.payable is not None:
        expected = doc.tax_inclusive - (doc.prepaid or 0) + (doc.rounding or 0)
        if differs(doc.payable, expected):
            r.add("BR-CO-16", f"L'importo da pagare dovrebbe essere {expected:.2f}, il "
                              f"documento dichiara {doc.payable}")
    if doc.payable is not None and doc.payable > 0 and not (doc.due_date or doc.payment_terms):
        r.add("BR-CO-25", "Con un importo da pagare positivo serve la data di scadenza "
                          "(BT-9) o le condizioni di pagamento (BT-20)")

    for taxable, tax, category, percent, reason in doc.breakdown:
        rate = percent if percent is not None else Decimal("0")
        where = f"categoria {category or '?'} {rate:.2f}%"
        if taxable is None or tax is None:
            r.add("BR-45", "Ripartizione IVA senza imponibile o senza imposta", location=where)
            continue
        if _q2(taxable * rate / Decimal("100")) != _q2(tax):
            r.add("BR-CO-17", f"L'imposta dovrebbe essere "
                              f"{_q2(taxable * rate / Decimal('100'))}, il documento dichiara {tax}",
                  location=where)
        from_lines = by_category.get((category or "", f"{rate:.2f}"))
        if from_lines is not None and _q2(from_lines) != _q2(taxable):
            family = _EXEMPT_FAMILIES.get(category or "", category or "S")
            r.add(f"BR-{family}-08", f"L'imponibile della categoria dovrebbe essere "
                                     f"{from_lines:.2f}, il documento dichiara {taxable}",
                  location=where)
        if category in _EXEMPT_FAMILIES and not reason:
            r.add(f"BR-{_EXEMPT_FAMILIES[category]}-10",
                  f"La categoria {category} vuole un motivo di esenzione (BT-120 o BT-121)",
                  location=where)
        if category in ("S", "Z") and reason:
            r.add(f"BR-{category}-10", f"La categoria {category} non ammette un motivo "
                                       "di esenzione", location=where)
        if category == "K" and not (doc.seller.vat_id and doc.buyer.vat_id):
            r.add("BR-IC-02", "Una cessione intracomunitaria vuole l'identificativo IVA "
                              "di venditore e acquirente", location=where)
        if category == "AE" and not (doc.buyer.vat_id or doc.buyer.legal_id):
            r.add("BR-AE-02", "L'inversione contabile vuole l'identificativo IVA o "
                              "legale dell'acquirente", location=where)
        if category == "S" and not doc.seller.vat_id:
            r.add("BR-S-02", "Un documento con IVA ordinaria vuole l'identificativo IVA "
                             "del venditore (BT-31)", location=where)
    return r.findings


def _check_peppol(doc: EnDocument) -> list[Finding]:
    r = _Rules("peppol")
    if not doc.profile:
        r.add("PEPPOL-EN16931-R001", "Manca il processo di business (BT-23)")
    elif not _PEPPOL_PROCESS.fullmatch(doc.profile):
        r.add("PEPPOL-EN16931-R007",
              f"Il processo di business «{doc.profile}» non ha la forma prevista")
    if not (doc.buyer_reference or doc.order_reference):
        r.add("PEPPOL-EN16931-R003",
              "Serve il riferimento dell'acquirente (BT-10) o il riferimento all'ordine (BT-13)",
              hint="Chiedere al cliente il riferimento da indicare; in mancanza si usa «NA».")
    if doc.customization != PEPPOL_CUSTOMIZATION:
        r.add("PEPPOL-EN16931-R004",
              f"L'identificativo della specifica deve essere «{PEPPOL_CUSTOMIZATION}»")
    r.require(doc.buyer.endpoint, "PEPPOL-EN16931-R010",
              "Manca l'indirizzo elettronico dell'acquirente (BT-49)",
              hint="È l'identificativo Peppol del cliente: senza, il documento non ha "
                   "un destinatario sulla rete.")
    r.require(doc.seller.endpoint, "PEPPOL-EN16931-R020",
              "Manca l'indirizzo elettronico del venditore (BT-34)")
    for line in doc.lines:
        if line.net is None or line.quantity is None or line.price is None:
            continue
        base = line.base_quantity if line.base_quantity else Decimal("1")
        expected = line.quantity * line.price / base + line.charges - line.allowances
        if abs(_q2(expected) - _q2(line.net)) > Decimal("0.02"):
            r.add("PEPPOL-EN16931-R120",
                  f"Il netto di riga dovrebbe essere {_q2(expected)}, il documento "
                  f"dichiara {line.net}", location=f"riga {line.line_id or '?'}")
    return r.findings


def _check_xrechnung(doc: EnDocument) -> list[Finding]:
    r = _Rules("xrechnung")
    if doc.payment_means is None:
        r.add("BR-DE-1", "Mancano le istruzioni di pagamento (BG-16)")
    seller = doc.seller
    if not (seller.contact_name or seller.contact_phone or seller.contact_email):
        r.add("BR-DE-2", "Manca il contatto del venditore (BG-6)")
    r.require(seller.city, "BR-DE-3", "Manca la città del venditore (BT-37)")
    r.require(seller.postcode, "BR-DE-4", "Manca il codice postale del venditore (BT-38)")
    r.require(seller.contact_name, "BR-DE-5", "Manca il nome del contatto del venditore (BT-41)",
              hint="Indicare il nome di una persona o di un ufficio (Party.contact_name).")
    r.require(seller.contact_phone, "BR-DE-6",
              "Manca il telefono del contatto del venditore (BT-42)",
              hint="Indicare un numero di telefono (Party.phone).")
    r.require(seller.contact_email, "BR-DE-7",
              "Manca l'email del contatto del venditore (BT-43)")
    r.require(doc.buyer.city, "BR-DE-8", "Manca la città dell'acquirente (BT-52)")
    r.require(doc.buyer.postcode, "BR-DE-9", "Manca il codice postale dell'acquirente (BT-53)")
    r.require(doc.buyer_reference, "BR-DE-15",
              "Manca il riferimento dell'acquirente (BT-10)",
              hint="Verso un ente pubblico tedesco è la Leitweg-ID, che l'ente comunica.")
    if doc.buyer_reference and doc.buyer_reference == doc.number:
        # Il renderer, senza un riferimento, ci mette il numero della fattura:
        # la regola è rispettata nella forma e la fattura non arriva a nessuno.
        r.add("MOCK-DE-LEITWEG",
              "Il riferimento dell'acquirente coincide col numero della fattura: verso "
              "un ente pubblico tedesco deve essere la Leitweg-ID, o l'instradamento fallisce.",
              severity="warning",
              hint="Invoice.buyer_reference con la Leitweg-ID comunicata dall'ente.")
    if doc.type_code and doc.type_code not in _XRECHNUNG_TYPES:
        r.add("BR-DE-17", f"Il tipo di documento «{doc.type_code}» non è fra quelli ammessi")
    if doc.customization != XRECHNUNG_CUSTOMIZATION:
        r.add("BR-DE-21", f"L'identificativo della specifica deve essere «{XRECHNUNG_CUSTOMIZATION}»")
    return r.findings


def _check_nlcius(doc: EnDocument) -> list[Finding]:
    r = _Rules("nlcius")
    seller, buyer = doc.seller, doc.buyer
    if seller.country == "NL":
        if not (seller.legal_id and seller.legal_id_scheme in ("0106", "0190")):
            r.add("BR-NL-1", "Un fornitore dei Paesi Bassi deve indicare il numero KvK "
                             "(schema 0106) o OIN (schema 0190) come identificativo legale",
                  hint="Party.registration_number col numero KvK.")
        if not (seller.street and seller.city and seller.postcode):
            r.add("BR-NL-3", "Un fornitore dei Paesi Bassi deve indicare via, città e "
                             "codice postale")
        if buyer.country == "NL" and buyer.legal_id and buyer.legal_id_scheme not in (
                "0106", "0190"):
            r.add("BR-NL-10", "L'identificativo legale di un cliente dei Paesi Bassi "
                              "deve essere un numero KvK o OIN")
    return r.findings


def _check_cius_ro(doc: EnDocument) -> list[Finding]:
    r = _Rules("cius-ro")
    if doc.customization != CIUS_RO_CUSTOMIZATION:
        r.add("MOCK-RO-CUSTOMIZATION",
              f"e-Factura vuole la CIUS-RO: l'identificativo della specifica deve "
              f"essere «{CIUS_RO_CUSTOMIZATION}»",
              hint="renderer_for_country('RO', b2g=True) la dichiara.")
    for role, party in (("venditore", doc.seller), ("acquirente", doc.buyer)):
        if party.country != "RO":
            continue
        code = (party.subdivision or "").upper()
        if not _RO_COUNTY.fullmatch(code):
            r.add("MOCK-RO-COUNTY",
                  f"L'indirizzo romeno del {role} deve indicare il județ col codice "
                  f"ISO 3166-2 (per esempio RO-CJ, RO-B)",
                  hint="Address.province col codice del județ.")
        elif code == "RO-B" and not _RO_SECTOR.fullmatch((party.city or "").upper().replace(" ", "")):
            r.add("MOCK-RO-SECTOR",
                  f"Per Bucarest la città del {role} deve essere il settore: SECTOR1…SECTOR6")
    return r.findings


def check_network_rules(content: bytes, standard: str, workflow: Workflow, *,
                        country: str | None = None, b2g: bool = False,
                        strict_formats: bool = False) -> list[Finding]:
    """Le regole che ``workflow`` applica a un documento non-SdI.

    ``strict_formats`` decide cosa fare dove la rete vera pretende un formato
    nazionale che questo pacchetto non produce (KSeF, FACe, myDATA, il
    reporting ungherese). Di norma il mock accetta il documento EN 16931 al
    suo posto — altrimenti quei paesi non si potrebbero provare affatto — e lo
    scrive come avviso. Con ``True`` lo rifiuta, che è ciò che farebbe la rete.
    """
    findings: list[Finding] = []
    standard = (standard or "").lower()

    if workflow.national_format and standard not in workflow.formats:
        findings.append(Finding(
            code="MOCK-NATIONAL-FORMAT",
            message=f"{workflow.title} accetta solo {workflow.national_format}; questo "
                    f"documento è {standard.upper() or 'in un formato non riconosciuto'}.",
            rule_set="national", severity="error" if strict_formats else "warning",
            hint="Il pacchetto non produce questo formato: serve un convertitore, o un "
                 "intermediario che lo generi. Il mock ha accettato il documento per "
                 "permettere di provare il flusso."))
    elif not workflow.national_format and standard not in workflow.formats:
        findings.append(Finding(
            code="MOCK-FORMAT",
            message=f"{workflow.title} non accetta il formato {standard.upper() or '?'}: "
                    f"ammessi {', '.join(f.upper() for f in workflow.formats)}.",
            rule_set="national"))
        return findings

    regime = profile_for(country).regime
    if (regime.national_format and not workflow.national_format
            and workflow.network == regime.network and (b2g or regime.b2b == "mandatory")):
        # Il paese viaggia su una rete comune ma con un formato suo (la
        # Croazia: Peppol, con le estensioni nazionali).
        findings.append(Finding(
            code="MOCK-NATIONAL-FORMAT",
            message=f"{profile_for(country).name} richiede {regime.national_format}; "
                    f"questo documento è {standard.upper()} senza quelle estensioni.",
            rule_set="national", severity="error" if strict_formats else "warning",
            hint="Il pacchetto non produce questo formato: serve un intermediario "
                 "che lo generi. Il mock ha accettato il documento per permettere "
                 "di provare il flusso."))

    if workflow.national_format and standard in workflow.formats:
        # Il formato nazionale che il pacchetto scrive (KSeF FA(3)): è già
        # stato validato dal suo renderer, e le regole EN 16931 qui sotto non
        # lo riguardano.
        return findings

    doc = read_en16931(content)
    if doc is None:
        findings.append(Finding(
            code="MOCK-UNREADABLE", rule_set="mock",
            message="Il documento non è un UBL né un CII leggibile."))
        return findings

    findings.extend(check_en16931(doc))
    customization = doc.customization or ""
    if customization == XRECHNUNG_CUSTOMIZATION or "xrechnung" in customization.lower():
        findings.extend(_check_xrechnung(doc))
    elif customization == NLCIUS_CUSTOMIZATION or "nlcius" in customization.lower():
        findings.extend(_check_nlcius(doc))
    elif workflow.network == "efactura" or "cius-ro" in customization.lower():
        findings.extend(_check_cius_ro(doc))
    elif workflow.key == "peppol" and doc.syntax == "ubl":
        findings.extend(_check_peppol(doc))

    profile = profile_for(country)
    if b2g and profile.regime.customization and customization != profile.regime.customization:
        findings.append(Finding(
            code="MOCK-B2G-CUSTOMIZATION", rule_set="national",
            message=f"Verso la pubblica amministrazione {profile.name} vuole la sua "
                    f"specifica: «{profile.regime.customization}».",
            hint=f"renderer_for_country('{profile.code}', b2g=True) la dichiara."))
    if workflow.key == "chorus" and not (doc.buyer.legal_id or doc.buyer.endpoint):
        findings.append(Finding(
            code="MOCK-CHORUS-RECIPIENT", rule_set="national",
            message="Chorus Pro individua il destinatario dal SIRET: l'acquirente non "
                    "ha un identificativo legale.",
            hint="Party.registration_number col SIRET della struttura destinataria."))
    if workflow.model in ("clearance", "reporting") and profile.code and doc.seller.vat_id \
            and not profile.validate_tax_id(doc.seller.vat_id):
        findings.append(Finding(
            code="MOCK-SELLER-TAX-ID", rule_set="national",
            message=f"{profile.tax_id_label} del venditore «{doc.seller.vat_id}» non valida "
                    f"per {profile.code}: una rete a convalida la verifica.",
            location="venditore"))
    return findings

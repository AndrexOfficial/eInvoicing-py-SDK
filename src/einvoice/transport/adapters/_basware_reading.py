"""Un documento di Basware riscritto in UBL, perché il pacchetto lo legga.

La rete consegna un documento solo nel suo JSON (``GET /v3/invoices/{bumId}``), e quello è il file da
conservare. L'UBL serve a ``ReceivedDocument.xml`` e a ``ReceivedDocument.invoices``.

Fonte, letta il 2026-12-26: https://web.archive.org/web/20250117085442/https://network-developer.basware.com/api/
(«API for Invoices v3», schema della risposta ed esempi).

* Di una riga è obbligatorio l'importo, non il prezzo. Un prezzo che manca, o che non torna con l'importo, è
  l'importo diviso per la quantità.
* L'aliquota è quella dell'imposta della riga: nell'esempio pubblicato ``item.taxPercent`` dice altro.
* I file allegati non sono nel documento: li scarica ``fetch_attachments``.
"""
from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, NoReturn

from ..._xml import serialize
from ...errors import ValidationError
from ...formats.base import xml_text
from ...formats.ubl import CAC, CBC, CN_NS, INV_NS
from ...money import D, q2
from ...naming import storable_name
from .._fields import read_path
from ..inbound import ReceivedDocument

__all__ = ["BaswareDocument", "opened", "ubl_of"]

_ISO6523 = re.compile(r"([0-9]{4}):(.+)")
_VAT_SCHEMES = ("VAT", "NO:VAT")
#: I codici di paese che in un documento si scrivono in un altro modo.
_COUNTRIES = {"UK": "GB", "EL": "GR"}
_PRICE = Decimal("1E-10")


@dataclass
class BaswareDocument(ReceivedDocument):
    """Un documento ricevuto: ``content`` è il JSON della rete, ``xml`` la stessa fattura in UBL."""

    def invoice_files(self) -> list[tuple[str, bytes]]:
        if self.content is None:
            return super().invoice_files()
        name = storable_name(self.filename or "fattura").removesuffix(".json")
        return [(f"{name}.xml", ubl_of(opened(self.content)))]


def opened(content: bytes) -> dict[str, Any]:
    """Il JSON della rete, coi numeri esatti.

    :raises ValidationError: non è un documento.
    """
    def refused(_word: str) -> NoReturn:
        raise ValueError("non è un numero")

    try:
        told = json.loads(content, parse_float=Decimal, parse_constant=refused)
    except (ValueError, RecursionError):
        told = None
    if not isinstance(told, dict) or not isinstance(told.get("data"), dict):
        raise ValidationError("basware: il file non è un documento della rete Basware in JSON")
    return told


def ubl_of(document: Mapping[str, Any]) -> bytes:
    """La fattura o la nota di credito in UBL.

    :raises ValidationError: è un altro documento, o porta ciò che una fattura del pacchetto non sa dire.
    """
    kind = document.get("documentType")
    if kind not in ("Invoice", "CreditNote"):
        raise ValidationError("basware: il documento non è una fattura né una nota di credito (documentType)")
    return _Rewriter(document["data"], credit=kind == "CreditNote").written()


# ── leggere e scrivere ─────────────────────────────────────────────────────


def _text(value: Any, path: str) -> str:
    """Il testo o il numero a ``path``; vuoto se non c'è."""
    found = read_path(value, path)
    if found is None or isinstance(found, (bool, dict, list)):
        return ""
    return f"{found:f}" if isinstance(found, Decimal) else str(found).strip()


def _each(value: Any, path: str) -> list[dict[str, Any]]:
    found = read_path(value, path)
    return [one for one in found if isinstance(one, dict)] if isinstance(found, list) else []


def _say(parent: ET.Element, path: str, text: str, **attributes: str) -> None:
    """Scrive ``text`` a ``path``, coi contenitori che servono. Un testo vuoto non si scrive."""
    if text:
        for name in path.split("/"):
            parent = ET.SubElement(parent, name)
        parent.text = xml_text(text)
        parent.attrib.update({name: xml_text(value) for name, value in attributes.items() if value})


def _identity(value: Any, path: str = "") -> tuple[str, str]:
    """Un identificativo e il suo schema, come li scrive l'UBL: ``0088:506…`` sono due campi."""
    given = read_path(value, path) if path else value
    number, scheme = _text(given, "id"), _text(given, "schemeId")
    if found := _ISO6523.fullmatch(number):
        return found[2], found[1]
    return number, "EM" if scheme == "EMAIL-RFC2822" else scheme


def _country(party: Mapping[str, Any], vat: str, schemes: list[str]) -> str:
    """Il paese di una parte. Chi non lo scrive lo dice con la partita IVA, o con lo schema di un numero
    («FI:ORGNR»)."""
    said = [_text(party, "postalAddress.countryId"), vat[:2], *(one[:2] for one in schemes if one[2:3] == ":")]
    found = next((one.upper() for one in said if len(one) == 2 and one.isascii() and one.isalpha()), "")
    return _COUNTRIES.get(found, found)


class _Rewriter:
    """Riscrive un documento, campo per campo, nell'ordine dell'UBL."""

    def __init__(self, data: Mapping[str, Any], *, credit: bool) -> None:
        self.data, self.credit = data, credit
        self.currency = (_text(data, "documentCurrencyCode")
                         or _text(data, "legalMonetaryTotal.payableAmount.currencyId"))
        parts = [(D(_text(part, "percent") or 0), part) for part in _each(data, "taxTotal.taxSubtotals")]
        rates = [rate for rate, _part in parts]
        #: Le imposte del riepilogo che hanno un'aliquota tutta loro: dicono ciò che una riga tace.
        self.taxes = {rate: part for rate, part in parts if rates.count(rate) == 1}
        self.root = ET.Element("CreditNote" if credit else "Invoice")

    def written(self) -> bytes:
        self._header()
        self._references()
        for name, party in (("cac:AccountingSupplierParty", "accountingSupplierParty"),
                            ("cac:AccountingCustomerParty", "accountingCustomerParty")):
            self._party(name, read_path(self.data, party) or {})
        _say(self.root, "cac:Delivery/cbc:ActualDeliveryDate", self._day("delivery.actualDeliveryDate"))
        self._payment()
        for change in _each(self.data, "allowanceCharges"):
            self._change(self.root, change)
        self._totals()
        for number, line in enumerate(_each(self.data, "documentLines"), start=1):
            self._line(number, line)
        return serialize(self.root, {"": CN_NS if self.credit else INV_NS, "cac": CAC, "cbc": CBC})

    # ── testata ────────────────────────────────────────────────────────

    def _day(self, path: str) -> str:
        """Una data. Può portare il fuso (``2026-12-26+01:00``), che l'UBL di una fattura non ha."""
        return _text(self.data, path)[:10]

    def _amount(self, parent: ET.Element, path: str, amount: str) -> None:
        _say(parent, path, amount, currencyID=self.currency)

    def _header(self) -> None:
        root = self.root
        _say(root, "cbc:ID", _text(self.data, "externalDocumentIdentifier.id"))
        _say(root, "cbc:IssueDate", self._day("issueDate"))
        if not self.credit:
            _say(root, "cbc:DueDate", self._day("paymentMeans.paymentDueDate"))
        _say(root, "cbc:CreditNoteTypeCode" if self.credit else "cbc:InvoiceTypeCode", "381" if self.credit else "380")
        _say(root, "cbc:Note", _text(self.data, "note"))
        _say(root, "cbc:DocumentCurrencyCode", self.currency)
        _say(root, "cbc:BuyerReference", _text(self.data, "buyerReference.id"))
        self._period(root)

    def _period(self, parent: ET.Element) -> None:
        start, end = self._day("invoicePeriod.startDate"), self._day("invoicePeriod.endDate")
        if start or end:
            period = ET.SubElement(parent, "cac:InvoicePeriod")
            _say(period, "cbc:StartDate", start)
            _say(period, "cbc:EndDate", end)

    def _references(self) -> None:
        by_line = {_text(line, "orderLineReference.orderReference") for line in _each(self.data, "documentLines")}
        order = _text(self.data, "orderReference.id") or (by_line.pop() if len(by_line) == 1 else "")
        if order:
            reference = ET.SubElement(self.root, "cac:OrderReference")
            _say(reference, "cbc:ID", order)
            _say(reference, "cbc:IssueDate", self._day("orderReference.issueDate"))
        original = _text(self.data, "additionalDocumentReference.id")
        if original and _text(self.data, "additionalDocumentReference.typeCode") in ("", "380"):
            reference = ET.SubElement(ET.SubElement(self.root, "cac:BillingReference"), "cac:InvoiceDocumentReference")
            _say(reference, "cbc:ID", original)
            _say(reference, "cbc:IssueDate", self._day("additionalDocumentReference.issueDate"))
        _say(self.root, "cac:DespatchDocumentReference/cbc:ID", _text(self.data, "delivery.deliveryNoteReference.id"))
        for contract in _each(self.data, "contractDocumentReferences"):
            _say(self.root, "cac:ContractDocumentReference/cbc:ID", _text(contract, "id"))

    # ── le parti ───────────────────────────────────────────────────────

    def _party(self, name: str, told: Mapping[str, Any]) -> None:
        party = ET.SubElement(ET.SubElement(self.root, name), "cac:Party")
        numbers = [_identity(one) for one in _each(told, "partyIdentifications")]
        endpoint, scheme = _identity(told, "endpoint")
        if scheme in _VAT_SCHEMES:
            numbers.append((endpoint, scheme))
        else:
            _say(party, "cbc:EndpointID", endpoint, schemeID=scheme)
        for number, scheme in numbers:
            if scheme not in _VAT_SCHEMES:
                _say(party, "cac:PartyIdentification/cbc:ID", number, schemeID=scheme)
        vat = _text(told, "partyTaxScheme.company.id") or next(
            (number for number, scheme in numbers if scheme in _VAT_SCHEMES), "")
        _say(party, "cac:PartyName/cbc:Name", _text(told, "partyName"))
        address = ET.SubElement(party, "cac:PostalAddress")
        _say(address, "cbc:StreetName", ", ".join(line for line in (
            _text(told, f"postalAddress.{field}") for field in (
                "addressLine", "addressLine2", "addressLine3", "locality")) if line))
        _say(address, "cbc:CityName", _text(told, "postalAddress.cityName"))
        _say(address, "cbc:PostalZone", _text(told, "postalAddress.postalZone"))
        _say(address, "cbc:CountrySubentity", _text(told, "postalAddress.countrySubentity"))
        _say(address, "cac:Country/cbc:IdentificationCode", _country(told, vat, [scheme for _, scheme in numbers]))
        if vat:
            tax = ET.SubElement(party, "cac:PartyTaxScheme")
            _say(tax, "cbc:CompanyID", vat)
            _say(tax, "cac:TaxScheme/cbc:ID", "VAT")
        legal = ET.SubElement(party, "cac:PartyLegalEntity")
        registered = next(iter(_each(told, "partyLegalEntities")), {})
        _say(legal, "cbc:RegistrationName", _text(registered, "registrationName") or _text(told, "partyName"))
        number, scheme = _identity(registered, "companyIdentifier")
        _say(legal, "cbc:CompanyID", number, schemeID=scheme)
        contact = {field: _text(told, f"contact.{ours}") for field, ours in (
            ("cbc:Name", "name"), ("cbc:Telephone", "telephone"), ("cbc:ElectronicMail", "electronicMail"))}
        if any(contact.values()):
            reached = ET.SubElement(party, "cac:Contact")
            for field, value in contact.items():
                _say(reached, field, value)

    # ── pagamento e importi ────────────────────────────────────────────

    def _payment(self) -> None:
        told = read_path(self.data, "paymentMeans")
        if isinstance(told, dict):
            means = ET.SubElement(self.root, "cac:PaymentMeans")
            _say(means, "cbc:PaymentMeansCode", _text(told, "paymentMeansCode"))
            if self.credit:
                _say(means, "cbc:PaymentDueDate", self._day("paymentMeans.paymentDueDate"))
            _say(means, "cbc:PaymentID", _text(told, "paymentIdentifier.id") or _text(told, "paymentReferenceMessage"))
            account = next(iter(_each(told, "financialAccounts")), {})
            number = next((_text(one, "id") for one in _each(account, "ids")), "")
            if number:
                payee = ET.SubElement(means, "cac:PayeeFinancialAccount")
                _say(payee, "cbc:ID", number)
                _say(payee, "cac:FinancialInstitutionBranch/cbc:ID", _text(account, "financialInstitutionId"))
        _say(self.root, "cac:PaymentTerms/cbc:Note", _text(self.data, "paymentTerms.note"))

    def _category(self, parent: ET.Element, name: str, category: str, percent: str, reason: str) -> None:
        tax = ET.SubElement(parent, name)
        _say(tax, "cbc:ID", category)
        if category != "O":
            _say(tax, "cbc:Percent", percent or "0")
        _say(tax, "cbc:TaxExemptionReason", reason)
        _say(tax, "cac:TaxScheme/cbc:ID", "VAT")

    def _change(self, parent: ET.Element, change: Mapping[str, Any], *, on_line: bool = False) -> None:
        """Uno sconto o una maggiorazione: ``chargeIndicator`` vero è una maggiorazione."""
        written = ET.SubElement(parent, "cac:AllowanceCharge")
        _say(written, "cbc:ChargeIndicator", "true" if change.get("chargeIndicator") is True else "false")
        _say(written, "cbc:AllowanceChargeReasonCode", _text(change, "allowanceChargeReasonCode"))
        _say(written, "cbc:AllowanceChargeReason", _text(change, "allowanceChargeReason"))
        self._amount(written, "cbc:Amount", _text(change, "amount") or "0")
        for tax in [] if on_line else _each(change, "taxCategories")[:1]:
            self._category(written, "cac:TaxCategory", _text(tax, "id"), _text(tax, "percent"),
                           _text(tax, "taxExemptionReason"))

    def _totals(self) -> None:
        told = read_path(self.data, "taxTotal")
        if isinstance(told, dict):
            total = ET.SubElement(self.root, "cac:TaxTotal")
            self._amount(total, "cbc:TaxAmount", _text(told, "amount"))
            for part in _each(told, "taxSubtotals"):
                subtotal = ET.SubElement(total, "cac:TaxSubtotal")
                self._amount(subtotal, "cbc:TaxableAmount", _text(part, "taxableAmount"))
                self._amount(subtotal, "cbc:TaxAmount", _text(part, "amount"))
                self._category(subtotal, "cac:TaxCategory", _text(part, "taxCategory.id"), _text(part, "percent"),
                               _text(part, "taxCategory.taxExemptionReason"))
        totals = ET.SubElement(self.root, "cac:LegalMonetaryTotal")
        for name, field in (("cbc:LineExtensionAmount", "lineExtensionAmount"), ("cbc:PayableAmount", "payableAmount")):
            self._amount(totals, name, _text(self.data, f"legalMonetaryTotal.{field}.amount"))

    # ── righe ──────────────────────────────────────────────────────────

    def _line(self, number: int, line: Mapping[str, Any]) -> None:
        written = ET.SubElement(self.root, "cac:CreditNoteLine" if self.credit else "cac:InvoiceLine")
        quantity, price = self._priced(line)
        _say(written, "cbc:ID", _text(line, "id") or str(number))
        _say(written, "cbc:Note", _text(line, "note"))
        _say(written, "cbc:CreditedQuantity" if self.credit else "cbc:InvoicedQuantity", f"{quantity:f}",
             unitCode=_text(line, "quantity.unitCode"))
        self._amount(written, "cbc:LineExtensionAmount", _text(line, "lineExtension.amount"))
        self._period(written)
        if wanted := _text(line, "orderLineReference.lineId"):
            reference = ET.SubElement(written, "cac:OrderLineReference")
            _say(reference, "cbc:LineID", wanted)
            _say(reference, "cac:OrderReference/cbc:ID", _text(line, "orderLineReference.orderReference"))
        for change in _each(line, "allowanceCharges"):
            self._change(written, change, on_line=True)
        self._article(ET.SubElement(written, "cac:Item"), number, line)
        self._amount(written, "cac:Price/cbc:PriceAmount", f"{price:f}")

    @staticmethod
    def _priced(line: Mapping[str, Any]) -> tuple[Decimal, Decimal]:
        """La quantità e il prezzo che danno l'importo della riga."""
        said = _text(line, "quantity.amount")
        amount, quantity = D(_text(line, "lineExtension.amount") or 0), D(said or 1)
        changes = sum((D(_text(change, "amount") or 0) * (1 if change.get("chargeIndicator") is True else -1)
                       for change in _each(line, "allowanceCharges")), Decimal("0"))
        price = D(_text(line, "price.amount") or 0)
        if not quantity and amount:
            return Decimal("1"), amount - changes
        if quantity and q2(price * quantity + changes) != q2(amount):
            price = ((amount - changes) / quantity).quantize(_PRICE).normalize()
        return quantity, price

    def _article(self, item: ET.Element, number: int, line: Mapping[str, Any]) -> None:
        words = [_text(one, "description") for one in _each(line, "item.descriptions")]
        for description in words:
            _say(item, "cbc:Description", description)
        _say(item, "cbc:Name", _text(line, "item.name") or ", ".join(filter(None, words)))
        _say(item, "cac:BuyersItemIdentification/cbc:ID", _text(line, "item.buyersItem.id"))
        _say(item, "cac:SellersItemIdentification/cbc:ID", _text(line, "item.sellersItem.id"))
        self._category(item, "cac:ClassifiedTaxCategory", *self._line_tax(number, line))
        for fact in _each(line, "additionalItemProperties"):
            prop = ET.SubElement(item, "cac:AdditionalItemProperty")
            _say(prop, "cbc:Name", _text(fact, "name"))
            _say(prop, "cbc:Value", _text(fact, "value"))

    def _line_tax(self, number: int, line: Mapping[str, Any]) -> tuple[str, str, str]:
        """Categoria, aliquota e motivo. Ciò che la riga tace lo dice il riepilogo.

        :raises ValidationError: la riga ha più aliquote, e nel pacchetto una riga ne ha una.
        """
        parts = [part for total in _each(line, "taxTotals") for part in _each(total, "taxSubtotals")]
        rates = {D(_text(part, "percent") or 0) for part in parts}
        if len(rates) > 1:
            raise ValidationError(f"basware: la riga {number} ha più di un'aliquota. Si legge dal file della rete.")
        alone = next(iter(self.taxes)) if len(self.taxes) == 1 else Decimal("0")
        rate = rates.pop() if rates else D(_text(line, "item.taxPercent") or alone)
        said, whole = parts[0] if parts else {}, self.taxes.get(rate, {})
        category, reason = (_text(said, f"taxCategory.{field}") or _text(whole, f"taxCategory.{field}")
                            for field in ("id", "taxExemptionReason"))
        return category, f"{rate:f}", reason

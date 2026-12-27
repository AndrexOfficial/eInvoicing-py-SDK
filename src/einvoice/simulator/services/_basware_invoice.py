"""Il «Basware Invoice JSON» visto dalla rete: lo schema che pretende, la fattura che ci legge, quella che consegna.

Si fa il percorso dell'adattatore al contrario, apposta senza usare il suo codice. I campi e le regole sono quelli di
https://web.archive.org/web/20250117085442/https://network-developer.basware.com/api/ («API for Invoices v3»,
«Document routing», «Party identifications», «Error codes»), letti il 2026-12-26. Mancano le ricevute di pagamento
messicane: ``PaymentReceipt`` e il campo ``payment`` di una riga.

Sono nostri i testi dei rifiuti, il «no» a un testo vuoto e a un totale che non torna con le righe, la natura di
un'aliquota a zero, che quel JSON dice soltanto a parole. L'esempio pubblicato qui non passa: i suoi totali non sono
quelli delle righe, e il fornitore non ha l'identificativo che il testo della pagina pretende.
"""
from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping, Sequence
from datetime import date
from decimal import Decimal
from typing import Any, NoReturn

from ...enums import DocumentType, VatNature
from ...formats.en16931 import line_unit, tax_category
from ...models import Address, AllowanceCharge, DocumentReference, Invoice, LineItem, Party, Payment
from ...money import D, q2
from .fields import take

__all__ = ["BAD_FIELD", "BAD_FORMAT", "NOTICE", "Refused", "check", "data_of", "invoice_in", "opened", "read_document"]

#: Un campo manca o ha un'altra forma; il corpo non è JSON; un identificativo non segue il suo schema; un IBAN no.
BAD_FIELD, BAD_FORMAT, _BAD_PARTY, _BAD_IBAN = "Error.004.0002", "Error.004.0004", "Error.004.0013", "Error.004.0014"


class Refused(Exception):
    """La rete respinge la richiesta."""

    def __init__(self, code: str, why: str, status: int = 400) -> None:
        super().__init__(why)
        self.code, self.status = code, status


# ── lo schema ──────────────────────────────────────────────────────────────

# Un campo con l'asterisco è obbligatorio, e uno che qui non c'è si rifiuta. Un elenco ripete la sua forma, una tupla
# dice i valori ammessi.
_Shape = dict[str, Any]
_TEXT, _NUMBER, _FLAG, _DAY = "text", "number", "flag", "day"
_ID: _Shape = {"id*": _TEXT, "schemeId": _TEXT}
_MONEY: _Shape = {"currencyId*": _TEXT, "amount*": _NUMBER}
_PERIOD: _Shape = {"startDate": _DAY, "endDate": _DAY}
_ADDRESS: _Shape = dict.fromkeys(("cityName", "postalZone", "addressLine", "addressLine2", "addressLine3", "locality",
                          "countrySubentity", "countryId"), _TEXT)
_CUSTOM: _Shape = {"name*": _TEXT, "value*": _TEXT, "description": _TEXT}
_PARTY: _Shape = {
    "endpoint": _ID, "partyIdentifications": [_ID], "partyName*": _TEXT, "postalAddress": _ADDRESS,
    "partyTaxScheme": {"company": {"id": _TEXT, "schemeId": _TEXT}},
    "partyLegalEntities": [{"registrationName*": _TEXT, "companyIdentifier*": _ID}],
    "contact": dict.fromkeys(("name", "telephone", "telefax", "electronicMail"), _TEXT),
    "supplierAssignedAccountId": _TEXT, "customerAssignedAccountId": _TEXT, "note": _TEXT}
_CHARGE: _Shape = {
    "chargeIndicator": _FLAG, "allowanceChargeReasonCode": _TEXT, "allowanceChargeReason": _TEXT,
    "multiplierFactorNumeric": _NUMBER, "amount": _NUMBER,
    "taxCategories": [{"id": _TEXT, "schemeId": _TEXT, "name": _TEXT, "percent": _NUMBER,
                       "taxExemptionReasonCode": _TEXT, "taxExemptionReason": _TEXT}]}
_SUBTOTAL: _Shape = {**_MONEY, "percent": _NUMBER, "taxableAmount": _NUMBER,
             "taxCategory": {**_ID, "name": _TEXT, "taxExemptionReason": _TEXT}}
_ACCOUNT: _Shape = {
    **dict.fromkeys(("financialInstitutionName", "financialInstitutionId", "financialInstitutionIdSchemeId",
                     "financialInstitutionBranchId", "financialInstitutionBranchSchemeId"), _TEXT), "ids": [_ID],
    "accounting": {"virtualBankBarcode": {"id": _TEXT, "schemeId": _TEXT}}}
_LINE: _Shape = {
    "id*": _TEXT, "note": _TEXT, "quantity": {"amount": _NUMBER, "unitCode": _TEXT}, "serviceIndicator": _FLAG,
    "lineExtension*": _MONEY,
    "item*": {"descriptions": [{"description": _TEXT}], "name": _TEXT, "taxPercent": _NUMBER, "sellersItem": _ID,
              "buyersItem": _ID},
    "taxTotals": [{**_MONEY, "transactionCurrencyTax": {"amount*": _NUMBER}, "taxSubtotals": [_SUBTOTAL]}],
    "price": _MONEY,
    "delivery": {"actualDeliveryDate": _DAY, "promisedDeliveryPeriod": _PERIOD, "deliveryAddress": _ADDRESS},
    "orderLineReference": {"lineId*": _TEXT, "orderReference": _TEXT}, "allowanceCharges": [_CHARGE],
    "customFields": [_CUSTOM], "additionalItemProperties": [{"name*": _TEXT, "value*": _TEXT}]}
_DATA: _Shape = {
    "externalDocumentIdentifier*": _ID, "issueDate*": _DAY, "documentCurrencyCode": _TEXT, "note": _TEXT,
    "allowanceCharges": [_CHARGE], "isIssuedAgainstOrder": _FLAG,
    "orderReference": {**_ID, "customerReference": _TEXT, "salesOrderId": _TEXT, "issueDate": _DAY},
    "billingReference": _ID, "contractDocumentReferences": [_ID],
    "additionalDocumentReference": {**_ID, "issueDate": _DAY, "typeCode": _TEXT},
    "accountingSupplierParty*": _PARTY, "accountingCustomerParty*": _PARTY,
    **dict.fromkeys(("buyerCustomerParty", "sellerSupplierParty", "deliveryParty"), _PARTY),
    "delivery": {"actualDeliveryDate": _DAY, "deliveryNoteReference": _ID},
    "paymentMeans": {"paymentMeansCode*": _TEXT, "paymentDueDate": _DAY, "paymentReferenceMessage": _TEXT,
                     "paymentIdentifier": _ID, "financialAccounts": [_ACCOUNT]},
    "paymentTerms": {"settlementPeriod": _PERIOD, "note": _TEXT, "penaltySurchargePercent": _NUMBER},
    "taxTotal": {**_MONEY, "roundingAmount": _NUMBER, "taxSubtotals": [_SUBTOTAL]},
    "invoicePeriod": _PERIOD, "taxExchangeRate": {"exchangeRate": _NUMBER},
    "legalMonetaryTotal*": {"lineExtensionAmount": _MONEY, "payableAmount*": _MONEY},
    "buyerReference": {"id*": _TEXT}, "customFields": [_CUSTOM], "documentLines*": [_LINE]}
_DOCUMENT: _Shape = {
    "clientToken*": _TEXT, "documentType*": ("Invoice", "CreditNote"), "fileRefs": [{"refId*": _TEXT}],
    "processingPreference*": {
        "sendTo*": _ID, "receiveFrom": _ID, "replyTo": _ID, "sendToServiceProvider": _TEXT,
        "printingPreference": ("PrintingAllowed", "PrintingAlways", "NoPrinting"),
        "recipientNotificationPreference": _TEXT, "isConsumerRecipient": _FLAG},
    "data*": _DATA}
#: Una notifica, com'è scritta da chi la manda («API for Notifications v2», POST).
NOTICE: _Shape = {
    "resourceId*": _TEXT, "notificationType*": ("BusinessDocument",), "resourceType*": ("Invoice", "CreditNode"),
    "responseCode*": _TEXT, "responseType": ("BCN:responsecode-v1",), "actionType": ("BCN:actioncode-v1",),
    "actionCode*": _TEXT, "additionalActionProperties": [{"name": _TEXT, "value": _TEXT}],
    "notificationCreated*": _TEXT, "description*": _TEXT, "detailedDescription": _TEXT}

_WRITTEN_DAY = re.compile(r"(\d{4}-\d{2}-\d{2})(?:Z|[+-]\d{2}:\d{2})?")
#: ``schemeId`` → la forma dell'identificativo. Di uno schema che la pagina non descrive non si dice niente.
_SCHEMES = {
    "ISO6523-ACTORID-UPIS": r"[0-9]{4}:?\S.*", "VAT": r"[A-Z]{2}[0-9A-Z+*]{2,13}", "NO:VAT": r"NO[0-9]{9}MVA",
    "EMAIL-RFC2822": r"[^@\s]+@[^@\s]+", "IBAN": r"[A-Z]{2}[0-9]{2}[0-9A-Z]+", "DUNS": r"[0-9]{9}",
    "GLN": r"[0-9]{13}"}
_REGISTER = re.compile(r"[A-Z]{2}:ORGNR")


def _day(value: Any) -> date | None:
    """Una data, col suo fuso o senza."""
    found = _WRITTEN_DAY.fullmatch(value) if isinstance(value, str) else None
    try:
        return date.fromisoformat(found[1]) if found else None
    except ValueError:
        return None


def _fits(value: Any, shape: Any) -> bool:
    """Un valore semplice è del tipo giusto."""
    if isinstance(shape, tuple):
        return value in shape
    if shape == _FLAG:
        return isinstance(value, bool)
    if shape == _NUMBER:
        return isinstance(value, int | Decimal) and not isinstance(value, bool)
    return _day(value) is not None if shape == _DAY else isinstance(value, str) and bool(value.strip())


def check(value: Any, shape: Any, where: str) -> None:
    """:raises Refused: un campo manca, è sconosciuto o ha un'altra forma."""
    if isinstance(shape, dict):
        if not isinstance(value, dict):
            raise Refused(BAD_FIELD, f"{where} non è un oggetto")
        known = {name.rstrip("*"): inner for name, inner in shape.items()}
        for name in shape:
            if name.endswith("*") and name[:-1] not in value:
                raise Refused(BAD_FIELD, f"manca {where}.{name[:-1]}")
        for name, inner in value.items():
            if name not in known:
                raise Refused(BAD_FIELD, f"{where}.{name} non è nello schema")
            check(inner, known[name], f"{where}.{name}")
    elif isinstance(shape, list):
        if not isinstance(value, list):
            raise Refused(BAD_FIELD, f"{where} non è un elenco")
        for place, inner in enumerate(value):
            check(inner, shape[0], f"{where}[{place}]")
    elif not _fits(value, shape):
        raise Refused(BAD_FIELD, f"{where} non ha la forma prevista")


def opened(body: bytes) -> Any:
    """Il JSON di una richiesta, coi numeri esatti.

    :raises Refused: non lo è.
    """
    def refused(_word: str) -> NoReturn:
        raise ValueError

    try:
        return json.loads(body.decode("utf-8"), parse_float=Decimal, parse_constant=refused)
    except (ValueError, RecursionError):
        raise Refused(BAD_FORMAT, "il corpo non è JSON in UTF-8") from None


# ── gli identificativi ─────────────────────────────────────────────────────


def _identified(told: Mapping[str, Any], where: str, *, reached: bool = False) -> None:
    """``reached``: è un indirizzo. Lì il numero di un registro nazionale è fatto di sole cifre."""
    scheme, number = str(told.get("schemeId") or ""), told["id"]
    form = r"[0-9]+" if reached and _REGISTER.fullmatch(scheme) else _SCHEMES.get(scheme, r"(?s).+")
    if re.fullmatch(form, number) is None:
        raise Refused(_BAD_PARTY, f"{where}: l'identificativo non ha la forma del suo schema")


def _is_iban(number: str) -> bool:
    """La forma e il controllo (ISO 13616)."""
    if re.fullmatch(_SCHEMES["IBAN"], number) is None:
        return False
    return int("".join(str(int(char, 36)) for char in number[4:] + number[:4])) % 97 == 1


def _check_identifiers(document: Mapping[str, Any]) -> None:
    data, preference = document["data"], document["processingPreference"]
    for name in ("sendTo", "receiveFrom", "replyTo"):
        if name in preference:
            _identified(preference[name], name, reached=True)
    if {"printingPreference", "sendToServiceProvider"} <= set(preference):
        raise Refused(BAD_FIELD, "printingPreference e sendToServiceProvider non stanno insieme")
    for name in ("accountingSupplierParty", "accountingCustomerParty"):
        party = data[name]
        if "endpoint" in party:
            _identified(party["endpoint"], f"{name}.endpoint", reached=True)
        if not party.get("partyIdentifications"):
            raise Refused(_BAD_PARTY, f"{name}: ogni parte ha almeno un identificativo")
        for one in party["partyIdentifications"]:
            _identified(one, f"{name}.partyIdentifications")
    for account in take(data, "paymentMeans.financialAccounts") or []:
        if any(one.get("schemeId") == "IBAN" and not _is_iban(one["id"]) for one in account.get("ids") or []):
            raise Refused(_BAD_IBAN, "paymentMeans: l'IBAN non è valido")


def read_document(body: bytes) -> dict[str, Any]:
    """Il documento di una richiesta.

    :raises Refused: non segue lo schema, o un identificativo non segue il suo.
    """
    document = opened(body)
    check(document, _DOCUMENT, "documento")
    _check_identifiers(document)
    found: dict[str, Any] = document
    return found


# ── la fattura mandata ─────────────────────────────────────────────────────


def _amount(told: Any, path: str = "amount") -> Decimal:
    return D(take(told, path) or 0)


def _nature(category: str) -> VatNature | None:
    return next((one for one in VatNature if category != "Z" and one.en16931_category == category), None)


def _party_in(told: Mapping[str, Any]) -> Party:
    address = told.get("postalAddress") or {}
    vat = take(told, "partyTaxScheme.company.id")
    country = str(address.get("countryId") or str(vat or "")[:2])
    return Party(
        name=told["partyName"], country_code=country, vat_number=vat, contact_name=take(told, "contact.name"),
        email=take(told, "contact.electronicMail"), address=Address(
            str(address.get("addressLine") or ""), str(address.get("postalZone") or ""),
            str(address.get("cityName") or ""), address.get("countrySubentity"), country=country))


def _change_in(told: Mapping[str, Any]) -> AllowanceCharge:
    rate = next((one.get("percent") for one in told.get("taxCategories") or []), None)
    return AllowanceCharge(_amount(told), told.get("chargeIndicator") is True, None if rate is None else D(rate),
                           told.get("allowanceChargeReason"))


def _line_in(told: Mapping[str, Any]) -> LineItem:
    """Una riga. Quantità e prezzo sono facoltativi: senza, vale l'importo."""
    part = take(told, "taxTotals.0.taxSubtotals.0") or {}
    rate, category = _amount(part, "percent"), take(part, "taxCategory.id") or "Z"
    written = _amount(told, "lineExtension.amount")
    line = LineItem(
        take(told, "item.descriptions.0.description") or take(told, "item.name") or "",
        D(take(told, "quantity.amount") or 1), _amount(told, "price.amount") if "price" in told else written, rate,
        unit_of_measure=take(told, "quantity.unitCode"), nature=None if rate else _nature(category),
        exemption_reason=take(part, "taxCategory.taxExemptionReason"),
        discounts=[_change_in(one) for one in told.get("allowanceCharges") or []],
        article_code=take(told, "item.sellersItem.id"))
    _agree(f"documentLines {told['id']}: lineExtension", written, line.total)
    for total in told.get("taxTotals") or []:
        _agree(f"documentLines {told['id']}: taxTotals", _amount(total), sum(
            (_amount(one) for one in total.get("taxSubtotals") or []), Decimal(0)))
    return line


def _references_in(data: Mapping[str, Any]) -> list[DocumentReference]:
    order, original = data.get("orderReference"), data.get("additionalDocumentReference")
    found = [DocumentReference("order", order["id"], _day(order.get("issueDate")))] if order else []
    found += [DocumentReference("contract", one["id"]) for one in data.get("contractDocumentReferences") or []]
    return found + ([DocumentReference("invoice", original["id"], _day(original.get("issueDate")))] if original else [])


def _agree(what: str, written: Decimal, expected: Decimal) -> None:
    if written != expected:
        raise Refused(BAD_FIELD, f"{what} non torna")


def _currencies(told: Any) -> Iterator[str]:
    """Ogni ``currencyId`` del documento."""
    for inner in told.values() if isinstance(told, dict) else told if isinstance(told, list) else ():
        yield from _currencies(inner)
    if isinstance(told, dict) and "currencyId" in told:
        yield told["currencyId"]


def invoice_in(document: Mapping[str, Any]) -> Invoice:
    """La fattura che un documento descrive, dopo averne rifatto i conti.

    :raises Refused: un importo non torna.
    """
    data = document["data"]
    currency = data.get("documentCurrencyCode") or take(data, "legalMonetaryTotal.payableAmount.currencyId")
    if set(_currencies(data)) != {currency}:
        raise Refused(BAD_FIELD, "gli importi non sono tutti nella valuta del documento")
    due, terms = _day(take(data, "paymentMeans.paymentDueDate")), take(data, "paymentTerms.note")
    invoice = Invoice(
        number=data["externalDocumentIdentifier"]["id"], date=_day(data["issueDate"]) or date.min,
        seller=_party_in(data["accountingSupplierParty"]), buyer=_party_in(data["accountingCustomerParty"]),
        lines=[_line_in(one) for one in data["documentLines"]], currency=currency, causale=data.get("note"),
        document_type=DocumentType.CREDIT_NOTE if document["documentType"] == "CreditNote" else DocumentType.INVOICE,
        references=_references_in(data), buyer_reference=take(data, "buyerReference.id"),
        payments=[Payment(due_date=due)] if due else [], payment_terms_note=terms,
        allowances_charges=[_change_in(one) for one in data.get("allowanceCharges") or []])
    tax = data.get("taxTotal") or {}
    _agree("taxTotal", _amount(tax), sum((_amount(one) for one in tax.get("taxSubtotals") or []), Decimal(0)))
    _agree("taxTotal", _amount(tax), invoice.tax_total())
    if take(data, "legalMonetaryTotal.lineExtensionAmount") is not None:
        _agree("lineExtensionAmount", _amount(data, "legalMonetaryTotal.lineExtensionAmount.amount"),
               invoice.lines_total())
    _agree("payableAmount", _amount(data, "legalMonetaryTotal.payableAmount.amount"), invoice.total_payable())
    return invoice


# ── la fattura consegnata ──────────────────────────────────────────────────


def _full(value: Any) -> Any:
    """``value`` senza i campi vuoti."""
    if isinstance(value, dict):
        return {name: kept for name, inner in value.items() if (kept := _full(inner)) not in (None, "", [], {})}
    if isinstance(value, list):
        return [kept for inner in value if (kept := _full(inner)) not in (None, "", [], {})]
    return value


def _party_out(party: Party) -> dict[str, Any]:
    (scheme, endpoint), address, vat = party.peppol_endpoint(), party.postal_address, party.tax_company_id()
    return {
        "endpoint": {"id": f"{scheme}:{endpoint}", "schemeId": "ISO6523-ACTORID-UPIS"} if scheme and endpoint else None,
        "partyIdentifications": [{"id": vat, "schemeId": "VAT"} if vat and vat[:2].isalpha() else {
            "id": vat or party.display_name()}],
        "partyName": party.display_name(),
        "postalAddress": {"addressLine": address.street, "cityName": address.city, "postalZone": address.postcode,
                          "countrySubentity": address.province, "countryId": address.country},
        "partyTaxScheme": {"company": {"id": vat}},
        "contact": {"name": party.contact_name, "telephone": party.phone, "electronicMail": party.email}}


def _changes_out(changes: Sequence[AllowanceCharge], rate: Decimal | None = None) -> list[dict[str, Any]]:
    """Sconti e maggiorazioni. ``rate`` è l'aliquota di quelli di testata che non ne dicono una."""
    return [{"chargeIndicator": one.is_charge, "allowanceChargeReason": one.reason or "Discount", "amount": one.amount,
             "taxCategories": [] if rate is None else [
                 {"id": tax_category(given, None), "percent": given}
                 for given in [rate if one.vat_rate is None else one.vat_rate]]} for one in changes]


def _payment_out(payment: Payment) -> dict[str, Any]:
    account = payment.account
    return {"paymentMeansCode": payment.means.uncl4461 if payment.means else "1",
            "paymentDueDate": payment.due_date and payment.due_date.isoformat(),
            "financialAccounts": [{"financialInstitutionName": account.bank_name, "financialInstitutionId": account.bic,
                                   "ids": [{"id": account.iban, "schemeId": "IBAN"}]}] if account else []}


class _Delivery:
    """Scrive una fattura come la rende ``GET /v3/invoices/{bumId}``."""

    def __init__(self, invoice: Invoice) -> None:
        self.invoice = invoice

    def data(self) -> dict[str, Any]:
        invoice, cited = self.invoice, {one.kind: one for one in reversed(self.invoice.references)}
        order, original = cited.get("order"), cited.get("invoice")
        found: dict[str, Any] = _full({
            "externalDocumentIdentifier": {"id": invoice.number}, "issueDate": invoice.date.isoformat(),
            "documentCurrencyCode": invoice.currency, "note": invoice.causale,
            "allowanceCharges": _changes_out(invoice.allowances_charges, invoice.lines[0].vat_rate),
            "orderReference": order and {"id": order.doc_id}, "additionalDocumentReference": original and {
                "id": original.doc_id, "typeCode": "380", "issueDate": original.date and original.date.isoformat()},
            "accountingSupplierParty": _party_out(invoice.seller),
            "accountingCustomerParty": _party_out(invoice.buyer),
            "paymentMeans": _payment_out(invoice.payments[0]) if invoice.payments else None,
            "paymentTerms": {"note": invoice.payment_terms_note},
            "taxTotal": self._tax(invoice.tax_total(), [
                (one.tax, one.taxable, one.vat_rate, one.nature, one.exemption_reason)
                for one in invoice.vat_summary()]),
            "legalMonetaryTotal": {"lineExtensionAmount": self._money(invoice.lines_total()),
                                   "payableAmount": self._money(invoice.total_payable())},
            "buyerReference": {"id": invoice.buyer_reference},
            "documentLines": [self._line(number, line) for number, line in enumerate(invoice.lines, start=1)]})
        return found

    def _money(self, amount: Decimal) -> dict[str, Any]:
        return {"currencyId": self.invoice.currency, "amount": amount}

    def _tax(self, amount: Decimal,
             parts: list[tuple[Decimal, Decimal, Decimal, VatNature | None, str | None]]) -> dict[str, Any]:
        return {**self._money(amount), "taxSubtotals": [
            {**self._money(tax), "percent": rate, "taxableAmount": taxable,
             "taxCategory": {"id": tax_category(rate, nature), "taxExemptionReason": reason}}
            for tax, taxable, rate, nature, reason in parts]}

    def _line(self, number: int, line: LineItem) -> dict[str, Any]:
        tax = q2(line.total * line.vat_rate / 100)
        unit, _said = line_unit(line, self.invoice.seller.country_code)
        return {
            "id": str(number), "quantity": {"amount": line.quantity, "unitCode": unit},
            "lineExtension": self._money(line.total), "price": self._money(line.unit_price),
            "item": {"descriptions": [{"description": line.description}], "name": line.description,
                     "taxPercent": line.vat_rate, "sellersItem": {"id": line.main_article_code()}},
            "taxTotals": [self._tax(tax, [(tax, line.total, line.vat_rate, line.nature, line.exemption_reason)])],
            "allowanceCharges": _changes_out(line.discounts)}


def data_of(invoice: Invoice) -> dict[str, Any]:
    """Il campo ``data`` di una fattura arrivata."""
    return _Delivery(invoice).data()

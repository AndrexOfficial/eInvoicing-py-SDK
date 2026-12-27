"""Una fattura che arriva da Basware: l'originale è il loro JSON, il pacchetto la legge riscritta in UBL.

L'esempio, letto il 2026-12-26, è quello di ``GET /v3/invoices/{bumId}`` in
https://web.archive.org/web/20250117085442/https://network-developer.basware.com/api/ («API for Invoices v3»). I suoi
totali (373,24 e 462,80) non sono quelli delle sue righe.
"""
from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from test_adapter_basware_document import BANK, CUSTOMER, IBAN, written
from test_adapter_cxml_document import CONTRACT, CREDIT, ORDER, ORIGINAL, bill, line

from einvoice import AllowanceCharge, DocumentReference, DocumentType, Invoice, Payment, PaymentMeans, parse_invoice
from einvoice.enums import VatNature
from einvoice.errors import ValidationError
from einvoice.models import ArticleCode, ManagementData
from einvoice.transport._http import json_bytes
from einvoice.transport.adapters._basware_reading import BaswareDocument, opened, ubl_of

#: L'esempio della pagina, senza i collegamenti e l'indirizzo di consegna.
PUBLISHED = b"""{"bumId": "c6d7067f-eb67-4289-89ec-819446078a3a", "documentType": "Invoice", "fileRefs": [
  {"refId": "539a78446842ed4025464947d", "fileType": "imageFile"},
  {"refId": "539a785684edd4025415947d", "fileType": "attachmentFile"}],
 "origin": {"source": "SendingCustomer", "sourceContentCategory": "StructuredData",
  "sourceChannelCategory": "Electronic", "processQualityIndicators": ["ContentValidation", "StructuralValidation"]},
 "data": {"externalDocumentIdentifier": {"id": "56328230"},
  "accountingCustomerParty": {"endpoint": {"id": "0037059254248888", "schemeId": "ISO6523-ACTORID-UPIS"},
   "partyIdentifications": [{"id": "05925424", "schemeId": "FI:ORGNR"}], "partyName": "Basware REST API Test Recipient",
   "postalAddress": {"addressLine": "Linnoitustie 2", "cityName": "Espoo", "postalZone": "02600", "countryId": "FI"}},
  "accountingSupplierParty": {"endpoint": {"id": "114823943023440", "schemeId": "ISO6523-ACTORID-UPIS"},
   "partyName": "Acme Supplier Inc.", "postalAddress": {"addressLine": "1800 Main Street", "cityName": "Dallas",
    "countryId": "US", "countrySubentity": "TX", "postalZone": "75201"}},
  "buyerReference": {"id": "PO-15653345"}, "documentCurrencyCode": "EUR", "documentLines": [
   {"id": "1", "item": {"descriptions": [{"description": "Basic High-Speed HDMI Cable - 25 Feet"},
     {"description": "Supports Ethernet, 3D, 4K and Audio Return"}], "name": "High-Speed HDMI Cable",
     "sellersItem": {"id": "B-341"}, "taxPercent": 10}, "lineExtension": {"amount": 72, "currencyId": "EUR"},
    "quantity": {"amount": 2, "unitCode": "PCE"}, "taxTotals": [{"amount": 17.28, "currencyId": "EUR",
     "taxSubtotals": [{"amount": 17.28, "currencyId": "EUR", "percent": 24}],
     "transactionCurrencyTax": {"amount": 0.9}}]},
   {"id": "2", "item": {"sellersItem": {"id": "A-532"}, "taxPercent": 10},
    "lineExtension": {"amount": 23.1, "currencyId": "EUR"}, "quantity": {"amount": 1, "unitCode": "PCE"},
    "taxTotals": [{"amount": 5.54, "currencyId": "EUR", "taxSubtotals": [{"amount": 5.54, "currencyId": "EUR",
     "percent": 24}], "transactionCurrencyTax": {"amount": 0.9}}]}],
  "issueDate": "2017-05-15", "legalMonetaryTotal": {"payableAmount": {"amount": 462.8, "currencyId": "EUR"}},
  "paymentMeans": {"financialAccounts": [{"financialInstitutionName": "Nordea Bank AB",
    "financialInstitutionId": "NDEAFIHH", "ids": [{"id": "FI2112345600000785", "schemeId": "IBAN"}]}],
   "paymentDueDate": "2017-06-01", "paymentIdentifier": {"id": "63156783578924", "schemeId": "SPY"},
   "paymentMeansCode": "31"},
  "taxTotal": {"amount": 89.56, "currencyId": "EUR", "taxSubtotals": [{"amount": 89.56, "currencyId": "EUR",
   "percent": 24, "taxableAmount": 373.24}]}}}"""


def received(content: bytes) -> BaswareDocument:
    return BaswareDocument("basware", "documento/notifica", content=content, filename="documento.json")


def read(content: bytes) -> Invoice:
    invoice, = received(content).invoices()
    return invoice


def test_the_published_invoice_is_read():
    invoice = read(PUBLISHED)
    assert (invoice.number, invoice.date, invoice.document_type, invoice.currency, invoice.buyer_reference) == (
        "56328230", date(2017, 5, 15), DocumentType.INVOICE, "EUR", "PO-15653345")
    # L'aliquota è quella dell'imposta scritta, non ``item.taxPercent``: 17,28 è il 24% di 72.
    assert [(one.description, one.quantity, one.unit_price, one.vat_rate, one.total, one.main_article_code())
            for one in invoice.lines] == [
        ("High-Speed HDMI Cable", 2, 36, 24, Decimal("72.00"), "B-341"),
        ("—", 1, Decimal("23.1"), 24, Decimal("23.10"), "A-532")]
    assert (invoice.lines_total(), invoice.tax_total()) == (Decimal("95.10"), Decimal("22.82"))
    seller, buyer = invoice.seller, invoice.buyer
    assert (seller.name, seller.vat_number, seller.country_code, seller.postal_address.province) == (
        "Acme Supplier Inc.", None, "US", "TX")
    assert (buyer.name, buyer.country_code, buyer.endpoint_id, buyer.endpoint_scheme) == (
        "Basware REST API Test Recipient", "FI", "0037059254248888", "ISO6523-ACTORID-UPIS")
    payment, = invoice.payments
    assert payment.account is not None
    assert (payment.due_date, payment.account.iban, payment.account.bic) == (
        date(2017, 6, 1), "FI2112345600000785", "NDEAFIHH")


def test_the_original_is_the_json_of_the_network():
    document = received(PUBLISHED)
    assert document.content == PUBLISHED
    (name, xml), = document.invoice_files()
    assert name == "documento.xml" and document.xml == xml
    assert xml.startswith(b"<?xml") and parse_invoice(xml).number == "56328230"
    with pytest.raises(ValidationError, match="non è stato scaricato"):
        BaswareDocument("basware", "documento/notifica").invoice_files()


OIL = line("Filtro olio", 3, "10.00", article_code="A-1", article_codes=[ArticleCode("CLIENTE", "K-9")],
           discounts=[AllowanceCharge(Decimal("3.00"), percent=Decimal(10))],
           management_data=[ManagementData("TARGA", text="AB123CD")])
FREIGHT = line("Trasporto", 1, "5.00", 0, row=None, unit=None, nature=VatNature.NOT_TAXABLE_EXPORT,
               exemption_reason="Art. 8 DPR 633/72")
WHOLE = {"buyer": CUSTOMER, "buyer_reference": "REP-1", "causale": "Merce consegnata", "lines": [OIL, FREIGHT],
         "references": [ORDER, CONTRACT, DocumentReference("ddt", "DDT-7", date(2026, 12, 18))],
         "payments": [Payment(PaymentMeans.BANK_TRANSFER, due_date=date(2027, 1, 31), account=BANK)],
         "allowances_charges": [AllowanceCharge(Decimal("2.00"), True, reason="Imballo")]}


@pytest.mark.parametrize("changed", [
    {}, WHOLE, {**CREDIT, "lines": [OIL]}, {"references": [ORIGINAL]},
    {"lines": [line(quantity="0.333", price="7.77777"), line(quantity=1, price="0.01", rate=4, row=20)]},
    {"allowances_charges": [AllowanceCharge(Decimal("5"), reason="Sconto")]}])
def test_what_is_written_is_read_back(changed):
    """Chi scrive e chi legge un documento sono due pezzi di codice diversi: devono dire la stessa cosa."""
    sent = bill(**changed)
    back = read(json_bytes(written(sent)))
    assert (back.number, back.date, back.document_type, back.currency) == (
        sent.number, sent.date, sent.document_type, sent.currency)
    assert (back.lines_total(), back.tax_total(), back.total_document(), back.total_payable()) == (
        sent.lines_total(), sent.tax_total(), sent.total_document(), sent.total_payable())
    for ours, theirs in zip(sent.lines, back.lines, strict=True):
        assert (theirs.description, theirs.quantity, theirs.unit_price, theirs.vat_rate, theirs.nature) == (
            ours.description, ours.quantity, ours.unit_price, ours.vat_rate, ours.nature)
        assert [(one.amount, one.is_charge) for one in theirs.discounts] == [
            (one.amount, one.is_charge) for one in ours.discounts]
        assert theirs.main_article_code() == ours.main_article_code()
    for ours, theirs in ((sent.seller, back.seller), (sent.buyer, back.buyer)):
        assert (theirs.name, theirs.tax_company_id(), theirs.country_code) == (
            ours.name, ours.tax_company_id(), ours.country_code)
        assert (theirs.postal_address.street, theirs.postal_address.postcode, theirs.postal_address.city) == (
            ours.postal_address.street, ours.postal_address.postcode, ours.postal_address.city)
    assert {(one.kind, one.doc_id) for one in back.references} == {(one.kind, one.doc_id) for one in sent.references}


def test_the_rest_of_an_invoice_is_read_back():
    back = read(json_bytes(written(bill(**WHOLE))))
    assert (back.buyer.endpoint_scheme, back.buyer.endpoint_id) == ("0088", "5060407170008")
    assert (back.buyer.contact_name, back.buyer.email, back.buyer_reference) == ("Einkauf", "ap@example.de", "REP-1")
    assert back.seller.endpoint_id is None, "una partita IVA non è un indirizzo di Peppol"
    assert (back.causale, back.lines[1].exemption_reason) == ("Merce consegnata", "Art. 8 DPR 633/72")
    payment, = back.payments
    assert payment.account is not None and payment.account.iban == IBAN and payment.due_date == date(2027, 1, 31)


# ── ciò che la rete lascia vuoto, o scrive a modo suo ──────────────────────


def document(line_changed: dict[str, Any] | None = None, **changed: Any) -> bytes:
    """Il documento più breve che lo schema ammette, con una riga."""
    told = {"documentType": changed.pop("documentType", "Invoice"), "data": {
        "externalDocumentIdentifier": {"id": "7"}, "issueDate": "2026-12-26",
        "accountingSupplierParty": {"partyName": "Fornitore"}, "accountingCustomerParty": {"partyName": "Cliente"},
        "legalMonetaryTotal": {"payableAmount": {"currencyId": "EUR", "amount": 10}},
        "documentLines": [{"id": "1", "lineExtension": {"currencyId": "EUR", "amount": 10}, "item": {},
                           **(line_changed or {})}], **changed}}
    return json.dumps(told).encode()


def test_the_shortest_document_is_read():
    invoice = read(document())
    assert (invoice.currency, invoice.lines_total()) == ("EUR", Decimal("10.00"))
    row, = invoice.lines
    assert (row.quantity, row.unit_price, row.vat_rate) == (1, 10, 0)


@pytest.mark.parametrize("told, quantity, price", [
    ({"quantity": {"amount": 4}}, 4, "2.5"),
    ({"quantity": {"amount": 3}}, 3, "3.3333333333"),
    ({"quantity": {"amount": 4}, "price": {"currencyId": "EUR", "amount": 2.5}}, 4, "2.5"),
    # Un prezzo che non torna con l'importo: vale l'importo.
    ({"quantity": {"amount": 4}, "price": {"currencyId": "EUR", "amount": 99}}, 4, "2.5"),
    ({"quantity": {"amount": 0}}, 1, "10"),
    ({"quantity": {"amount": 1}, "allowanceCharges": [{"chargeIndicator": False, "amount": 2}]}, 1, "12"),
    ({"quantity": {"amount": 1}, "allowanceCharges": [{"chargeIndicator": True, "amount": 2}]}, 1, "8")])
def test_the_amount_of_a_line_is_the_one_that_counts(told, quantity, price):
    row, = read(document(told)).lines
    assert (row.quantity, row.unit_price, row.total) == (quantity, Decimal(price), Decimal("10.00"))


def _tax(*rates: int, **more: Any) -> dict[str, Any]:
    return {"currencyId": "EUR", "amount": 0, "taxSubtotals": [
        {"currencyId": "EUR", "amount": 0, "percent": rate, **more} for rate in rates]}


def test_what_a_line_does_not_say_is_in_the_summary():
    assert read(document(taxTotal=_tax(22))).lines[0].vat_rate == 22
    assert read(document({"item": {"taxPercent": 10}}, taxTotal=_tax(22, 10))).lines[0].vat_rate == 10
    exempt = read(document({"taxTotals": [_tax(0)]}, taxTotal=_tax(
        0, taxCategory={"id": "E", "taxExemptionReason": "N4 Art. 10"}))).lines[0]
    assert exempt.vat_rate == 0 and exempt.nature == VatNature.EXEMPT


def test_a_line_with_two_rates_is_not_guessed():
    content = document({"taxTotals": [_tax(22, 10)]})
    with pytest.raises(ValidationError, match="la riga 1 ha più di un'aliquota"):
        received(content).invoices()
    assert received(content).content == content, "il file resta quello della rete"


@pytest.mark.parametrize("party, country", [
    ({"postalAddress": {"countryId": "UK"}}, "GB"), ({"postalAddress": {"countryId": "gb"}}, "GB"),
    ({"partyTaxScheme": {"company": {"id": "DE136695976"}}}, "DE"),
    ({"partyIdentifications": [{"id": "ATU12345678", "schemeId": "VAT"}]}, "AT"),
    ({"partyIdentifications": [{"id": "05925424", "schemeId": "FI:ORGNR"}]}, "FI")])
def test_the_country_is_said_in_more_than_one_way(party, country):
    seller = read(document(accountingSupplierParty={"partyName": "Fornitore", **party})).seller
    assert seller.country_code == country


def test_a_day_can_carry_its_time_zone():
    invoice = read(document(issueDate="2026-12-26+01:00", invoicePeriod={"startDate": "2026-12-01Z",
                                                                         "endDate": "2026-12-31Z"}))
    assert invoice.date == date(2026, 12, 26)
    assert (invoice.lines[0].period_start, invoice.lines[0].period_end) == (date(2026, 12, 1), date(2026, 12, 31))


def test_the_order_of_a_line_is_the_order_of_the_invoice():
    row = {"orderLineReference": {"lineId": "10", "orderReference": "4500000123"}}
    assert [(one.kind, one.doc_id) for one in read(document(row)).references] == [("order", "4500000123")]
    # Un documento citato che non è una fattura non è quello da rettificare.
    other = read(document(additionalDocumentReference={"id": "X", "typeCode": "50"}))
    assert other.references == []


def test_the_numbers_are_exact():
    told = opened(b'{"data": {"a": 0.1, "b": 1234567890.123456789}}')["data"]
    assert (told["a"], told["b"]) == (Decimal("0.1"), Decimal("1234567890.123456789"))


@pytest.mark.parametrize("content", [
    b"", b"<html/>", b"[]", b'{"data": 1}', b"\xff", b'{"data": {"a": NaN}}', b'{"documentType": "Invoice"}'])
def test_what_is_not_a_document_is_said(content):
    with pytest.raises(ValidationError, match="non è un documento della rete Basware"):
        received(content).invoices()


@pytest.mark.parametrize("kind", ["PaymentReceipt", "Order", None])
def test_another_document_is_not_an_invoice(kind):
    with pytest.raises(ValidationError, match="documentType"):
        ubl_of(opened(document(documentType=kind)))

"""La fattura nel JSON di Basware. L'invio sta in ``test_adapter_basware.py``, ciò che arriva in
``test_adapter_basware_reading.py``.

I campi e le regole, letti il 2026-12-26, sono quelli di
https://web.archive.org/web/20250117085442/https://network-developer.basware.com/api/ («API for Invoices v3», «Document
routing», «Party identifications»). Ogni documento di queste prove passa anche dal simulatore, che ha lo schema
pubblicato e rifà i conti senza usare il codice dell'adattatore.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from test_adapter_cxml_document import BUYER, CONTRACT, CREDIT, ORDER, ORIGINAL, SELLER, bill, line

from einvoice import (
    Address,
    AllowanceCharge,
    Attachment,
    BankAccount,
    DocumentReference,
    DocumentType,
    Invoice,
    Party,
    Payment,
    PaymentMeans,
)
from einvoice.enums import VatNature
from einvoice.errors import ProviderConfigError, ValidationError
from einvoice.models import ArticleCode, ManagementData, SocialSecurityFund, WithholdingTax
from einvoice.simulator.services._basware_invoice import invoice_in, read_document
from einvoice.transport._http import json_bytes
from einvoice.transport.adapters._basware_document import DocumentOptions, address_of, document_of, files_of

#: Il cliente che ha dato il suo indirizzo: quello che la pagina porta come esempio per Peppol.
CUSTOMER = replace(BUYER, endpoint_id="5060407170008", endpoint_scheme="0088", contact_name="Einkauf",
                   email="ap@example.de", phone="+49 30 1234")
ISO = "ISO6523-ACTORID-UPIS"
IBAN = "IT60X0542811101000000123456"
BANK = BankAccount(IBAN, "Banca di prova", "Officina Rossi", "CRPPIT2P")


def written(invoice: Invoice, **extra: Any) -> dict[str, Any]:
    """Il documento, dopo che lo ha letto chi lo riceve."""
    invoice.validate()
    document = document_of(invoice, DocumentOptions.read(extra, "basware"))
    told = read_document(json_bytes({"clientToken": "3ee9b55f-9b08-4936-8c8c-87c7d0ae4114", **document}))
    invoice_in(told)
    del told["clientToken"]
    return told


def refused(invoice: Invoice, **extra: Any) -> str:
    with pytest.raises(ValidationError) as error:
        written(invoice, **extra)
    return str(error.value)


def money(amount: str) -> dict[str, Any]:
    return {"currencyId": "EUR", "amount": Decimal(amount)}


def taxed(tax: str, taxable: str, category: str = "S", percent: int = 22, reason: str = "") -> dict[str, Any]:
    """Un'imposta del riepilogo, o di una riga."""
    return {**money(tax), "taxableAmount": Decimal(taxable), "percent": percent,
            "taxCategory": {"id": category, **({"taxExemptionReason": reason} if reason else {})}}


# ── un documento intero ────────────────────────────────────────────────────


def test_an_invoice_is_written_field_by_field():
    oil = line("Filtro olio", 3, "10.00", article_code="A-1",
               article_codes=[ArticleCode("CLIENTE", "K-9"), ArticleCode("EAN", "4006381333931")],
               discounts=[AllowanceCharge(Decimal("3.00"), percent=Decimal(10))],
               management_data=[ManagementData("TARGA", text="AB123CD")])
    freight = line("Trasporto", 1, "5.00", 0, row=None, unit=None, nature=VatNature.NOT_TAXABLE_EXPORT,
                   exemption_reason="Art. 8 DPR 633/72")
    told = written(bill(
        buyer=CUSTOMER, buyer_reference="REP-1", causale="Merce consegnata", lines=[oil, freight],
        payments=[Payment(PaymentMeans.BANK_TRANSFER, due_date=date(2027, 1, 31), account=BANK)],
        references=[ORDER, CONTRACT, DocumentReference("ddt", "DDT-7", date(2026, 12, 18))],
        allowances_charges=[AllowanceCharge(Decimal("2.00"), True, reason="Imballo")]))
    peppol, vat = {"id": "0088:5060407170008", "schemeId": ISO}, {"id": "IT01234567897", "schemeId": "VAT"}
    assert told == {
        "documentType": "Invoice", "processingPreference": {"sendTo": peppol, "receiveFrom": vat}, "data": {
            "externalDocumentIdentifier": {"id": "FT-1"}, "issueDate": "2026-12-20", "documentCurrencyCode": "EUR",
            "note": "Merce consegnata", "allowanceCharges": [
                {"chargeIndicator": True, "allowanceChargeReason": "Imballo", "amount": Decimal("2.00"),
                 "taxCategories": [{"id": "S", "percent": 22}]}],
            "isIssuedAgainstOrder": True, "orderReference": {"id": "4500000123", "issueDate": "2026-11-02"},
            "contractDocumentReferences": [{"id": "C-5"}],
            "accountingSupplierParty": {
                "endpoint": vat, "partyIdentifications": [vat], "partyName": "Officina Rossi S.r.l.",
                "postalAddress": {"addressLine": "Via Roma 1", "cityName": "Torino", "postalZone": "10121",
                                  "countrySubentity": "TO", "countryId": "IT"},
                "partyTaxScheme": {"company": {"id": "IT01234567897"}},
                "partyLegalEntities": [{"registrationName": "Officina Rossi S.r.l.",
                                        "companyIdentifier": {"id": "TO-123456"}}],
                "contact": {"electronicMail": "fatture@example.it"}},
            "accountingCustomerParty": {
                "endpoint": peppol, "partyIdentifications": [{"id": "DE136695976", "schemeId": "VAT"}],
                "partyName": "Beispiel GmbH",
                "postalAddress": {"addressLine": "Hauptstraße 5", "cityName": "Berlin", "postalZone": "10115",
                                  "countryId": "DE"},
                "partyTaxScheme": {"company": {"id": "DE136695976"}},
                "contact": {"name": "Einkauf", "telephone": "+49 30 1234", "electronicMail": "ap@example.de"}},
            "delivery": {"actualDeliveryDate": "2026-12-18", "deliveryNoteReference": {"id": "DDT-7"}},
            "paymentMeans": {
                "paymentMeansCode": "30", "paymentDueDate": "2027-01-31", "paymentReferenceMessage": "FT-1",
                "financialAccounts": [{"financialInstitutionName": "Banca di prova",
                                       "financialInstitutionId": "CRPPIT2P",
                                       "ids": [{"id": IBAN, "schemeId": "IBAN"}]}]},
            "paymentTerms": {"note": "Payment: holder Officina Rossi"},
            "taxTotal": {**money("6.38"), "taxSubtotals": [
                taxed("6.38", "29.00"), taxed("0", "5.00", "G", 0, "N3.1 Art. 8 DPR 633/72")]},
            "legalMonetaryTotal": {"lineExtensionAmount": money("32.00"), "payableAmount": money("40.38")},
            "buyerReference": {"id": "REP-1"},
            "documentLines": [
                {"id": "1", "quantity": {"amount": 3, "unitCode": "H87"}, "lineExtension": money("27.00"),
                 "item": {"descriptions": [{"description": "Filtro olio"}], "name": "Filtro olio", "taxPercent": 22,
                          "sellersItem": {"id": "A-1"}, "buyersItem": {"id": "K-9"}},
                 "taxTotals": [{**money("5.94"), "taxSubtotals": [taxed("5.94", "27.00")]}], "price": money("10.00"),
                 "orderLineReference": {"lineId": "10", "orderReference": "4500000123"},
                 "allowanceCharges": [{"chargeIndicator": False, "allowanceChargeReason": "Discount 10%",
                                       "amount": Decimal("3.00")}],
                 "additionalItemProperties": [{"name": "Unit", "value": "pz"}, {"name": "TARGA", "value": "AB123CD"},
                                              {"name": "EAN", "value": "4006381333931"}]},
                {"id": "2", "quantity": {"amount": 1, "unitCode": "C62"}, "lineExtension": money("5.00"),
                 "item": {"descriptions": [{"description": "Trasporto"}], "name": "Trasporto", "taxPercent": 0},
                 "taxTotals": [{**money("0"), "taxSubtotals": [taxed("0", "5.00", "G", 0, "Art. 8 DPR 633/72")]}],
                 "price": money("5.00"), "additionalItemProperties": [{"name": "Natura", "value": "N3.1"}]}]}}


def test_a_credit_note_has_positive_amounts_and_names_its_invoice():
    told = written(bill(**CREDIT, lines=[line(quantity=2, price="10.00")]))
    data = told["data"]
    assert told["documentType"] == "CreditNote"
    assert data["legalMonetaryTotal"]["payableAmount"] == money("24.40")
    assert data["additionalDocumentReference"] == {"id": "FT-0", "issueDate": "2026-12-01", "typeCode": "380"}
    assert data["note"] == "Reso\nRelated invoice: FT-0 of 2026-12-01"
    assert data["orderReference"]["id"] == "4500000123"


@pytest.mark.parametrize("kind, said", [
    (DocumentType.INVOICE, None), (DocumentType.DEFERRED_INVOICE, None),
    (DocumentType.ADVANCE, "Advance payment invoice"), (DocumentType.DEBIT_NOTE, "Debit note")])
def test_what_is_a_plain_invoice_for_basware_is_read_in_the_note(kind, said):
    told = written(bill(document_type=kind))
    assert (told["documentType"], told["data"].get("note")) == ("Invoice", said)


# ── chi manda e chi riceve ─────────────────────────────────────────────────


@pytest.mark.parametrize("declared, scheme, expected", [
    # Gli esempi della tabella degli indirizzi.
    ("5060407170008", "0088", {"id": "0088:5060407170008", "schemeId": ISO}),
    ("0088:5060407170008", "0088", {"id": "0088:5060407170008", "schemeId": ISO}),
    ("0088:5060407170008", "", {"id": "0088:5060407170008", "schemeId": ISO}),
    ("003701018798", ISO, {"id": "003701018798", "schemeId": ISO}),
    ("NO123456789MVA", "NO:VAT", {"id": "NO123456789MVA", "schemeId": "NO:VAT"}),
    ("ap@example.de", "EM", {"id": "ap@example.de", "schemeId": "EMAIL-RFC2822"}),
    ("5060407170008", "GLN", {"id": "5060407170008", "schemeId": "GLN"}),
    ("ACME-42", "UNKNOWN", {"id": "ACME-42", "schemeId": "UNKNOWN"}),
    # Di che tipo sia, chi lo ha dato non lo dice: non si indovina.
    ("ap@example.de", "", {"id": "ap@example.de"}),
    # Nessun indirizzo: vale la partita IVA.
    ("", "", {"id": "DE136695976", "schemeId": "VAT"})])
def test_the_address_is_the_one_the_customer_gave(declared, scheme, expected):
    customer = replace(BUYER, endpoint_id=declared, endpoint_scheme=scheme)
    assert address_of(customer) == expected
    told = written(bill(buyer=customer))
    assert told["processingPreference"]["sendTo"] == told["data"]["accountingCustomerParty"]["endpoint"] == expected


@pytest.mark.parametrize("party, expected", [
    (Party(name="Rossi", vat_number="01234567897", tax_code="RSSMRA85T10A562S", country_code="IT"),
     [{"id": "IT01234567897", "schemeId": "VAT"}, {"id": "0210:RSSMRA85T10A562S", "schemeId": ISO}]),
    (Party(name="Nordmann AS", vat_number="923609016", country_code="NO"),
     [{"id": "NO923609016MVA", "schemeId": "NO:VAT"}]),
    (Party(name="Exemple SA", vat_number="FR40303265045", registration_number="303 265 045", country_code="FR"),
     [{"id": "FR40303265045", "schemeId": "VAT"}, {"id": "0002:303265045", "schemeId": ISO}]),
    # Fuori dall'Europa non c'è uno schema da dichiarare.
    (Party(name="Acme Inc.", vat_number="956878456", country_code="US", endpoint_id="123456789",
           endpoint_scheme="DUNS"), [{"id": "956878456"}]),
    # «Each party in the business document needs to have a valid party identification»: resta l'indirizzo.
    (Party(name="Acme Inc.", country_code="US", endpoint_id="123456789", endpoint_scheme="DUNS"),
     [{"id": "123456789", "schemeId": "DUNS"}])])
def test_every_party_has_an_identification(party, expected):
    customer = replace(party, address=Address("Main Street 1", "10001", "City", country=party.country_code))
    told = document_of(bill(buyer=customer), DocumentOptions())["data"]["accountingCustomerParty"]
    assert told["partyIdentifications"] == expected


def test_a_registered_number_carries_the_scheme_of_its_country():
    french = Party(name="Exemple SA", vat_number="FR40303265045", registration_number="303 265 045", country_code="FR",
                   address=Address("Rue 1", "75001", "Paris", country="FR"))
    assert written(bill(buyer=french))["data"]["accountingCustomerParty"]["partyLegalEntities"] == [
        {"registrationName": "Exemple SA", "companyIdentifier": {"id": "0002:303265045", "schemeId": ISO}}]


def test_a_customer_on_peppol_always_has_a_reference():
    """PEPPOL-EN16931-R003: un riferimento del cliente o un ordine."""
    plain, peppol = {"references": []}, {"references": [], "buyer": CUSTOMER}
    assert "buyerReference" not in written(bill(**plain))["data"]
    assert "isIssuedAgainstOrder" not in written(bill(**plain))["data"]
    assert written(bill(**peppol))["data"]["buyerReference"] == {"id": "FT-1"}
    assert written(bill(**peppol, buyer_reference="REP-1"))["data"]["buyerReference"] == {"id": "REP-1"}
    assert "buyerReference" not in written(bill(buyer=CUSTOMER))["data"], "c'è già l'ordine"


# ── i documenti citati ─────────────────────────────────────────────────────


def test_what_has_room_for_one_is_read_in_the_note_when_there_are_more():
    second, note = replace(ORDER, doc_id="4500000124", date=None), DocumentReference("ddt", "DDT-7", date(2026, 12, 18))
    told = written(bill(
        lines=[line("Filtro"), line("Olio", row=20), line("Candele", row=None)],
        references=[replace(ORDER, line_numbers=(1,)), replace(second, line_numbers=(2,)),
                    replace(note, line_numbers=(1, 2)), replace(note, doc_id="DDT-8", date=date(2026, 12, 19),
                                                                line_numbers=(3,)),
                    replace(CONTRACT, date=date(2026, 1, 1)), ORIGINAL,
                    replace(ORIGINAL, doc_id="FT-00", date=None)]))["data"]
    assert told["note"].split("\n") == [
        "Related invoice: FT-0 of 2026-12-01", "Related invoice: FT-00",
        "Order: 4500000123 of 2026-11-02 (line 1)", "Order: 4500000124 (line 2)",
        "Delivery note: DDT-7 of 2026-12-18 (lines 1, 2)", "Delivery note: DDT-8 of 2026-12-19 (line 3)",
        "Contract: C-5 of 2026-01-01"]
    assert not {"orderReference", "additionalDocumentReference", "delivery"} & set(told)
    assert told["isIssuedAgainstOrder"] is True
    assert told["contractDocumentReferences"] == [{"id": "C-5"}]
    assert [one.get("orderLineReference") for one in told["documentLines"]] == [
        {"lineId": "10", "orderReference": "4500000123"}, {"lineId": "20", "orderReference": "4500000124"}, None]
    assert [one["delivery"]["actualDeliveryDate"] for one in told["documentLines"]] == [
        "2026-12-18", "2026-12-18", "2026-12-19"]


def test_the_lines_of_the_order():
    rows = [line(row=None), line(row=None, management_data=[ManagementData("Riga Ordine", text="30")])]
    invoice = bill(lines=rows)

    def lines(**extra: Any) -> list[Any]:
        told = written(invoice, **extra)["data"]["documentLines"]
        return [(one.get("orderLineReference") or {}).get("lineId") for one in told]

    assert lines() == [None, None]
    assert lines(order_line_data="riga ordine") == [None, "30"]
    assert lines(order_line_data="riga ordine", same_order_lines=True) == ["1", "30"]
    facts = written(invoice, order_line_data="riga ordine")["data"]["documentLines"][1]["additionalItemProperties"]
    assert facts == [{"name": "Unit", "value": "pz"}], "il dato è già nel suo campo"


# ── pagamenti, periodo, importi ────────────────────────────────────────────


def test_the_first_payment_has_the_fields_and_the_rest_is_read():
    payments = [Payment(PaymentMeans.CARD, Decimal("100"), date(2027, 1, 31)),
                Payment(None, Decimal("21.99"), date(2027, 2, 28), replace(BANK, iban="12-34-56 78901234"))]
    told = written(bill(payments=payments, payment_terms_note="30/60 giorni"))["data"]
    assert told["paymentMeans"] == {"paymentMeansCode": "48", "paymentDueDate": "2027-01-31",
                                    "paymentReferenceMessage": "FT-1"}
    assert told["paymentTerms"]["note"].split("\n") == [
        "30/60 giorni", "Payment 1: 100.00 EUR",
        "Payment 2: 21.99 EUR, due 2027-02-28, account 12-34-5678901234, BIC CRPPIT2P, holder Officina Rossi, "
        "bank Banca di prova"]


def test_an_account_that_is_not_an_iban_has_no_scheme():
    told = written(bill(payments=[Payment(None, account=BankAccount("12345678"))]))["data"]["paymentMeans"]
    assert told["financialAccounts"] == [{"ids": [{"id": "12345678"}]}]
    assert told["paymentMeansCode"] == "1", "«Instrument not defined»"
    assert "paymentMeans" not in written(bill())["data"]


def test_a_period_is_of_the_invoice_or_of_its_line():
    december = {"period_start": date(2026, 12, 1), "period_end": date(2026, 12, 31)}
    whole = written(bill(lines=[line(**december), line(row=20, **december)]))["data"]
    assert whole["invoicePeriod"] == {"startDate": "2026-12-01", "endDate": "2026-12-31"}
    assert all("note" not in one for one in whole["documentLines"])
    partial = written(bill(lines=[line(**december), line(row=20)]))["data"]
    assert "invoicePeriod" not in partial
    assert [one.get("note") for one in partial["documentLines"]] == ["Period: from 2026-12-01 to 2026-12-31", None]


def test_changes_and_funds_carry_their_rate():
    told = written(bill(
        lines=[line(quantity=1, price="100"),
               line("Rimborso", 1, "10", 0, row=None, nature=VatNature.EXCLUDED, exemption_reason="Art. 15")],
        allowances_charges=[AllowanceCharge(Decimal("5"), reason="Sconto fedeltà"),
                            AllowanceCharge(Decimal("1"), True, vat_rate=Decimal(0))],
        funds=[SocialSecurityFund("TC02", Decimal(4), Decimal("4.00"), Decimal("100"), Decimal(22))]))["data"]
    s, z = {"id": "S", "percent": 22}, {"id": "Z", "percent": 0}
    assert told["allowanceCharges"] == [
        {"chargeIndicator": False, "allowanceChargeReason": "Sconto fedeltà", "amount": 5, "taxCategories": [s]},
        {"chargeIndicator": True, "allowanceChargeReason": "Charge", "amount": 1, "taxCategories": [z]},
        {"chargeIndicator": True, "allowanceChargeReason": "Cassa previdenziale TC02", "amount": 4,
         "taxCategories": [s]}]
    assert told["taxTotal"]["taxSubtotals"] == [taxed("21.78", "99.00"), taxed("0", "11.00", "Z", 0)]
    assert told["legalMonetaryTotal"] == {"lineExtensionAmount": money("110"), "payableAmount": money("131.78")}


@pytest.mark.parametrize("nature, category", [
    (VatNature.NOT_SUBJECT, "E"), (VatNature.NOT_TAXABLE, "K"), (VatNature.REVERSE_CHARGE_ELECTRONICS, "AE")])
def test_a_rate_of_zero_says_why(nature, category):
    told = written(bill(lines=[line(quantity=1, price="10", rate=0, nature=nature, exemption_reason="Motivo")]))["data"]
    assert told["taxTotal"]["taxSubtotals"] == [taxed("0", "10.00", category, 0, f"{nature.value} Motivo")]
    row, = told["documentLines"]
    assert row["taxTotals"][0]["taxSubtotals"] == [taxed("0", "10.00", category, 0, "Motivo")]


def test_the_tax_of_the_lines_adds_up_to_the_tax_of_the_invoice():
    told = written(bill(lines=[line(quantity=1, price="0.33", row=row) for row in (10, 20, 30)]))["data"]
    assert sum(one["taxTotals"][0]["amount"] for one in told["documentLines"]) == told["taxTotal"]["amount"] == Decimal(
        "0.22")


def test_a_price_keeps_its_decimals_and_a_stamp_is_read():
    told = written(bill(lines=[line(quantity=3, price="33.33333")], stamp_duty=Decimal("2")))["data"]
    assert told["documentLines"][0]["price"] == money("33.33333")
    assert told["note"] == "Stamp duty of 2.00 EUR: paid by the issuer, not charged here"


# ── ciò che ferma il documento ─────────────────────────────────────────────

_SMALL = [line(quantity=1, price="10")]


@pytest.mark.parametrize("changed, said", [
    ({"withholdings": [WithholdingTax(Decimal("2.00"), Decimal(20))]}, "Nessun campo dice: ritenute."),
    ({"rounding": Decimal("0.01")}, "Nessun campo dice: arrotondamento."),
    ({"document_type": DocumentType.REVERSE_CHARGE_INTERNAL}, "Lo emette il cliente"),
    ({"document_type": DocumentType.SIMPLIFIED_INVOICE}, "Una fattura semplificata"),
    ({**CREDIT, "lines": [line(quantity=-1, price="10")]}, "Gli importi di una nota si scrivono positivi"),
    ({"buyer": Party(name="Acme Inc.", vat_number="956878456", country_code="US",
                     address=Address("Main Street 1", "10001", "City", country="US"))},
     "Manca l'indirizzo elettronico del cliente"),
    ({"seller": Party(name="Acme Inc.", vat_number="956878456", country_code="US",
                      address=Address("Main Street 1", "10001", "City", country="US"))},
     "Manca l'indirizzo elettronico di chi emette"),
    ({"attachments": [Attachment("a.pdf", b"x"), Attachment("b.p7m", b"x"), Attachment("c", b"x")]},
     "La rete non prende il formato degli allegati 2, 3.")])
def test_what_has_no_field_stops_the_document(changed, said):
    with pytest.raises(ValidationError, match=r"^basware: questo documento non si può scrivere") as error:
        document_of(bill(**{"lines": _SMALL, **changed}), DocumentOptions())
    assert said in str(error.value)


def test_one_error_says_everything_that_is_wrong():
    said = refused(bill(rounding=Decimal("0.01"), attachments=[Attachment("b.p7m", b"x")],
                        withholdings=[WithholdingTax(Decimal("2.00"), Decimal(20))]))
    assert "ritenute, arrotondamento" in said and "allegati 1" in said


def test_the_files_have_names_that_a_header_can_carry():
    """«The headers must contain only US-ASCII characters»."""
    files = files_of(bill(attachments=[Attachment("disegno à 1.PDF", b"%PDF", "application/pdf"),
                                       Attachment("dati.csv", b"a;b", "text/csv", "Ore")]))
    assert [(file.filename, file.mime, file.content) for file in files] == [
        ("disegno_a_1.PDF", "application/pdf", b"%PDF"), ("dati.csv", "text/csv", b"a;b")]
    told = written(bill(attachments=[Attachment("dati.csv", b"a;b", "text/csv", "Ore")]))
    assert told["data"]["note"] == "Attachment 1: Ore" and "fileRefs" not in told


# ── ciò che si scrive in extra ─────────────────────────────────────────────


def test_the_preferences_have_the_names_of_basware():
    wanted = {"receiveFrom": {"id": "0208:0123456789", "schemeId": ISO}, "replyTo": {"id": "ap@example.it"},
              "printingPreference": "NoPrinting", "recipientNotificationPreference": "EmailWithContent",
              "isConsumerRecipient": False}
    told = written(bill(), processing_preference=wanted)
    assert told["processingPreference"] == {"sendTo": {"id": "DE136695976", "schemeId": "VAT"}, **wanted}
    assert told["data"]["accountingSupplierParty"]["endpoint"] == wanted["receiveFrom"]
    partner = written(bill(), processing_preference={"sendToServiceProvider": "ACME"})["processingPreference"]
    assert partner["sendToServiceProvider"] == "ACME"


@pytest.mark.parametrize("extra, said", [
    ({"processing_preference": "NoPrinting"}, "vuole un dizionario"),
    ({"processing_preference": {"sendTo": {"id": "x"}}}, "Il destinatario viene dal cliente"),
    ({"processing_preference": {"receiveFrom": "x"}}, r"\['receiveFrom'\] vuole"),
    ({"processing_preference": {"replyTo": {"id": "x", "scheme": "VAT"}}}, r"\['replyTo'\] vuole"),
    ({"processing_preference": {"printingPreference": "Always"}}, "uno fra PrintingAllowed, PrintingAlways"),
    ({"processing_preference": {"isConsumerRecipient": "no"}}, "True o False"),
    ({"processing_preference": {"sendToServiceProvider": " "}}, "un testo"),
    ({"processing_preference": {"sendToServiceProvider": "ACME", "printingPreference": "NoPrinting"}}, "uno solo fra"),
    ({"same_order_lines": "si"}, r"extra\['same_order_lines'\] vuole True o False")])
def test_an_option_in_the_wrong_shape_is_said(extra, said):
    with pytest.raises(ProviderConfigError, match=said):
        DocumentOptions.read(extra, "basware")


def test_the_customer_of_the_document_is_never_the_one_who_sends_it():
    """Un documento parla di chi emette e di chi riceve: gli indirizzi non si scambiano."""
    told = written(bill(seller=replace(SELLER, endpoint_id="0211:IT01234567897", endpoint_scheme="0211")))
    assert told["processingPreference"] == {
        "sendTo": {"id": "DE136695976", "schemeId": "VAT"},
        "receiveFrom": {"id": "0211:IT01234567897", "schemeId": ISO}}

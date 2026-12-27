"""La fattura in cXML, come la vogliono SAP Business Network e Coupa. L'invio sta in ``test_adapter_cxml.py``.

Gli esempi, letti il 2026-12-26, vengono da
https://docs.coupa.com/en/supplier-documentation/coupa-for-suppliers/supplier-integration-resources/cxml-examples/
(``compliant-invoice-examples/italy/italy-compliance-sample-cxml`` e
``compliant-invoice-examples/austria/at-simple-credit-note-for-backed-invoice``) e da
https://xml.cxml.org/current/InvoiceDetail.zip (``InvoiceDetailRequest-VAT.xml``).
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any
from xml.etree import ElementTree as ET

import pytest

from einvoice import (
    Address,
    AllowanceCharge,
    Attachment,
    BankAccount,
    DocumentReference,
    DocumentType,
    Invoice,
    LineItem,
    Party,
    Payment,
    PaymentMeans,
)
from einvoice.enums import VatExigibility, VatNature
from einvoice.errors import ProviderConfigError, ValidationError
from einvoice.models import ArticleCode, ManagementData, SocialSecurityFund, WithholdingTax
from einvoice.transport.adapters._cxml_networks import CoupaWriter, SapWriter
from einvoice.transport.adapters._cxml_rows import InvoiceOptions, midnight
from einvoice.variations import VariationReason

SELLER = Party(name="Officina Rossi S.r.l.", vat_number="01234567897", address=Address(
    "Via Roma 1", "10121", "Torino", "TO"), email="fatture@example.it", registration_number="TO-123456")
BUYER = Party(name="Beispiel GmbH", vat_number="DE136695976", country_code="DE", address=Address(
    "Hauptstraße 5", "10115", "Berlin", country="DE"))
ORDER = DocumentReference("order", "4500000123", date(2026, 11, 2))
CONTRACT = DocumentReference("contract", "C-5")
ORIGINAL = DocumentReference("invoice", "FT-0", date(2026, 12, 1))
CREDIT = {"document_type": DocumentType.CREDIT_NOTE, "references": [ORDER, ORIGINAL], "causale": "Reso"}
_LANG = "{http://www.w3.org/XML/1998/namespace}lang"
_HEADER = "InvoiceDetailRequestHeader"


def line(text: str = "Filtro olio", quantity: Any = 3, price: Any = "33.333", rate: Any = 22, *,
         row: int | None = 10, unit: str | None = "pz", **more: Any) -> LineItem:
    """Una riga, col numero della riga dell'ordine a cui risponde."""
    data = [ManagementData("ORDER-LINE", text=str(row))] if row else []
    return LineItem(text, Decimal(str(quantity)), Decimal(str(price)), Decimal(str(rate)), unit,
                    management_data=[*data, *more.pop("management_data", [])], **more)


def bill(**changed: Any) -> Invoice:
    """Una fattura che risponde a un ordine."""
    return Invoice(**{"number": "FT-1", "date": date(2026, 12, 20), "seller": SELLER, "buyer": BUYER,
                      "lines": [line()], "references": [ORDER], **changed})


def written(writer: type, invoice: Invoice, **options: Any) -> ET.Element:
    return writer(invoice, InvoiceOptions(**options)).request()


def refused(writer: type, invoice: Invoice, **options: Any) -> str:
    with pytest.raises(ValidationError) as error:
        written(writer, invoice, **options)
    return str(error.value)


def _facts(root: ET.Element) -> dict[str, str]:
    """Ogni testo e ogni attributo, per percorso. La lingua dei testi non conta, e una parte ha il suo ruolo."""
    found: dict[str, str] = {}

    def walk(element: ET.Element, path: str) -> None:
        contact = element.find("Contact") if element.tag == "InvoicePartner" else None
        here = f"{path}/{element.tag}" + (f"[{contact.get('role')}]" if contact is not None else "")
        found.update({f"{here}/@{name}": value for name, value in element.items() if name != _LANG})
        if (element.text or "").strip():
            found[here] = " ".join(str(element.text).split())
        for part in element:
            walk(part, here if part.tag != "IdReference" else f"{here}/{part.get('domain')}")
    walk(root, "")
    return found


def _money(root: ET.Element, path: str) -> list[Decimal]:
    return [Decimal(found.text or "") for found in root.iterfind(f"{path}/Money")]


def _extrinsics(root: ET.Element) -> dict[str, str | None]:
    return {str(one.get("name")): one.text for one in root.iterfind(f"{_HEADER}/Extrinsic")}


# ── gli esempi pubblicati ──────────────────────────────────────────────────

#: La pagina di Coupa sull'Italia, senza l'indirizzo di spedizione, che il modello non ha.
ITALIAN = """<InvoiceDetailRequest>
 <InvoiceDetailRequestHeader invoiceDate="2017-01-08T10:13:00-08:00" operation="new" purpose="standard"
  invoiceOrigin="supplier" invoiceID="IT0000001">
  <InvoiceDetailHeaderIndicator /><InvoiceDetailLineIndicator isAccountingInLine="yes" isTaxInLine="yes" />
  <InvoicePartner><Contact role="soldTo"><Name xml:lang="en-US">Customer Contact</Name><PostalAddress>
   <DeliverTo>Customer Name</DeliverTo><Street>123 City Street</Street><City>Rome</City>
   <PostalCode>00192</PostalCode><Country isoCountryCode="IT">Italy</Country></PostalAddress></Contact>
  </InvoicePartner>
  <InvoicePartner><Contact role="remitTo" addressID="remitID"><Name xml:lang="en">Remit Name</Name>
   <PostalAddress name="default"><Street>88 Coupa Street</Street><City>Florence</City>
   <PostalCode>50130</PostalCode><Country isoCountryCode="IT">Italy</Country></PostalAddress></Contact>
   <IdReference domain="taxPrefix" identifier="IT" />
   <IdReference domain="taxNumber" identifier="IT10987654321" /></InvoicePartner>
  <PaymentTerm payInNumberOfDays="30" /><Comments xml:lang="en-US" />
  <Extrinsic name="ExchangeRate">1.00</Extrinsic>
 </InvoiceDetailRequestHeader>
 <InvoiceDetailOrder>
  <InvoiceDetailOrderInfo><OrderReference><DocumentReference payloadID="3533" /></OrderReference>
   <SupplierOrderInfo orderID="A0000002" /></InvoiceDetailOrderInfo>
  <InvoiceDetailItem quantity="1" invoiceLineNumber="1"><UnitOfMeasure>EA</UnitOfMeasure>
   <UnitPrice><Money currency="EUR">100.00</Money></UnitPrice>
   <InvoiceDetailItemReference lineNumber="1"><ItemID><SupplierPartID>41U3196</SupplierPartID>
    <SupplierPartAuxiliaryID>359</SupplierPartAuxiliaryID></ItemID>
    <Description xml:lang="en-US">Supplied Things</Description></InvoiceDetailItemReference>
   <SubtotalAmount><Money currency="EUR">100.00</Money></SubtotalAmount>
   <Tax><Money currency="EUR">22.00</Money><Description xml:lang="en-GB">VAT</Description>
    <TaxDetail purpose="tax" category="vat" percentageRate="22">
     <TaxableAmount><Money currency="EUR">100.00</Money></TaxableAmount>
     <TaxAmount><Money currency="EUR">22.00</Money></TaxAmount></TaxDetail></Tax></InvoiceDetailItem>
 </InvoiceDetailOrder>
 <InvoiceDetailSummary>
  <SubtotalAmount><Money alternateAmount="100.00" alternateCurrency="EUR" currency="EUR">100.00</Money></SubtotalAmount>
  <Tax><Money alternateAmount="22.00" alternateCurrency="EUR" currency="EUR">22.00</Money>
   <Description xml:lang="en-US">Tax</Description></Tax>
  <GrossAmount><Money alternateAmount="122.00" alternateCurrency="EUR" currency="EUR">122.00</Money></GrossAmount>
  <NetAmount><Money alternateAmount="100.00" alternateCurrency="EUR" currency="EUR">100.00</Money></NetAmount>
  <DueAmount><Money alternateAmount="122.00" alternateCurrency="EUR" currency="EUR">120.00</Money></DueAmount>
 </InvoiceDetailSummary></InvoiceDetailRequest>"""


def test_the_italian_sample_of_coupa():
    """Ciò che non è come nell'esempio è scritto qui, voce per voce."""
    invoice = Invoice(
        number="IT0000001", date=date(2017, 1, 8), references=[DocumentReference("order", "3533")],
        seller=Party(name="Remit Name", vat_number="10987654321",
                     address=Address("88 Coupa Street", "50130", "Florence")),
        buyer=Party(name="Customer Contact", contact_name="Customer Name",
                    address=Address("123 City Street", "00192", "Rome")),
        lines=[line("Supplied Things", 1, 100, unit="EA", row=1, article_code="41U3196")],
        payments=[Payment(due_date=date(2017, 2, 7))])
    theirs = _facts(ET.fromstring(ITALIAN))
    ours = _facts(written(CoupaWriter, invoice, remit_to="remitID"))
    header, summary = f"/InvoiceDetailRequest/{_HEADER}", "/InvoiceDetailRequest/InvoiceDetailSummary"
    order = "/InvoiceDetailRequest/InvoiceDetailOrder"
    assert {path: (value, ours.get(path)) for path, value in theirs.items() if ours.get(path) != value} == {
        f"{header}/@invoiceDate": ("2017-01-08T10:13:00-08:00", "2017-01-08T00:00:00+01:00"),
        # Dati che il modello non ha.
        f"{header}/InvoiceDetailLineIndicator/@isAccountingInLine": ("yes", None),
        f"{header}/InvoicePartner[remitTo]/Contact/PostalAddress/@name": ("default", None),
        f"{order}/InvoiceDetailOrderInfo/SupplierOrderInfo/@orderID": ("A0000002", None),
        f"{order}/InvoiceDetailItem/InvoiceDetailItemReference/ItemID/SupplierPartAuxiliaryID": ("359", None),
        # Parole diverse.
        f"{header}/InvoicePartner[soldTo]/Contact/PostalAddress/Country": ("Italy", "Italia"),
        f"{header}/InvoicePartner[remitTo]/Contact/PostalAddress/Country": ("Italy", "Italia"),
        f"{summary}/Tax/Description": ("Tax", "VAT"),
        # Nell'esempio questi tre non tornano: la guida di cXML dice che il netto comprende l'imposta.
        f"{summary}/NetAmount/Money": ("100.00", "122.00"),
        f"{summary}/NetAmount/Money/@alternateAmount": ("100.00", "122.00"),
        f"{summary}/DueAmount/Money": ("120.00", "122.00")}
    # Le due scadenze dicono lo stesso giorno.
    assert ours[f"{header}/Extrinsic/@name"] and _extrinsics(
        written(CoupaWriter, invoice))["DueDate"] == "2017-02-07T00:00:00+01:00"


def test_the_two_orders_of_the_official_example():
    """Due ordini coi loro contratti: 30 pezzi da 130 e 50 da 20, col 10%."""
    pairs = [("25510.10.81.230", "25510.10.81.002"), ("25510.128.32.230", "25510.128.32.003")]
    invoice = bill(
        lines=[line("Calculator", 30, 130, 10, row=2, unit="EA"), line("Mousepad", 50, 20, 10, row=5, unit="EA")],
        references=[DocumentReference(kind, number, line_numbers=[place])
                    for place, pair in enumerate(pairs, start=1)
                    for kind, number in zip(("order", "contract"), pair, strict=True)])
    for writer in (SapWriter, CoupaWriter):
        request = written(writer, invoice)
        items = request.findall("InvoiceDetailOrder/InvoiceDetailItem")
        assert [(item.get("invoiceLineNumber"), item.get("quantity"), item.findtext("UnitOfMeasure"),
                 item.find("InvoiceDetailItemReference").get("lineNumber")) for item in items] == [
            ("1", "30", "EA", "2"), ("2", "50", "EA", "5")]
        assert [_money(item, "SubtotalAmount") + _money(item, "Tax") for item in items] == [[3900, 390], [1000, 100]]
        summary = request.find("InvoiceDetailSummary")
        assert _money(summary, "SubtotalAmount") + _money(summary, "Tax") + _money(summary, "NetAmount") == [
            4900, 490, 5390]
    infos = written(CoupaWriter, invoice).findall("InvoiceDetailOrder/InvoiceDetailOrderInfo")
    assert [tuple(cited.get("payloadID") for cited in info.iter("DocumentReference")) for info in infos] == pairs
    # SAP chiama l'ordine e il contratto col loro numero.
    infos = written(SapWriter, invoice).findall("InvoiceDetailOrder/InvoiceDetailOrderInfo")
    assert [(info.find("OrderIDInfo").get("orderID"), info.find("MasterAgreementIDInfo").get("agreementID"))
            for info in infos] == pairs


# ── a che cosa risponde una riga ───────────────────────────────────────────


@pytest.mark.parametrize("writer", [SapWriter, CoupaWriter])
@pytest.mark.parametrize("changed, said", [
    ({"references": []}, "Riga 1: manca l'ordine o il contratto del cliente"),
    ({"references": [ORDER, DocumentReference("order", "4500000999")]}, "Riga 1: rispondono a più di un ordine"),
    ({"references": [CONTRACT, DocumentReference("contract", "C-6")]}, "più di un ordine o contratto"),
    ({"lines": [line(row=None), line(), line(row=None)]}, "Righe 1, 3: manca il numero della riga dell'ordine"),
    ({"lines": [line(row=0), line(management_data=[ManagementData("ORDER-LINE", text="dieci")], row=None)]},
     "Righe 1, 2: manca il numero della riga dell'ordine")])
def test_a_line_that_answers_to_nothing_stops_the_invoice(writer, changed, said):
    assert said in refused(writer, bill(**changed))


def test_what_the_customer_agreed_completes_the_lines():
    loose = bill(lines=[line(row=None), line(row=None)])
    items = written(SapWriter, loose, same_order_lines=True).iter("InvoiceDetailItemReference")
    assert [item.get("lineNumber") for item in items] == ["1", "2"]
    named = bill(lines=[line(row=None, management_data=[ManagementData("NumItem", number=Decimal(20))])])
    reference, = written(SapWriter, named, order_line_data="numitem").iter("InvoiceDetailItemReference")
    assert reference.get("lineNumber") == "20"
    # Il contratto delle opzioni vale per le righe che non citano niente.
    mixed = bill(lines=[line(), line(row=None)], references=[DocumentReference("order", "45", line_numbers=[1])])
    first, second = written(CoupaWriter, mixed, contract="C-9").iter("InvoiceDetailOrderInfo")
    assert [cited.get("payloadID") for info in (first, second) for cited in info.iter("DocumentReference")] == [
        "45", "C-9"]


def test_only_sap_takes_an_invoice_without_an_order():
    """«NoOrderInformation» con l'ordine vuoto. Per Coupa «each invoice must be backed by a purchase order or a
    contract»."""
    alone = bill(references=[])
    assert "extra['without_order']" in refused(SapWriter, alone)
    request = written(SapWriter, alone, without_order=True)
    assert request.find("InvoiceDetailOrder/InvoiceDetailOrderInfo/OrderIDInfo").get("orderID") == ""
    assert _extrinsics(request)["invoiceSourceDocument"] == "NoOrderInformation"
    said = refused(CoupaWriter, alone, without_order=True)
    assert "manca l'ordine o il contratto" in said and "without_order" not in said


@pytest.mark.parametrize("references, source", [
    ([ORDER], "PurchaseOrder"), ([CONTRACT], "Contract"), ([ORDER, CONTRACT], "PurchaseOrder")])
def test_sap_is_told_what_the_invoice_comes_from(references, source):
    assert _extrinsics(written(SapWriter, bill(references=references)))["invoiceSourceDocument"] == source


# ── ciò che non si può dire ────────────────────────────────────────────────


@pytest.mark.parametrize("changed, said", [
    ({"withholdings": [WithholdingTax(Decimal(20), Decimal(20))]}, "ritenute"),
    ({"funds": [SocialSecurityFund("TC22", Decimal(4), Decimal(4), vat_rate=Decimal(22))]}, "cassa previdenziale"),
    ({"rounding": Decimal("0.01")}, "arrotondamento"), ({"split_payment": True}, "scissione dei pagamenti"),
    ({"exigibility": VatExigibility.DEFERRED}, "esigibilità differita"), ({"art73": True}, "articolo 73"),
    ({"document_type": DocumentType.ADVANCE}, "acconto"),
    ({"document_type": DocumentType.SIMPLIFIED_INVOICE}, "semplificata"),
    ({"document_type": DocumentType.REVERSE_CHARGE_INTERNAL}, "Lo emette il cliente"),
    ({"document_type": DocumentType.CREDIT_NOTE}, "Serve la fattura che rettifica"),
    ({**CREDIT, "references": [ORDER, ORIGINAL, DocumentReference("invoice", "FT-9")]}, "una sola"),
    ({**CREDIT, "lines": [line(price=-5)]}, "si scrivono positivi"),
    ({"lines": [line(unit="spanne")]}, "extra['units']")])
@pytest.mark.parametrize("writer", [SapWriter, CoupaWriter])
def test_what_has_no_field_stops_the_invoice(writer, changed, said):
    assert said in refused(writer, bill(**changed))


def test_one_error_says_everything_that_is_wrong():
    said = refused(SapWriter, bill(references=[], split_payment=True, rounding=Decimal("0.01"),
                                   lines=[line(unit="spanne")]))
    assert all(words in said for words in ("arrotondamento, scissione", "manca l'ordine", "unità di misura"))


@pytest.mark.parametrize("changed, said", [
    ({"document_type": DocumentType.DEBIT_NOTE, "references": [ORDER, ORIGINAL]}, "nota di debito"),
    ({**CREDIT, "causale": None}, "motivo della nota di credito"),
    ({**CREDIT, "references": [ORDER, DocumentReference("invoice", "FT-0")]}, "serve anche la data"),
    ({"lines": [line(discounts=[AllowanceCharge(Decimal(1))])]}, "prezzo già scontato"),
    ({"allowances_charges": [AllowanceCharge(Decimal(1), vat_rate=Decimal(22))]}, "di testata"),
    ({"currency": "USD"}, "La valuta non è quella del paese")])
def test_what_only_coupa_does_not_take(changed, said):
    assert said in refused(CoupaWriter, bill(**changed))
    assert "causale" in changed or "references" in changed or written(SapWriter, bill(**changed)) is not None


# ── note di credito e di debito ────────────────────────────────────────────


def test_a_credit_note_for_sap():
    """«Line-item credit memos»: importi negativi, quantità positiva, niente termini di pagamento."""
    request = written(SapWriter, bill(**CREDIT, payments=[Payment(due_date=date(2027, 1, 19))]))
    header = request.find(_HEADER)
    assert (header.get("purpose"), header.find("PaymentTerm")) == ("lineLevelCreditMemo", None)
    assert header.find("InvoiceIDInfo").attrib == {"invoiceID": "FT-0", "invoiceDate": "2026-12-01T00:00:00+01:00"}
    assert header.find("InvoiceDetailLineIndicator").attrib == {"isTaxInLine": "yes"}
    item = request.find("InvoiceDetailOrder/InvoiceDetailItem")
    assert (item.get("quantity"), _money(item, "UnitPrice"), _money(item, "NetAmount")) == (
        "3", [Decimal("-33.333")], [-122])
    summary = request.find("InvoiceDetailSummary")
    assert [_money(summary, name) for name in ("SubtotalAmount", "Tax", "NetAmount", "DueAmount")] == [
        [-100], [-22], [-122], [-122]]
    assert "due 2027-01-19" in header.findtext("Comments")


@pytest.mark.parametrize("changed, purpose", [
    ({**CREDIT, "variation": VariationReason.CONTRACTUAL_DISCOUNT}, "lineLevelCreditMemo"),
    ({"document_type": DocumentType.DEBIT_NOTE, "references": [ORDER, ORIGINAL]}, "lineLevelDebitMemo")])
def test_a_note_that_changes_the_price_says_so(changed, purpose):
    header = written(SapWriter, bill(**changed)).find(_HEADER)
    assert header.get("purpose") == purpose
    assert header.find("InvoiceDetailLineIndicator").get("isPriceAdjustmentInLine") == "yes"


def test_a_credit_note_for_coupa():
    """I campi dell'esempio austriaco: la fattura originale tre volte, e il motivo."""
    request = written(CoupaWriter, bill(**CREDIT))
    header = request.find(_HEADER)
    assert (header.get("purpose"), header.find("DocumentReference").get("payloadID")) == ("creditMemo", "FT-0")
    custom = [one.find("IdReference") for one in header.iterfind("Extrinsic[@name='CustomFields']")]
    assert [(one.get("identifier"), one.get("domain"), one.findtext("Description")) for one in custom] == [
        ("original_invoice_date", "CustomField", "2026-12-01T00:00:00+01:00"),
        ("original_invoice", "CustomField", "FT-0")]
    assert _extrinsics(request)["CreditReason"] == "Reso"
    item = request.find("InvoiceDetailOrder/InvoiceDetailItem")
    assert (item.get("quantity"), _money(item, "UnitPrice"), _money(item, "SubtotalAmount")) == (
        "3", [Decimal("-33.333")], [-100])


# ── importi ────────────────────────────────────────────────────────────────


def test_the_tax_of_the_lines_adds_up_to_the_tax_of_the_invoice():
    """Tre righe da dieci centesimi: due di imposta ciascuna farebbero sei, e l'imposta è sette."""
    request = written(CoupaWriter, bill(lines=[line(quantity=1, price="0.10") for _again in range(3)]))
    taxes = [_money(item, "Tax")[0] for item in request.iter("InvoiceDetailItem")]
    assert taxes == [Decimal("0.02"), Decimal("0.02"), Decimal("0.03")]
    assert [sum(taxes)] == _money(request.find("InvoiceDetailSummary"), "Tax") == [Decimal("0.07")]


def test_the_discounts_of_a_line_are_one_by_one_for_sap():
    changes = [AllowanceCharge(Decimal(20), percent=Decimal(10)), AllowanceCharge(Decimal(5), True, reason="Trasporto")]
    item = written(SapWriter, bill(lines=[line(quantity=10, price=20, discounts=changes)])).find(
        "InvoiceDetailOrder/InvoiceDetailItem")
    modifications = item.findall("InvoiceItemModifications/Modification")
    assert [(one.find("ModificationDetail").get("name"), one.findtext("ModificationDetail/Description"))
            for one in modifications] == [("Allowance", "10%"), ("Charge", "Trasporto")]
    assert [_money(one, "AdditionalDeduction/DeductionAmount") + _money(one, "AdditionalCost")
            for one in modifications] == [[20], [5]]
    assert [_money(item, name)[0] for name in (
        "SubtotalAmount", "TotalCharges", "TotalAllowances", "TotalAmountWithoutTax", "NetAmount")] == [
        200, 5, 20, 185, Decimal("225.70")]


def test_a_discount_on_the_whole_invoice_moves_the_tax_to_the_summary():
    changes = [AllowanceCharge(Decimal(10), vat_rate=Decimal(22), reason="Fedeltà")]
    request = written(SapWriter, bill(allowances_charges=changes))
    assert request.find(f"{_HEADER}/InvoiceDetailLineIndicator").attrib == {}
    assert next(request.iter("InvoiceDetailItem")).find("Tax") is None
    summary = request.find("InvoiceDetailSummary")
    assert [_money(summary, name)[0] for name in ("SubtotalAmount", "Tax", "TotalAmountWithoutTax", "NetAmount")] == [
        100, Decimal("19.80"), 90, Decimal("109.80")]
    assert summary.findtext("InvoiceHeaderModifications/Modification/ModificationDetail/Description") == "Fedeltà"
    two = bill(allowances_charges=changes, lines=[line(), line(rate=10)])
    assert "vanno portati sulle righe" in refused(SapWriter, two)


@pytest.mark.parametrize("nature, detail", [(VatNature.EXEMPT, "exempt"), (VatNature.NOT_TAXABLE_EXPORT, "exempt"),
                                            (VatNature.REVERSE_CHARGE, "zeroRated")])
def test_a_rate_of_zero_says_why(nature, detail):
    invoice = bill(lines=[line(rate=0, nature=nature, exemption_reason="Art. 10, n. 18")])
    for writer, attributes in ((SapWriter, {"category": "vat", "exemptDetail": detail}),
                               (CoupaWriter, {"category": "VAT Exempt"})):
        found = written(writer, invoice).find("InvoiceDetailOrder/InvoiceDetailItem/Tax/TaxDetail")
        assert found.attrib == {"purpose": "tax", "percentageRate": "0", **attributes}
        assert "Art. 10" in found.findtext("Description")


def test_a_returned_line_has_a_negative_price_and_a_positive_quantity():
    request = written(CoupaWriter, bill(lines=[line(), line(quantity=-1, price=10)]))
    item = request.findall("InvoiceDetailOrder/InvoiceDetailItem")[1]
    assert (item.get("quantity"), _money(item, "UnitPrice"), _money(item, "SubtotalAmount")) == ("1", [-10], [-10])


# ── il resto della fattura ─────────────────────────────────────────────────


def test_the_delivery_notes_of_an_invoice():
    """Una riga cita il suo DDT, che è anche la data dell'operazione. Con più d'uno si leggono nei commenti."""
    notes = [DocumentReference("ddt", "DDT-7", date(2026, 12, 11)), DocumentReference("ddt", "DDT-8")]
    request = written(SapWriter, bill(references=[ORDER, notes[0]]))
    item = request.find("InvoiceDetailOrder/InvoiceDetailItem")
    assert item.find("ShipNoticeIDInfo").attrib == {
        "shipNoticeID": "DDT-7", "shipNoticeDate": "2026-12-11T00:00:00+01:00"}
    assert {tax.get("taxPointDate") for tax in request.iter("TaxDetail")} == {"2026-12-11T00:00:00+01:00"}
    assert _extrinsics(written(CoupaWriter, bill(references=[ORDER, notes[0]])))["DateOfSupply"] == (
        "2026-12-11T00:00:00+01:00")
    request = written(SapWriter, bill(references=[ORDER, *notes]))
    assert request.find(".//ShipNoticeIDInfo") is None
    assert "Delivery note: DDT-7 of 2026-12-11\nDelivery note: DDT-8" in request.findtext(f"{_HEADER}/Comments")


def test_what_has_no_field_and_moves_no_money_is_a_comment():
    account = BankAccount("IT60 X054 2811 1010 0000 0123 456", "Banca Prova", "Officina Rossi", "BPROIT22")
    invoice = bill(
        causale="Dicembre", buyer_reference="CDC-9", stamp_duty=Decimal(2), references=[ORDER, ORIGINAL],
        payments=[Payment(PaymentMeans.SEPA_DD, Decimal(22), date(2027, 1, 1)),
                  Payment(amount=Decimal(100), due_date=date(2027, 2, 1), account=account)],
        lines=[line(article_code="FO-1", article_codes=[ArticleCode("OE", "11 42")])])
    request = written(CoupaWriter, invoice)
    assert request.findtext(f"{_HEADER}/Comments").splitlines() == [
        "Dicembre", "Buyer reference: CDC-9", "Related invoice: FT-0 of 2026-12-01",
        "Payment 1: 22.00 EUR, due 2027-01-01, by SEPA direct debit",
        "Payment 2: 100.00 EUR, due 2027-02-01, account IT60X0542811101000000123456, BIC BPROIT22, "
        "holder Officina Rossi, bank Banca Prova",
        "Stamp duty of 2.00 EUR: paid by the issuer, not charged here"]
    assert request.findtext("InvoiceDetailOrder/InvoiceDetailItem/Comments") == "OE: 11 42"
    # SAP ha un campo per il conto e uno per il bollo.
    request = written(SapWriter, invoice)
    bank = next(one for one in request.iter("InvoicePartner") if one.find("Contact").get("role") == "wireReceivingBank")
    assert {one.get("domain"): one.get("identifier") for one in bank.iterfind("IdReference")} == {
        "swiftID": "BPROIT22", "ibanID": "IT60X0542811101000000123456", "accountName": "Officina Rossi"}
    duty = request.find(f"{_HEADER}/Extrinsic[@name='stampDuty']/Money")
    assert (duty.get("currency"), duty.text) == ("EUR", "2.00")
    assert "Stamp duty" not in request.findtext(f"{_HEADER}/Comments")


def test_who_is_who_for_sap():
    """«The supplier's VAT ID is always required. The buyer's VAT ID is required for intra-European Union
    transactions.»"""
    request = written(SapWriter, bill(), remit_to="RT-1", bill_to="BT-1", extrinsics={"costCenter": "77"})
    contacts = {one.find("Contact").get("role"): one for one in request.iter("InvoicePartner")}
    assert {role: one.find("Contact").get("addressID") for role, one in contacts.items()} == {
        "from": None, "soldTo": None, "billTo": "BT-1", "remitTo": "RT-1"}
    assert contacts["from"].find("IdReference").attrib == {"identifier": "IT01234567897", "domain": "vatID"}
    assert {name: value for name, value in _extrinsics(request).items() if name != "invoiceSourceDocument"} == {
        "supplierVatID": "IT01234567897", "buyerVatID": "DE136695976", "supplierCommercialIdentifier": "TO-123456",
        "costCenter": "77"}


def test_a_seller_outside_the_vat_system():
    """Chi vende dagli Stati Uniti ha un identificativo federale e un'imposta sulle vendite."""
    seller = Party(name="Acme Inc.", country_code="US", vat_number="12-3456789",
                   address=Address("1 Main St", "94089", "Sunnyvale", "CA", "US"))
    request = written(SapWriter, bill(seller=seller, currency="USD", lines=[line(unit="EA")]))
    partner = next(request.iter("InvoicePartner"))
    assert partner.find("IdReference").attrib == {"identifier": "123456789", "domain": "federalTaxID"}
    assert "supplierVatID" not in _extrinsics(request)
    assert request.find(_HEADER).get("invoiceDate") == "2026-12-20T00:00:00-05:00"
    tax = request.find("InvoiceDetailSummary/Tax")
    assert (tax.findtext("Description"), tax.find("TaxDetail").get("category")) == ("Sales tax", "sales")


def test_coupa_does_not_take_three_signs():
    request = written(CoupaWriter, bill(lines=[line("Filtro™ ® ©")]))
    assert next(request.iter("InvoiceDetailItemReference")).findtext("Description") == "Filtro(TM) (R) (C)"


def test_the_unit_of_the_order_and_the_length_of_a_description():
    item = next(written(SapWriter, bill(), units={"PZ": "EA"}).iter("InvoiceDetailItem"))
    assert item.findtext("UnitOfMeasure") == "EA"
    assert next(written(SapWriter, bill()).iter("InvoiceDetailItem")).findtext("UnitOfMeasure") == "H87"
    assert "1000 caratteri" in refused(SapWriter, bill(lines=[line("x" * 1001)]))


@pytest.mark.parametrize("country, day, said", [
    ("IT", date(2026, 7, 1), "2026-07-01T00:00:00+02:00"), ("GB", date(2026, 12, 1), "2026-12-01T00:00:00+00:00"),
    ("FI", date(2026, 7, 1), "2026-07-01T00:00:00+03:00"), ("US", date(2026, 7, 1), "2026-07-01T00:00:00-05:00")])
def test_a_day_is_an_instant_with_its_offset(country, day, said):
    assert midnight(day, country) == said


def test_the_names_of_the_attachments_pass_everywhere():
    """«70 seven-bit characters», coi soli segni che SAP ammette; due file non hanno lo stesso nome."""
    files = [Attachment("Fattura n° 1 – più.pdf", b"a", "application/pdf"),
             Attachment("Fattura n° 1 – più.pdf", b"b", "application/pdf"), Attachment("x" * 90 + ".xml", b"c", "?"),
             Attachment("发票", b"d")]
    writer = SapWriter(bill(attachments=files), InvoiceOptions())
    assert [(part.filename, part.mime) for part in writer.files] == [
        ("Fattura_n_1_piu.pdf", "application/pdf"), ("Fattura_n_1_piu-2.pdf", "application/pdf"),
        ("x" * 66 + ".xml", "application/octet-stream"), ("file-4", "application/octet-stream")]
    cited = [url.text for url in writer.request().iterfind(f"{_HEADER}/Comments/Attachment/URL")]
    assert cited == [f"cid:{part.filename}@einvoice" for part in writer.files]


@pytest.mark.parametrize("extra, said", [
    ({"same_order_lines": "si"}, "True o False"), ({"units": "EA"}, "un dizionario"),
    ({"extrinsics": ["x"]}, "un dizionario")])
def test_an_option_in_the_wrong_shape_is_said(extra, said):
    with pytest.raises(ProviderConfigError, match=said):
        InvoiceOptions.read(extra, "Coupa")

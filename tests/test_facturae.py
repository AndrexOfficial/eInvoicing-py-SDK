"""Facturae 3.2.2: every file the renderer writes passes the official schema,
and reading it back gives the same invoice.

The schema (``tests/schemas/facturae``, see the README there) is the judge that
does not share the renderer's mistakes; the round trip is the judge of what
the parser keeps. Both run on a matrix built from the fields of the model and
of :class:`FacturaeDetails`, one optional block at a time.
"""
from __future__ import annotations

import dataclasses
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from lxml import etree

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
    VatNature,
    WithholdingTax,
    compare_declared_totals,
    detect_standard,
    parse_invoice,
    parse_invoices,
    renderer_for_country,
)
from einvoice.errors import RenderError, ValidationError
from einvoice.formats.facturae import (
    CORRECTION_REASONS,
    AdministrativeCentre,
    FacturaeCorrection,
    FacturaeDetails,
    FacturaeRenderer,
    build_facturae_xml,
    facturae_totals,
)
from einvoice.formats.facturae_read import (
    compare_facturae_totals,
    parse_facturae_xml,
    read_facturae,
)

SCHEMAS = Path(__file__).parent / "schemas" / "facturae"
FE = "{http://www.facturae.gob.es/formato/Versiones/Facturaev3_2_2.xml}"


def _schema(name: str) -> etree.XMLSchema:
    source = (SCHEMAS / name).read_text(encoding="utf-8-sig").replace(
        "http://www.w3.org/TR/xmldsig-core/xmldsig-core-schema.xsd",
        (SCHEMAS / "xmldsig-core-schema.xsd").as_uri())
    parser = etree.XMLParser(load_dtd=False, no_network=True, resolve_entities=False)
    return etree.XMLSchema(etree.fromstring(source.encode("utf-8"), parser,
                                            base_url=SCHEMAS.as_uri() + "/"))


SCHEMA = _schema("Facturaev3_2_2.xsd")
SCHEMA_321 = _schema("Facturaev3_2_1.xsd")


def assert_valid(xml: bytes) -> etree._Element:
    doc = etree.fromstring(xml)
    if not SCHEMA.validate(doc):
        errors = "\n".join(f"  riga {e.line}: {e.message}" for e in SCHEMA.error_log)
        pytest.fail(f"Facturae non conforme allo schema 3.2.2:\n{errors}")
    return doc


SELLER = Party(name="Restaurante El Sol S.L.", vat_number="B12345674", country_code="ES",
               address=Address("Calle Mayor 1", "28013", "Madrid", "Madrid", "ES"),
               email="facturas@elsol.example", phone="+34910000000")
BUYER = Party(name="Ayuntamiento de Ejemplo", vat_number="P2800000J", country_code="ES",
              address=Address("Plaza Mayor 1", "28005", "Madrid", "Madrid", "ES"))
IBAN = BankAccount("ES9121000418450200051332", bic="CAIXESBBXXX")


def _invoice(**kw) -> Invoice:
    base = {
        "number": "157", "date": date(2026, 11, 30), "seller": SELLER, "buyer": BUYER,
        "lines": [LineItem("Menú del día", 10, Decimal("12.50"), 10, unit_of_measure="C62"),
               LineItem("Vino de la casa", 2, Decimal("8"), 21)],
        "payments": [Payment(PaymentMeans.BANK_TRANSFER, amount=Decimal("156.86"),
                          due_date=date(2026, 12, 30), account=IBAN)],
    }
    base.update(kw)
    return Invoice(**base)


FACE = {"accounting_office": "L01280796", "managing_body": "L01280796",
            "processing_unit": "L01280796"}


def _details(**kw) -> FacturaeDetails:
    return FacturaeDetails.for_face(**FACE, **kw)


# ── the schema ─────────────────────────────────────────────────────────────


def _credit_note() -> tuple[Invoice, FacturaeDetails]:
    note = _invoice(
        number="R-12", document_type=DocumentType.CREDIT_NOTE, payments=[],
        lines=[LineItem("Menú del día", 2, Decimal("12.50"), 10)],
        references=[DocumentReference(kind="invoice", doc_id="157", date=date(2026, 11, 30))])
    return note, _details(correction=FacturaeCorrection(
        reason="83", period_start=date(2026, 11, 1), period_end=date(2026, 11, 30)))


MATRIX = {
    "minimal": lambda: (_invoice(payments=[]), FacturaeDetails()),
    "face": lambda: (_invoice(), _details(series="2026", file_reference="EXP-2026/77")),
    "individual_buyer": lambda: (_invoice(buyer=Party(
        first_name="Lucía", last_name="García", vat_number="12345678Z", country_code="ES",
        address=Address("Calle Sol 2", "41001", "Sevilla", "Sevilla", "ES"))), FacturaeDetails()),
    "eu_buyer": lambda: (_invoice(buyer=Party(
        name="Trattoria Roma S.r.l.", vat_number="07643520567", country_code="IT",
        address=Address("Via Roma 1", "20100", "Milano", "MI", "IT"))), FacturaeDetails()),
    "non_eu_buyer_no_province": lambda: (_invoice(buyer=Party(
        name="Acme Inc.", vat_number="123456789", country_code="US",
        address=Address("1 Main St", "94105", "San Francisco", None, "US"))), FacturaeDetails()),
    "credit_note": _credit_note,
    "debit_note": lambda: (_invoice(
        number="D-3", document_type=DocumentType.DEBIT_NOTE, payments=[],
        references=[DocumentReference(kind="invoice", doc_id="157", date=date(2026, 11, 30))]),
        _details(correction=FacturaeCorrection(
            reason="11", period_start=date(2026, 10, 1), period_end=date(2026, 12, 31),
            additional_reason="IVA aplicado al 10% en lugar del 21%"))),
    "simplified": lambda: (_invoice(document_type=DocumentType.SIMPLIFIED_INVOICE, payments=[]),
                           FacturaeDetails()),
    "equivalence_surcharge": lambda: (_invoice(payments=[]), FacturaeDetails(equivalence_surcharge=True)),
    "withholding": lambda: (_invoice(
        lines=[LineItem("Asesoría", 1, Decimal("1000"), 21)], payments=[],
        withholdings=[WithholdingTax(amount=Decimal("150.00"), rate=Decimal("15"))]),
        FacturaeDetails()),
    "discounts_and_charges": lambda: (_invoice(
        payments=[],
        lines=[LineItem("Menú del día", 10, Decimal("12.50"), 10, discounts=[
            AllowanceCharge(Decimal("5"), reason="Promoción"),
            AllowanceCharge(Decimal("2"), is_charge=True, reason="Terraza")])],
        allowances_charges=[AllowanceCharge(Decimal("3"), vat_rate=Decimal("10"),
                                            reason="Pronto pago")]), FacturaeDetails()),
    "exempt_and_not_subject": lambda: (_invoice(payments=[], lines=[
        LineItem("Curso", 1, Decimal("200"), 0, nature=VatNature.EXEMPT,
                 exemption_reason="Exenta art. 20.Uno.9º Ley 37/1992"),
        LineItem("Indemnización", 1, Decimal("50"), 0, nature=VatNature.NOT_SUBJECT),
        LineItem("Chatarra", 1, Decimal("80"), 0, nature=VatNature.REVERSE_CHARGE_OTHER)]),
        FacturaeDetails()),
    "references_and_periods": lambda: (_invoice(
        payments=[], causale="Servicio de catering noviembre",
        references=[DocumentReference(kind="order", doc_id="PED-9"),
                    DocumentReference(kind="contract", doc_id="CTR-2026-1"),
                    DocumentReference(kind="ddt", doc_id="ALB-1", date=date(2026, 11, 3),
                                      line_numbers=[1])],
        lines=[LineItem("Catering", 1, Decimal("100"), 10, period_start=date(2026, 11, 1),
                        period_end=date(2026, 11, 30), article_code="CAT-01"),
               LineItem("Transporte", 1, Decimal("20"), 21, period_start=date(2026, 11, 3))]),
        FacturaeDetails(legal_literals=["Inscrita en el Registro Mercantil de Madrid"])),
    "attachments_and_terms": lambda: (_invoice(
        # Facturae has no file name for an attachment: the reader names it
        # «allegato-N.<format>», so the fixture already does (the loss is
        # tested on its own below).
        attachments=[Attachment("allegato-1.pdf", b"%PDF-1.4 x", "application/pdf", "Detalle")],
        payment_terms_note="Pago a 30 días"), FacturaeDetails()),
    "cash_and_card": lambda: (_invoice(payments=[
        Payment(PaymentMeans.CASH, amount=Decimal("100"), due_date=date(2026, 11, 30)),
        Payment(PaymentMeans.CARD, amount=Decimal("56.86"), due_date=date(2026, 11, 30))]),
        FacturaeDetails()),
    "igic": lambda: (_invoice(payments=[], lines=[LineItem("Menú", 1, Decimal("20"), 7)]),
                     FacturaeDetails(tax_type="03")),
    "trade_name_sole_trader": lambda: (_invoice(seller=dataclasses.replace(
        SELLER, name=None, first_name="Juan", last_name="Pérez Gómez", vat_number="12345678Z")),
        FacturaeDetails()),
}


@pytest.mark.parametrize("case", sorted(MATRIX))
def test_every_facturae_the_renderer_writes_passes_the_official_schema(case):
    invoice, details = MATRIX[case]()
    assert_valid(build_facturae_xml(invoice, details))


@pytest.mark.parametrize("case", sorted(MATRIX))
def test_facturae_comes_back_the_same(case):
    """Render → read → render: the second file is the first, byte for byte, and
    the invoice and its Spanish details survive field by field."""
    invoice, details = MATRIX[case]()
    xml = build_facturae_xml(invoice, details)
    assert_valid(xml)
    doc = read_facturae(xml)[0]
    assert doc.version == "3.2.2"
    for f in dataclasses.fields(invoice):
        assert getattr(doc.invoice, f.name) == getattr(invoice, f.name), f.name
    for f in dataclasses.fields(details):
        assert getattr(doc.details, f.name) == getattr(details, f.name), f.name
    assert build_facturae_xml(doc.invoice, doc.details) == xml


# ── the arithmetic ─────────────────────────────────────────────────────────


def _total(doc: etree._Element, tag: str) -> Decimal:
    return Decimal(doc.findtext(f"Invoices/Invoice/InvoiceTotals/{tag}"))


def test_totals_follow_the_facturae_formulas():
    invoice, details = MATRIX["discounts_and_charges"]()
    doc = assert_valid(build_facturae_xml(invoice, details))
    gross, disc = _total(doc, "TotalGrossAmount"), _total(doc, "TotalGeneralDiscounts")
    before = _total(doc, "TotalGrossAmountBeforeTaxes")
    assert before == gross - disc
    taxes = sum(Decimal(t.findtext("TaxAmount/TotalAmount"))
                for t in doc.findall("Invoices/Invoice/TaxesOutputs/Tax"))
    assert _total(doc, "TotalTaxOutputs") == taxes
    assert _total(doc, "InvoiceTotal") == before + taxes == invoice.total_document()
    assert doc.findtext("FileHeader/Batch/TotalInvoicesAmount/TotalAmount") == \
        doc.findtext("Invoices/Invoice/InvoiceTotals/InvoiceTotal")


def test_the_equivalence_surcharge_is_charged_at_the_statutory_rate_and_counted_as_tax():
    """Art. 161 Ley 37/1992: 1,4 % on the 10 % rate, 5,2 % on the 21 % rate; the
    surcharge is part of TotalTaxOutputs and of the invoice total."""
    invoice, details = MATRIX["equivalence_surcharge"]()
    doc = assert_valid(build_facturae_xml(invoice, details))
    taxes = {t.findtext("TaxRate"): t for t in doc.findall("Invoices/Invoice/TaxesOutputs/Tax")}
    assert taxes["10.00"].findtext("EquivalenceSurcharge") == "1.40"
    assert taxes["10.00"].findtext("EquivalenceSurchargeAmount/TotalAmount") == "1.75"
    assert taxes["21.00"].findtext("EquivalenceSurcharge") == "5.20"
    assert taxes["21.00"].findtext("EquivalenceSurchargeAmount/TotalAmount") == "0.83"
    totals = facturae_totals(invoice, details)
    assert totals.surcharge == Decimal("2.58")
    assert _total(doc, "TotalTaxOutputs") == invoice.tax_total() + Decimal("2.58")
    assert _total(doc, "InvoiceTotal") == invoice.total_document() + Decimal("2.58")


def test_a_rate_with_no_statutory_surcharge_is_refused_not_guessed():
    invoice = _invoice(payments=[], lines=[LineItem("Pan", 1, Decimal("1"), 5)])
    with pytest.raises(ValidationError, match="surcharge_rates"):
        build_facturae_xml(invoice, FacturaeDetails(equivalence_surcharge=True))
    xml = build_facturae_xml(invoice, FacturaeDetails(
        equivalence_surcharge=True, surcharge_rates={Decimal("5"): Decimal("0.62")}))
    assert b"<EquivalenceSurcharge>0.62</EquivalenceSurcharge>" in xml


def test_the_withholding_is_deducted_from_the_invoice_total():
    invoice, details = MATRIX["withholding"]()
    doc = assert_valid(build_facturae_xml(invoice, details))
    tax = doc.find("Invoices/Invoice/TaxesWithheld/Tax")
    assert tax.findtext("TaxTypeCode") == "04"
    assert tax.findtext("TaxableBase/TotalAmount") == "1000.00"
    assert _total(doc, "TotalTaxesWithheld") == Decimal("150.00")
    assert _total(doc, "InvoiceTotal") == invoice.total_payable() == Decimal("1060.00")


def test_a_withholding_that_is_not_base_times_rate_is_refused():
    invoice = _invoice(lines=[LineItem("Asesoría", 1, Decimal("1000"), 21)], payments=[],
                       withholdings=[WithholdingTax(amount=Decimal("100"), rate=Decimal("15"))])
    with pytest.raises(ValidationError, match="withholding_base"):
        build_facturae_xml(invoice)
    build_facturae_xml(invoice, FacturaeDetails(withholding_base=Decimal("666.67")))


def test_a_credit_note_by_differences_carries_negative_amounts_and_the_corrective_block():
    note, details = _credit_note()
    doc = assert_valid(build_facturae_xml(note, details))
    header = doc.find("Invoices/Invoice/InvoiceHeader")
    assert header.findtext("InvoiceClass") == "OR"
    cor = header.find("Corrective")
    assert cor.findtext("InvoiceNumber") == "157"
    assert cor.findtext("InvoiceIssueDate") == "2026-11-30"
    assert cor.findtext("ReasonCode") == "83"
    assert cor.findtext("ReasonDescription") == CORRECTION_REASONS["83"]
    assert cor.findtext("CorrectionMethod") == "02"
    line = doc.find("Invoices/Invoice/Items/InvoiceLine")
    assert line.findtext("Quantity") == "-2"
    assert line.findtext("GrossAmount") == "-25.00"
    assert _total(doc, "InvoiceTotal") == Decimal("-27.50")
    assert doc.find("Invoices/Invoice/PaymentDetails") is None
    # The model keeps positive amounts: reading the file back restores them.
    back = parse_facturae_xml(build_facturae_xml(note, details))
    assert back.document_type is DocumentType.CREDIT_NOTE
    assert back.lines[0].quantity == 2 and back.total_document() == Decimal("27.50")


def test_a_full_restatement_keeps_positive_amounts():
    note, _ = _credit_note()
    details = _details(correction=FacturaeCorrection(
        reason="10", period_start=date(2026, 11, 1), period_end=date(2026, 11, 30), method="01"))
    doc = assert_valid(build_facturae_xml(note, details))
    assert doc.findtext("Invoices/Invoice/Items/InvoiceLine/Quantity") == "2"


# ── what is refused ────────────────────────────────────────────────────────


def test_a_correction_without_its_data_is_refused():
    note, _ = _credit_note()
    with pytest.raises(ValidationError, match="correction"):
        build_facturae_xml(note, FacturaeDetails())


def test_methods_01_and_02_need_the_corrected_invoice_number_and_date():
    note, details = _credit_note()
    note.references = [DocumentReference(kind="invoice", doc_id="157")]
    with pytest.raises(ValidationError, match="data della fattura"):
        build_facturae_xml(note, details)


def test_face_needs_the_three_dir3_units():
    with pytest.raises(ValidationError, match="unidad tramitadora"):
        build_facturae_xml(_invoice(), FacturaeDetails(centres=[
            AdministrativeCentre("L01280796", "01"), AdministrativeCentre("L01280796", "02")]))


def test_a_transfer_without_iban_is_refused():
    with pytest.raises(ValidationError, match="IBAN"):
        build_facturae_xml(_invoice(payments=[Payment(PaymentMeans.BANK_TRANSFER)]))


def test_a_spanish_address_needs_its_province():
    buyer = dataclasses.replace(BUYER, address=Address("Plaza Mayor 1", "28005", "Madrid", None, "ES"))
    with pytest.raises(ValidationError, match="provincia"):
        build_facturae_xml(_invoice(buyer=buyer, payments=[]))


def test_a_field_longer_than_the_schema_is_refused_not_truncated():
    seller = dataclasses.replace(SELLER, name="X" * 81)
    with pytest.raises(ValidationError, match="80"):
        build_facturae_xml(_invoice(seller=seller, payments=[]))


@pytest.mark.parametrize("field,value", [
    ("stamp_duty", Decimal("2")), ("rounding", Decimal("0.01")), ("split_payment", True),
])
def test_italian_blocks_are_refused_instead_of_dropped(field, value):
    with pytest.raises(RenderError, match="istituto italiano"):
        build_facturae_xml(_invoice(payments=[], **{field: value}))


def test_a_foreign_currency_is_refused():
    with pytest.raises(ValidationError, match="EUR"):
        build_facturae_xml(_invoice(payments=[], currency="USD"))


def test_the_tax_id_is_prefixed_only_in_an_intra_community_operation():
    domestic = assert_valid(build_facturae_xml(_invoice(payments=[])))
    ids = [e.text for e in domestic.iter("TaxIdentificationNumber")]
    assert ids == ["B12345674", "P2800000J"]
    intra, _ = MATRIX["eu_buyer"]()
    doc = assert_valid(build_facturae_xml(intra))
    assert [e.text for e in doc.iter("TaxIdentificationNumber")] == ["ESB12345674", "IT07643520567"]
    assert [e.text for e in doc.iter("ResidenceTypeCode")] == ["R", "U"]


def test_a_natural_person_is_written_as_an_individual():
    invoice, details = MATRIX["trade_name_sole_trader"]()
    doc = assert_valid(build_facturae_xml(invoice, details))
    seller = doc.find("Parties/SellerParty")
    assert seller.findtext("TaxIdentification/PersonTypeCode") == "F"
    assert seller.findtext("Individual/FirstSurname") == "Pérez Gómez"


# ── reading ────────────────────────────────────────────────────────────────


FACE_SAMPLE = SCHEMAS / "face-factura-prueba-v1-2-0.xsig"


def test_the_official_face_sample_is_read_and_its_lost_tax_is_visible():
    """FACe's own signed 3.2.1 sample: one line with IVA 18 % and IPSI 3 % plus
    a surcharge. The model has one rate per line, so the IPSI is not read — and
    compare_declared_totals shows exactly that difference instead of hiding it."""
    xml = FACE_SAMPLE.read_bytes()
    assert SCHEMA_321.validate(etree.fromstring(xml))
    assert detect_standard(xml) == "facturae"
    doc = read_facturae(xml)[0]
    assert doc.version == "3.2.1"
    inv = doc.invoice
    assert (inv.number, doc.details.series) == ("2", "PACOP")
    assert inv.seller.first_name == "Emisor" and inv.seller.vat_number == "12345678Z"
    assert inv.buyer.name and inv.buyer.vat_number == "B12345674"
    line = inv.lines[0]
    assert (line.quantity, line.unit_price, line.vat_rate) == (4, Decimal("300"), Decimal("18"))
    assert [d.amount for d in line.discounts] == [Decimal("36"), Decimal("48")]
    assert inv.allowances_charges[0].vat_rate == Decimal("18")
    assert any("imposte indirette" in w for w in doc.warnings)
    result = compare_declared_totals(xml)
    assert result["declared"] == Decimal("1384.58")
    assert result["difference"] == Decimal("69.81")   # the IPSI and its surcharge


def test_parse_invoice_and_parse_invoices_detect_facturae():
    invoice, details = MATRIX["face"]()
    xml = build_facturae_xml(invoice, details)
    assert parse_invoice(xml).number == "157"
    assert [i.number for i in parse_invoices(xml)] == ["157"]
    assert compare_declared_totals(xml)["difference"] == Decimal("0.00")
    assert compare_facturae_totals(xml)["computed"] == Decimal("156.86")


def test_a_batch_is_read_whole_and_never_truncated():
    invoice, _ = MATRIX["minimal"]()
    xml = build_facturae_xml(invoice)
    root = etree.fromstring(xml)
    invoices = root.find("Invoices")
    second = etree.fromstring(etree.tostring(invoices[0]))
    second.find("InvoiceHeader/InvoiceNumber").text = "158"
    invoices.append(second)
    batch = etree.tostring(root)
    assert [i.number for i in parse_invoices(batch)] == ["157", "158"]
    with pytest.raises(ValidationError, match="parse_invoices"):
        parse_facturae_xml(batch)


def test_reading_a_foreign_address_keeps_postcode_and_town_apart():
    invoice, details = MATRIX["eu_buyer"]()
    back = parse_facturae_xml(build_facturae_xml(invoice, details))
    assert back.buyer.address == invoice.buyer.address
    assert back.buyer.vat_number == "07643520567" and back.buyer.country_code == "IT"


def test_the_italian_sub_natures_narrow_to_the_spanish_events():
    """Facturae says «subject and exempt», «not subject» or nothing (reverse
    charge): the Italian sub-codes cannot come back and narrow, as declared."""
    invoice = _invoice(payments=[], lines=[
        LineItem("Export", 1, Decimal("10"), 0, nature=VatNature.NOT_TAXABLE_EXPORT),
        LineItem("Fuori campo", 1, Decimal("10"), 0, nature=VatNature.NOT_SUBJECT_ART7),
        LineItem("Rottami", 1, Decimal("10"), 0, nature=VatNature.REVERSE_CHARGE)])
    doc = assert_valid(build_facturae_xml(invoice))
    lines = doc.findall("Invoices/Invoice/Items/InvoiceLine")
    assert [ln.findtext("SpecialTaxableEvent/SpecialTaxableEventCode") for ln in lines] == ["01", "02", None]
    assert lines[2].findtext("AdditionalLineItemInformation") == "01 Inversión del sujeto pasivo"
    back = parse_facturae_xml(etree.tostring(doc))
    assert [ln.nature for ln in back.lines] == [
        VatNature.EXEMPT, VatNature.NOT_SUBJECT, VatNature.REVERSE_CHARGE_OTHER]


def test_an_attachment_loses_only_its_file_name():
    invoice = _invoice(payments=[], attachments=[
        Attachment("menu-navidad.pdf", b"%PDF-1.4 y", "application/pdf", "Carta")])
    back = parse_facturae_xml(build_facturae_xml(invoice)).attachments[0]
    assert (back.filename, back.content, back.mime, back.description) == (
        "allegato-1.pdf", b"%PDF-1.4 y", "application/pdf", "Carta")


def test_the_payment_normalisations_are_the_declared_ones():
    """A payment without amount or due date, and an 8-character BIC, come back
    completed — the losses docs/PARSING.md lists."""
    invoice = _invoice(payments=[Payment(PaymentMeans.BANK_TRANSFER,
                                         account=BankAccount("ES9121000418450200051332", bic="CAIXESBB"))])
    back = parse_facturae_xml(build_facturae_xml(invoice))
    payment = back.payments[0]
    assert payment.amount == invoice.total_document()
    assert payment.due_date == invoice.date
    assert payment.account.bic == "CAIXESBBXXX"


# ── wiring ─────────────────────────────────────────────────────────────────


def test_spain_b2g_selects_facturae_and_b2b_stays_on_ubl():
    assert renderer_for_country("ES", b2g=True).standard == "facturae"
    assert renderer_for_country("ES").standard == "ubl"
    rendered = FacturaeRenderer(details=_details(series="A")).render(_invoice())
    assert rendered.standard == "facturae"
    assert rendered.filename == "ES_B12345674_A_157-facturae.xml"
    assert_valid(rendered.content)


# ── the declared losses (docs/PARSING.md), one by one ─────────────────────


def test_only_the_first_order_and_contract_reference_survive():
    invoice = _invoice(payments=[], references=[
        DocumentReference(kind="order", doc_id="PED-1"), DocumentReference(kind="order", doc_id="PED-2"),
        DocumentReference(kind="contract", doc_id="C-1"), DocumentReference(kind="contract", doc_id="C-2")])
    back = parse_facturae_xml(build_facturae_xml(invoice))
    assert [(r.kind, r.doc_id) for r in back.references] == [("order", "PED-1"), ("contract", "C-1")]


def test_what_has_no_element_does_not_come_back():
    from einvoice import ManagementData
    from einvoice.rates import ProductCategory

    line = LineItem("Menú", 1, Decimal("10"), 10, article_code="8412345678905",
                    article_code_type="EAN", category=ProductCategory.RESTAURANT,
                    management_data=[ManagementData("NOTA", text="x")])
    back = parse_facturae_xml(build_facturae_xml(_invoice(payments=[], lines=[line]))).lines[0]
    assert back.article_code == "8412345678905"
    assert (back.article_code_type, back.category, back.management_data) == ("INTERNO", None, [])


def test_a_foreign_postcode_with_a_space_comes_back_split():
    buyer = Party(name="Acme Ltd", vat_number="123456789", country_code="GB",
                  address=Address("1 High St", "SW1A 1AA", "London", None, "GB"))
    back = parse_facturae_xml(build_facturae_xml(_invoice(buyer=buyer, payments=[]))).buyer.address
    assert (back.postcode, back.city) == ("SW1A", "1AA London")


def test_an_invoice_issued_by_the_buyer_comes_back_with_a_warning():
    invoice = _invoice(payments=[], document_type=DocumentType.SELF_INVOICE_FOREIGN_SERVICES)
    xml = build_facturae_xml(invoice)
    assert etree.fromstring(xml).findtext("FileHeader/InvoiceIssuerType") == "RE"
    doc = read_facturae(xml)[0]
    assert doc.invoice.document_type is DocumentType.INVOICE
    assert any("RE" in w for w in doc.warnings)


def test_a_spanish_payment_means_without_counterpart_is_not_invented():
    xml = build_facturae_xml(_invoice())
    root = etree.fromstring(xml)
    root.find("Invoices/Invoice/PaymentDetails/Installment/PaymentMeans").text = "13"
    doc = read_facturae(etree.tostring(root))[0]
    assert doc.invoice.payments == []
    assert any("PaymentMeans 13" in w for w in doc.warnings)
    root.find("Invoices/Invoice/PaymentDetails/Installment/PaymentMeans").text = "18"
    assert parse_facturae_xml(etree.tostring(root)).payments[0].means is PaymentMeans.CASH

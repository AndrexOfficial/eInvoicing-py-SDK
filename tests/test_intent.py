"""La dichiarazione d'intento: in fattura come la vogliono le specifiche, e il
conto del plafond.

Fonti: specifiche tecniche FatturaPA 1.9.1, 2.2.1.16 (TipoDato «INTENTO»,
protocollo-progressivo in RiferimentoTesto, data della ricevuta in
RiferimentoData) e controllo 00477; art. 1 c.1 lett. c DL 746/1983 (dal 2027
art. 46 c.1 lett. b TU IVA): gli estremi del protocollo vanno in fattura.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from lxml import etree

from einvoice import (
    Address,
    AllowanceCharge,
    DocumentReference,
    DocumentType,
    IntentDeclaration,
    Invoice,
    LineItem,
    ManagementData,
    Party,
    VatNature,
    attach_intent,
    build_fattura_xml,
    intent_references,
    intent_usage,
    parse_invoice,
)
from einvoice.mock.sdi import SdiRegistry, check_sdi_file
from test_fatturapa_schema import SCHEMA

N35 = VatNature.NOT_TAXABLE_DECLARATION_INTENT
SELLER = Party(name="Forniture Srl", vat_number="07643520567",
               address=Address("Via Roma 1", "20100", "Milano", "MI"))
BUYER = Party(name="Export Spa", vat_number="09876543217", sdi_code="ABCDEFG",
              address=Address("Via Verdi 9", "00100", "Roma", "RM"))
DI = IntentDeclaration("08060120341234567-000001", date(2026, 1, 12),
                       amount=Decimal("5000"), year=2026)


def _invoice(number: str = "1/2026", day: date = date(2026, 3, 2), **kw) -> Invoice:
    base: dict = {
        "number": number, "date": day, "seller": SELLER, "buyer": BUYER,
        "lines": [LineItem("Componenti", Decimal("10"), Decimal("100"), Decimal("0"),
                           nature=N35),
                  LineItem("Trasporto", Decimal("1"), Decimal("50"), Decimal("22"))],
        "stamp_duty": Decimal("2.00"),
    }
    base.update(kw)
    return Invoice(**base)


def _codes(invoice: Invoice) -> list[str]:
    return [a.code for a in invoice.check()]


def test_the_declaration_goes_on_the_n35_lines_only():
    invoice = attach_intent(_invoice(), DI)
    assert invoice.lines[0].management_data == [ManagementData(
        "INTENTO", text="08060120341234567-000001", date=date(2026, 1, 12))]
    assert invoice.lines[1].management_data == []


def test_it_is_written_valid_and_read_back():
    xml = build_fattura_xml(attach_intent(_invoice(), DI))
    assert SCHEMA.validate(etree.fromstring(xml)), SCHEMA.error_log
    block = etree.fromstring(xml).find(".//DettaglioLinee/AltriDatiGestionali")
    assert [(el.tag, el.text) for el in block] == [
        ("TipoDato", "INTENTO"), ("RiferimentoTesto", "08060120341234567-000001"),
        ("RiferimentoData", "2026-01-12")]
    found = intent_references(parse_invoice(xml))
    assert [(d.protocol, d.receipt_date) for d in found] == [
        ("08060120341234567-000001", date(2026, 1, 12))]


def test_the_original_invoice_is_not_touched():
    original = _invoice()
    attach_intent(original, DI)
    assert original.lines[0].management_data == []


def test_attaching_twice_does_not_repeat_it():
    once = attach_intent(_invoice(), DI)
    twice = attach_intent(once, DI, lines=[1])
    assert len(twice.lines[0].management_data) == 1


def test_an_invoice_without_n35_lines_cannot_carry_one():
    with pytest.raises(ValueError, match=r"N3\.5"):
        attach_intent(_invoice(lines=[LineItem("Vino", Decimal("1"), Decimal("10"),
                                               Decimal("22"))]), DI)
    with pytest.raises(ValueError, match=r"non è N3\.5"):
        attach_intent(_invoice(), DI, lines=[2])
    with pytest.raises(ValueError, match="non esiste"):
        attach_intent(_invoice(), DI, lines=[7])


def test_an_n35_line_without_the_declaration_is_a_finding():
    assert "intent_missing" in _codes(_invoice())
    assert "intent_missing" not in _codes(attach_intent(_invoice(), DI))


def test_the_findings_on_a_declaration_that_is_written_wrong():
    def with_data(data: ManagementData) -> Invoice:
        invoice = _invoice()
        invoice.lines[0].management_data = [data]
        return invoice

    assert "intent_protocol_format" in _codes(with_data(ManagementData(
        "INTENTO", text="12345", date=date(2026, 1, 12))))
    assert "intent_no_date" in _codes(with_data(ManagementData(
        "INTENTO", text="08060120341234567-000001")))
    assert "intent_after_invoice" in _codes(with_data(ManagementData(
        "INTENTO", text="08060120341234567-000001", date=date(2026, 3, 3))))
    # «-» or «/»: both are the form of the specifications.
    assert not {"intent_protocol_format", "intent_no_date", "intent_after_invoice"} & set(
        _codes(with_data(ManagementData("INTENTO", text="08060120341234567/000001",
                                        date=date(2026, 3, 2)))))


def test_a_declaration_on_a_taxed_line_is_a_finding():
    invoice = attach_intent(_invoice(), DI)
    invoice.lines[1].management_data = list(invoice.lines[0].management_data)
    assert "intent_not_n35" in _codes(invoice)


def test_the_simplified_invoice_cannot_cite_it():
    simplified = _invoice(document_type=DocumentType.SIMPLIFIED_INVOICE, stamp_duty=None,
                          lines=[LineItem("Pezzo", Decimal("1"), Decimal("50"), Decimal("0"),
                                          nature=N35)])
    assert "intent_simplified" in _codes(simplified)


def test_a_purchase_integration_with_n35_needs_no_declaration_of_its_own():
    """TD18 with N3.5 is the exporter using its own plafond (Guida v1.10, N3.5):
    the declaration is the one it sent, not one it received."""
    foreign = Party(name="Fournisseur SAS", vat_number="FR40303265045", country_code="FR",
                    address=Address("1 rue de Paris", "75001", "Paris", country="FR"))
    td18 = _invoice(document_type=DocumentType.INTRA_EU_GOODS, seller=foreign, stamp_duty=None,
                    lines=[LineItem("Merce", Decimal("1"), Decimal("900"), Decimal("0"),
                                    nature=N35)],
                    references=[DocumentReference("invoice", "F-1", date(2026, 2, 25))])
    assert "intent_missing" not in _codes(td18)


# ── il plafond ─────────────────────────────────────────────────────────────


def test_usage_adds_invoices_and_subtracts_credit_notes():
    first = attach_intent(_invoice("1/2026"), DI)                          # 1000
    second = attach_intent(_invoice("2/2026", date(2026, 4, 1), lines=[
        LineItem("Componenti", Decimal("30"), Decimal("100"), Decimal("0"), nature=N35)]), DI)
    note = attach_intent(_invoice("3/2026", date(2026, 4, 5), lines=[
        LineItem("Reso", Decimal("2"), Decimal("100"), Decimal("0"), nature=N35)],
        document_type=DocumentType.CREDIT_NOTE,
        references=[DocumentReference("invoice", "2/2026", date(2026, 4, 1))]), DI)
    usage = intent_usage(DI, [first, second, note])
    assert usage.used == Decimal("3800.00")
    assert usage.remaining == Decimal("1200.00") and not usage.exceeded
    assert usage.documents == ("1/2026", "2/2026")


def test_usage_says_when_the_declared_amount_is_exceeded():
    big = attach_intent(_invoice(lines=[
        LineItem("Impianto", Decimal("1"), Decimal("5000.01"), Decimal("0"), nature=N35)]), DI)
    usage = intent_usage(DI, [big])
    assert usage.exceeded and usage.remaining == Decimal("-0.01")


def test_only_lines_citing_that_protocol_count():
    other = IntentDeclaration("08060120341234567/000002", date(2026, 1, 20))
    invoice = _invoice(lines=[
        LineItem("Su DI 1", Decimal("1"), Decimal("100"), Decimal("0"), nature=N35),
        LineItem("Su DI 2", Decimal("1"), Decimal("300"), Decimal("0"), nature=N35)])
    invoice = attach_intent(attach_intent(invoice, DI, lines=[1]), other, lines=[2])
    assert intent_usage(DI, [invoice]).used == Decimal("100.00")
    assert intent_usage(other, [invoice]).used == Decimal("300.00")
    # The separator does not make it another declaration.
    same = IntentDeclaration("08060120341234567-000002", date(2026, 1, 20))
    assert intent_usage(same, [invoice]).used == Decimal("300.00")


def test_a_document_discount_on_the_n35_summary_reduces_the_usage():
    invoice = attach_intent(_invoice(allowances_charges=[
        AllowanceCharge(Decimal("100"), vat_rate=Decimal("0"))]), DI)
    assert invoice.vat_summary()[0].taxable == Decimal("900.00")
    assert intent_usage(DI, [invoice]).used == Decimal("900.00")


def test_usage_lists_documents_before_the_receipt_and_of_another_year():
    early = attach_intent(_invoice("9/2026", date(2026, 1, 5)), DI)
    next_year = attach_intent(_invoice("1/2027", date(2027, 1, 4)), DI)
    usage = intent_usage(DI, [early, next_year])
    assert usage.before_receipt == ("9/2026",)
    assert usage.other_year == ("1/2027",)


def test_a_single_operation_declaration_used_twice():
    single = IntentDeclaration("08060120341234567-000003", date(2026, 1, 12),
                               amount=Decimal("2000"), single_operation=True)
    one = attach_intent(_invoice("1/2026"), single)
    two = attach_intent(_invoice("2/2026"), single)
    assert not intent_usage(single, [one]).reused
    assert intent_usage(single, [one, two]).reused


def test_the_declaration_refuses_what_cannot_be_one():
    with pytest.raises(ValueError):
        IntentDeclaration(" ", date(2026, 1, 1))
    with pytest.raises(ValueError):
        IntentDeclaration("08060120341234567-000001", date(2026, 1, 1), amount=Decimal("0"))
    assert IntentDeclaration("08060120341234567/000001", None).well_formed
    assert not IntentDeclaration("ABC", None).well_formed


# ── 00477 nel simulatore ───────────────────────────────────────────────────


def test_the_mock_discards_an_invalidated_declaration():
    xml = build_fattura_xml(attach_intent(_invoice(), DI))
    assert [f.code for f in check_sdi_file(xml, received_on=date(2026, 3, 3)).findings] == []
    registry = SdiRegistry(invalidated_intents={"08060120341234567/000001"})
    findings = check_sdi_file(xml, received_on=date(2026, 3, 3), registry=registry).findings
    assert [f.code for f in findings] == ["00477"]
    assert "invalidata" in findings[0].message

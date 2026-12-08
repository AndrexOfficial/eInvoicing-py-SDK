"""Integrazioni e autofatture del ciclo passivo, costruite dalla fattura ricevuta.

Fonti: Guida alla compilazione delle fatture elettroniche e dell'esterometro
v1.10 (1° aprile 2025), schede TD16–TD20 e TD27; specifiche tecniche 1.9.1,
capitolo 3.2 e Appendice 1 (00401, 00404, 00418, 00473, 00475).

Ogni documento è validato contro lo schema 1.2.3, passa i controlli del SdI
simulato e torna uguale dal giro scrivi→rileggi.
"""
from __future__ import annotations

import dataclasses
from datetime import date
from decimal import Decimal

import pytest
from lxml import etree

from einvoice import (
    Address,
    AllowanceCharge,
    DocumentReference,
    DocumentType,
    FatturaPARenderer,
    Invoice,
    LineItem,
    Party,
    ProductCategory,
    SocialSecurityFund,
    VatNature,
    build_fattura_xml,
    build_ubl_xml,
    integration_deadline,
    integration_for,
    parse_invoice,
    regularization_self_invoice,
    self_consumption_invoice,
)
from einvoice.mock.sdi import check_sdi_file
from test_fatturapa_schema import SCHEMA

US_ = Party(name="Cloud Inc", vat_number="12-3456789", country_code="US",
            address=Address("1 Market St", "94105", "San Francisco", country="US"))
DE = Party(name="Software GmbH", vat_number="DE136695976", country_code="DE",
           address=Address("Hauptstr. 1", "10115", "Berlin", country="DE"))
FR = Party(name="Fournisseur SAS", vat_number="FR40303265045", country_code="FR",
           address=Address("1 rue de Paris", "75001", "Paris", country="FR"))
SM = Party(name="Fornitore Sammarinese", vat_number="SM12345", country_code="SM",
           address=Address("Via del Titano 1", "47890", "San Marino", country="SM"))
WE = Party(name="Ristorante Srl", vat_number="09876543217", sdi_code="ABCDEFG",
           address=Address("Via Verdi 9", "00100", "Roma", "RM"))
SUB = Party(name="Edile Srl", vat_number="07643520567",
            address=Address("Via Roma 1", "20100", "Milano", "MI"))


def _received(seller: Party, *lines: LineItem, **kw) -> Invoice:
    base: dict = {
        "number": "RE-2026-0042", "date": date(2026, 2, 27), "seller": seller, "buyer": WE,
        "lines": list(lines) or [LineItem("Licenza software", Decimal("1"), Decimal("500"),
                                          Decimal("0"), nature=VatNature.REVERSE_CHARGE_OTHER)],
    }
    base.update(kw)
    return Invoice(**base)


def _sent(document: Invoice) -> bytes:
    """Rendered, valid for the schema, accepted by the simulated SdI, and
    identical once read back."""
    rendered = FatturaPARenderer(progressivo_invio="00009").render(document)
    assert SCHEMA.validate(etree.fromstring(rendered.content)), SCHEMA.error_log
    findings = check_sdi_file(rendered.content, filename=rendered.filename,
                              received_on=date(2026, 12, 31)).findings
    assert findings == []
    restored = parse_invoice(rendered.content)
    assert restored.document_type is document.document_type
    # `category` is advisory and no format carries it (models.LineItem).
    assert restored.lines == [dataclasses.replace(ln, category=None) for ln in document.lines]
    assert restored.references == document.references
    assert restored.total_document() == document.total_document()
    return rendered.content


# ── TD17: servizi dall'estero ──────────────────────────────────────────────


def test_td17_from_an_eu_supplier_read_from_its_ubl():
    received = parse_invoice(build_ubl_xml(_received(DE)))
    td17 = integration_for(received, "TD17", number="INT-7/2026",
                           received_on=date(2026, 3, 4), vat_rate="22", sdi_id="123456789")
    assert td17.seller.country_code == "DE" and td17.buyer.vat_number == "09876543217"
    assert td17.date == date(2026, 3, 4)                  # ricezione, per l'UE
    assert td17.lines[0].vat_rate == Decimal("22") and td17.lines[0].nature is None
    assert td17.total_document() == Decimal("610.00")
    assert td17.references == [DocumentReference("invoice", "RE-2026-0042", date(2026, 2, 27)),
                               DocumentReference("invoice", "123456789", date(2026, 2, 27))]
    assert integration_deadline(td17) == date(2026, 4, 15)
    xml = _sent(td17)
    root = etree.fromstring(xml)
    assert root.findtext(".//SoggettoEmittente") == "CC"
    assert root.findtext(".//IdTrasmittente/IdCodice") == "09876543217"
    assert root.findtext(".//CedentePrestatore//IdPaese") == "DE"


def test_the_buyer_issues_it_so_the_file_is_named_after_the_buyer():
    td17 = integration_for(_received(DE), "TD17", number="INT-7/2026",
                           received_on=date(2026, 3, 4), vat_rate="22")
    assert FatturaPARenderer(progressivo_invio="00009").render(td17).filename == \
        "IT09876543217_00009.xml"


def test_the_integration_is_checked_by_italian_rules_not_german_ones():
    """The buyer issues it: its validate() is the Italian profile, and the
    intra-EU «VAT charged» finding — right for a seller — is wrong here."""
    td17 = integration_for(_received(DE), "TD17", number="INT-7/2026",
                           received_on=date(2026, 3, 4), vat_rate="22")
    assert td17.issued_by_buyer and td17.issuer() is td17.buyer
    assert [a.code for a in td17.check()] == []
    td17.buyer.sdi_code = "ABC"                    # 7 caratteri per FPR12: regola italiana
    with pytest.raises(Exception, match="FPR12"):
        td17.validate()


def test_td17_from_outside_the_eu_is_a_self_invoice_dated_at_the_operation():
    received = _received(US_)
    with pytest.raises(ValueError, match="operation_date"):
        integration_for(received, "TD17", number="AF-1/2026", received_on=date(2026, 3, 4),
                        vat_rate="22")
    td17 = integration_for(received, "TD17", number="AF-1/2026",
                           operation_date=date(2026, 2, 20), vat_rate="22")
    assert td17.date == date(2026, 2, 20)
    # Dated before the supplier's invoice: with its date the link is a 00418.
    assert td17.references == [DocumentReference("invoice", "RE-2026-0042", None)]
    _sent(td17)
    assert integration_deadline(td17) == date(2026, 3, 15)


def test_a_non_taxable_purchase_carries_the_nature():
    td17 = integration_for(_received(DE), "TD17", number="INT-8/2026",
                           received_on=date(2026, 3, 4),
                           nature=VatNature.NOT_TAXABLE_EXPORT_ASSIMILATED)
    assert (td17.lines[0].vat_rate, td17.lines[0].nature) == (
        Decimal("0"), VatNature.NOT_TAXABLE_EXPORT_ASSIMILATED)
    _sent(td17)


# ── TD18: beni intracomunitari ─────────────────────────────────────────────


def test_td18_from_france_with_rates_from_the_categories():
    received = _received(FR, LineItem("Farina", Decimal("12"), Decimal("8"), Decimal("0"),
                                      nature=VatNature.NOT_TAXABLE,
                                      category=ProductCategory.FOODSTUFFS),
                         LineItem("Bicchieri", Decimal("6"), Decimal("5"), Decimal("0"),
                                  nature=VatNature.NOT_TAXABLE,
                                  category=ProductCategory.STANDARD_GOODS))
    td18 = integration_for(received, "TD18", number="INT-9/2026", received_on=date(2026, 3, 2))
    # The Italian rate of each category (einvoice.rates), not the supplier's.
    assert [ln.vat_rate for ln in td18.lines] == [Decimal("4"), Decimal("22")]
    _sent(td18)


def test_td18_needs_an_eu_supplier():
    with pytest.raises(ValueError, match="altro paese UE"):
        integration_for(_received(US_), "TD18", number="X-1", received_on=date(2026, 3, 2),
                        vat_rate="22")


def test_a_rate_that_cannot_be_known_stops_the_integration():
    with pytest.raises(ValueError, match="aliquota italiana non nota"):
        integration_for(_received(FR), "TD18", number="X-1", received_on=date(2026, 3, 2))
    with pytest.raises(ValueError, match="nature"):
        integration_for(_received(FR), "TD18", number="X-1", received_on=date(2026, 3, 2),
                        vat_rate="0")


def test_a_foreign_currency_invoice_is_converted_on_request():
    received = _received(US_, LineItem("Hosting", Decimal("1"), Decimal("1000"),
                                       Decimal("0"), nature=VatNature.NOT_SUBJECT_ART7),
                         currency="USD")
    kept = integration_for(received, "TD17", number="AF-2/2026",
                           operation_date=date(2026, 3, 1), vat_rate="22")
    assert kept.currency == "USD"
    converted = integration_for(received, "TD17", number="AF-2/2026",
                                operation_date=date(2026, 3, 1), vat_rate="22",
                                exchange_rate="0.92")
    assert converted.currency == "EUR" and converted.lines[0].unit_price == Decimal("920.000000")
    _sent(converted)


def test_a_document_discount_follows_the_single_rate():
    received = _received(DE, allowances_charges=[AllowanceCharge(Decimal("50"))])
    td17 = integration_for(received, "TD17", number="INT-10/2026",
                           received_on=date(2026, 3, 4), vat_rate="22")
    assert td17.allowances_charges[0].vat_rate == Decimal("22")
    assert td17.total_document() == Decimal("549.00")
    _sent(td17)


# ── TD19: beni già in Italia ───────────────────────────────────────────────


def test_td19_from_san_marino_is_dated_at_receipt():
    td19 = integration_for(_received(SM, LineItem("Merce", Decimal("1"), Decimal("300"),
                                                  Decimal("0"), nature=VatNature.NOT_SUBJECT)),
                           "TD19", number="INT-11/2026", received_on=date(2026, 3, 3),
                           vat_rate="22")
    assert td19.date == date(2026, 3, 3)
    _sent(td19)


# ── TD16: reverse charge interno ───────────────────────────────────────────


def _subcontract() -> Invoice:
    return Invoice("15/2026", date(2026, 3, 2), SUB, WE, [
        LineItem("Subappalto opere murarie", Decimal("1"), Decimal("1000"), Decimal("0"),
                 nature=VatNature.REVERSE_CHARGE_CONSTRUCTION_SUB)])


def test_td16_repeats_the_n6_nature_beside_the_rate():
    """00401/00430 admit Natura with a rate only on TD16: the guide asks for the
    supplier's N6 code there (Guida v1.10, TD16)."""
    received = parse_invoice(build_fattura_xml(_subcontract()))
    td16 = integration_for(received, "TD16", number="INT-3/2026",
                           received_on=date(2026, 3, 5), vat_rate=22)
    line = td16.lines[0]
    assert (line.vat_rate, line.nature) == (Decimal("22"), VatNature.REVERSE_CHARGE_CONSTRUCTION_SUB)
    xml = _sent(td16)
    root = etree.fromstring(xml)
    assert root.findtext(".//DettaglioLinee/Natura") == "N6.3"
    summary = root.find(".//DatiRiepilogo")
    assert (summary.findtext("AliquotaIVA"), summary.findtext("Natura"),
            summary.findtext("Imposta")) == ("22.00", "N6.3", "220.00")
    assert integration_deadline(td16) is None
    assert [a.code for a in td16.check()] == []


def test_only_td16_may_carry_a_nature_with_a_rate():
    invoice = _subcontract()
    invoice.lines[0].vat_rate = Decimal("22")
    with pytest.raises(Exception, match="00401"):
        invoice.validate()


def test_td16_wants_an_italian_reverse_charge_invoice():
    with pytest.raises(ValueError, match="cedente è italiano"):
        integration_for(_received(DE), "TD16", number="X", received_on=date(2026, 3, 5),
                        vat_rate=22)
    plain = Invoice("1/2026", date(2026, 3, 2), SUB, WE,
                    [LineItem("Merce", Decimal("1"), Decimal("10"), Decimal("22"))])
    with pytest.raises(ValueError, match="N6"):
        integration_for(plain, "TD16", number="X", received_on=date(2026, 3, 5), vat_rate=22)


def test_td16_findings():
    td16 = integration_for(_subcontract(), "TD16", number="INT-3/2026",
                           received_on=date(2026, 3, 5), vat_rate=22)
    td16.lines[0].nature = VatNature.EXEMPT
    assert "td16_nature" in [a.code for a in td16.check()]
    td16.references = []
    assert "integration_no_reference" in [a.code for a in td16.check()]


# ── TD20 e TD27 ────────────────────────────────────────────────────────────


def test_td20_then_td16_regularize_an_omitted_reverse_charge_invoice():
    td20 = regularization_self_invoice(
        SUB, WE, [LineItem("Subappalto non fatturato", Decimal("1"), Decimal("800"),
                           Decimal("22"))],
        number="AR-1/2026", operation_date=date(2026, 2, 10),
        nature=VatNature.REVERSE_CHARGE_CONSTRUCTION_SUB)
    assert td20.document_type is DocumentType.SELF_INVOICE_REGULARIZATION
    assert (td20.lines[0].vat_rate, td20.lines[0].nature) == (
        Decimal("0"), VatNature.REVERSE_CHARGE_CONSTRUCTION_SUB)
    assert td20.references == []
    _sent(td20)
    td16 = integration_for(td20, "TD16", number="INT-4/2026", received_on=date(2026, 6, 5),
                           vat_rate=22)
    assert td16.total_document() == Decimal("976.00")
    _sent(td16)


def test_td20_for_an_eu_supplier_uses_n21_or_n32():
    td20 = regularization_self_invoice(
        FR, WE, [LineItem("Merce", Decimal("1"), Decimal("400"), Decimal("0"))],
        number="AR-2/2026", operation_date=date(2026, 1, 15), nature=VatNature.NOT_TAXABLE,
        irregular_invoice=DocumentReference("invoice", "F-9", date(2026, 1, 15)))
    _sent(td20)
    td18 = integration_for(td20, "TD18", number="INT-5/2026", received_on=date(2026, 4, 2),
                           vat_rate=22)
    _sent(td18)
    with pytest.raises(ValueError, match="cedente di un altro paese UE"):
        regularization_self_invoice(SUB, WE, td20.lines, number="X",
                                    operation_date=date(2026, 1, 15),
                                    nature=VatNature.NOT_TAXABLE)
    with pytest.raises(ValueError, match="non prevista"):
        regularization_self_invoice(FR, WE, td20.lines, number="X",
                                    operation_date=date(2026, 1, 15), nature=VatNature.EXEMPT)


def test_td27_is_issued_to_oneself():
    td27 = self_consumption_invoice(
        SUB, [LineItem("Omaggi natalizi a clienti", Decimal("10"), Decimal("60"),
                       Decimal("22"))], number="27/2026", operation_date=date(2026, 12, 1))
    assert td27.buyer == td27.seller and td27.buyer is not td27.seller
    assert not td27.issued_by_buyer
    xml = FatturaPARenderer().render(td27)
    assert xml.filename.startswith("IT07643520567_")
    assert etree.fromstring(xml.content).find(".//SoggettoEmittente") is None
    _sent(td27)


# ── ciò che rende sbagliata un'integrazione ────────────────────────────────


def test_the_mistakes_sdi_would_discard_are_refused_early():
    with pytest.raises(ValueError, match="00473"):
        integration_for(_subcontract(), "TD17", number="X", received_on=date(2026, 3, 5),
                        vat_rate=22)
    stranger = Party(name="Privato", tax_code="RSSMRA80A01F205X",
                     address=Address("Via Verdi 9", "00100", "Roma", "RM"))
    with pytest.raises(ValueError, match="00475"):
        integration_for(_received(DE), "TD17", number="X", received_on=date(2026, 3, 5),
                        vat_rate=22, buyer=stranger)
    with pytest.raises(ValueError, match="TD16, TD17, TD18 o TD19"):
        integration_for(_received(DE), "TD01", number="X", received_on=date(2026, 3, 5))


def test_what_cannot_be_copied_is_refused_rather_than_dropped():
    with_fund = _received(DE, funds=[SocialSecurityFund("TC22", Decimal("4"), Decimal("20"),
                                                        vat_rate=Decimal("22"))])
    with pytest.raises(ValueError, match="cassa previdenziale"):
        integration_for(with_fund, "TD17", number="X", received_on=date(2026, 3, 5),
                        vat_rate=22)
    long_number = _received(DE, number="INVOICE-2026-000000000042")
    with pytest.raises(ValueError, match="reference_number"):
        integration_for(long_number, "TD17", number="X", received_on=date(2026, 3, 5),
                        vat_rate=22)
    ok = integration_for(long_number, "TD17", number="X1", received_on=date(2026, 3, 5),
                         vat_rate=22, reference_number="INV-42")
    assert ok.references[0].doc_id == "INV-42"
    two_rates = _received(FR, LineItem("A", Decimal("1"), Decimal("10"), Decimal("0"),
                                       nature=VatNature.NOT_TAXABLE,
                                       category=ProductCategory.FOODSTUFFS),
                          LineItem("B", Decimal("1"), Decimal("10"), Decimal("0"),
                                   nature=VatNature.NOT_TAXABLE,
                                   category=ProductCategory.STANDARD_GOODS),
                          allowances_charges=[AllowanceCharge(Decimal("2"))])
    with pytest.raises(ValueError, match="più aliquote"):
        integration_for(two_rates, "TD18", number="X", received_on=date(2026, 3, 5))


def test_the_deadline_rolls_over_the_year():
    td18 = integration_for(_received(FR, LineItem("Merce", Decimal("1"), Decimal("10"),
                                                  Decimal("0"), nature=VatNature.NOT_TAXABLE)),
                           "TD18", number="X", received_on=date(2026, 12, 20), vat_rate=22)
    assert integration_deadline(td18) == date(2027, 1, 15)

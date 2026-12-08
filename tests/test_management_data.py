"""AltriDatiGestionali (2.2.1.16): scritto dove lo schema lo vuole, riletto intero.

Il blocco è il modo in cui FatturaPA porta ciò che non ha un elemento suo: la
dichiarazione d'intento, il documento commerciale già emesso, il bollo non
dovuto. Un blocco scritto e non riletto si perde al primo giro ricevi→inoltra,
e uno scritto fuori posto è un 00200: le prove validano contro lo schema
ufficiale prima di rileggere.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from lxml import etree

from einvoice import (
    Address,
    AllowanceCharge,
    DocumentType,
    Invoice,
    LineItem,
    ManagementData,
    Party,
    ValidationError,
    VatNature,
    build_cii_xml,
    build_fattura_xml,
    build_ubl_xml,
    invoice_from_json,
    invoice_to_json,
    parse_invoice,
)
from test_fatturapa_schema import SCHEMA

SELLER = Party(name="Trattoria da Mario S.r.l.", vat_number="07643520567",
               address=Address("Via Roma 1", "20100", "Milano", "MI"))
BUYER = Party(name="ACME Eventi S.p.A.", vat_number="09876543217", sdi_code="ABCDEFG",
              address=Address("Via Verdi 9", "00100", "Roma", "RM"))
EVERY_SLOT = [
    ManagementData("N.DOC.COMM", text="0001-0042", date=date(2026, 9, 29)),
    ManagementData("ALI-COMP", number=Decimal("7.30")),
    ManagementData("TARGA", text="AB123CD"),
    ManagementData("NB2"),
    ManagementData("MISURA", text="lotto 7", number=Decimal("-12.12345678"),
                   date=date(2026, 9, 1)),
]


def _invoice(**kw) -> Invoice:
    base: dict = {
        "number": "12/2026", "date": date(2026, 9, 30), "seller": SELLER, "buyer": BUYER,
        "lines": [
            LineItem("Menu degustazione", Decimal("2"), Decimal("45"), Decimal("10"),
                     management_data=list(EVERY_SLOT)),
            LineItem("Esente", Decimal("1"), Decimal("20"), Decimal("0"),
                     nature=VatNature.EXEMPT,
                     management_data=[ManagementData("NB1")]),
        ],
    }
    base.update(kw)
    return Invoice(**base)


def _valid(xml: bytes) -> bytes:
    assert SCHEMA.validate(etree.fromstring(xml)), SCHEMA.error_log
    return xml


def test_the_block_closes_the_line_in_schema_order():
    root = etree.fromstring(_valid(build_fattura_xml(_invoice())))
    first, second = root.findall(".//DettaglioLinee")
    assert [el.tag for el in first][-6:] == ["AliquotaIVA"] + ["AltriDatiGestionali"] * 5
    # Natura comes before it (2.2.1.14 < 2.2.1.16).
    assert [el.tag for el in second][-3:] == ["AliquotaIVA", "Natura", "AltriDatiGestionali"]
    last = first.findall("AltriDatiGestionali")[-1]
    assert [el.tag for el in last] == ["TipoDato", "RiferimentoTesto", "RiferimentoNumero",
                                       "RiferimentoData"]
    assert last.findtext("RiferimentoNumero") == "-12.12345678"
    assert first.findall("AltriDatiGestionali")[1].findtext("RiferimentoNumero") == "7.30"


def test_fatturapa_reads_back_every_block_and_every_slot():
    original = _invoice()
    restored = parse_invoice(_valid(build_fattura_xml(original)))
    assert [ln.management_data for ln in restored.lines] == \
        [ln.management_data for ln in original.lines]


def test_a_discount_line_with_management_data_stays_a_line():
    """An SC line carrying AltriDatiGestionali was not written by us as an
    allowance: read as one, its block would vanish."""
    xml = build_fattura_xml(_invoice(lines=[
        LineItem("Cena", Decimal("1"), Decimal("100"), Decimal("10"))],
        allowances_charges=[AllowanceCharge(Decimal("5"), vat_rate=Decimal("10"))]))
    root = etree.fromstring(xml)
    sc = root.findall(".//DettaglioLinee")[-1]
    block = etree.SubElement(sc, "AltriDatiGestionali")
    etree.SubElement(block, "TipoDato").text = "PROMO"
    restored = parse_invoice(etree.tostring(root))
    assert restored.allowances_charges == []
    assert restored.lines[-1].management_data == [ManagementData("PROMO")]
    assert restored.total_document() == Decimal("104.50")


@pytest.mark.parametrize("data, field", [
    (ManagementData("TIPODATOLUNGO"), "TipoDato"),
    (ManagementData("TESTO", text="x" * 61), "RiferimentoTesto"),
    (ManagementData("ТИП", text="ok"), "TipoDato"),          # Cyrillic: no Latin spelling
])
def test_a_value_the_schema_refuses_stops_the_document(data, field):
    with pytest.raises(ValidationError, match=field):
        build_fattura_xml(_invoice(lines=[
            LineItem("Riga", Decimal("1"), Decimal("10"), Decimal("22"), management_data=[data])]))


def test_a_number_beyond_eleven_integer_digits_is_refused():
    with pytest.raises(ValidationError, match="RiferimentoNumero"):
        build_fattura_xml(_invoice(lines=[LineItem(
            "Riga", Decimal("1"), Decimal("10"), Decimal("22"),
            management_data=[ManagementData("NUM", number=Decimal("123456789012"))])]))


def test_typography_is_rewritten_as_in_every_other_text_field():
    xml = _valid(build_fattura_xml(_invoice(lines=[LineItem(
        "Riga", Decimal("1"), Decimal("10"), Decimal("22"),
        management_data=[ManagementData("NOTA", text="l’ordine “A”")])])))
    assert etree.fromstring(xml).findtext(".//RiferimentoTesto") == "l'ordine \"A\""


def test_the_simplified_invoice_has_nowhere_to_put_it():
    """FSM10 has no AltriDatiGestionali: a simplified invoice that silently
    dropped an INTENTO or an NB code would be a different document."""
    simplified = _invoice(document_type=DocumentType.SIMPLIFIED_INVOICE, lines=[
        LineItem("Caffè", Decimal("1"), Decimal("1"), Decimal("10"),
                 management_data=[ManagementData("N.DOC.COMM", text="1-1")])])
    with pytest.raises(ValidationError, match="AltriDatiGestionali"):
        build_fattura_xml(simplified)


@pytest.mark.parametrize("build", [build_ubl_xml, build_cii_xml])
def test_en16931_carries_it_as_item_attributes(build):
    """BG-32 (AgID, Regole tecniche v2.7 del 20/11/2026: 2.2.1.16 ↔ BG-32):
    one attribute per reference, read back into the same blocks."""
    original = _invoice()
    restored = parse_invoice(build(original))
    assert [ln.management_data for ln in restored.lines] == \
        [ln.management_data for ln in original.lines]


def test_ubl_writes_name_and_value_after_the_tax_category():
    root = etree.fromstring(build_ubl_xml(_invoice()))
    ns = {"cac": "urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2",
          "cbc": "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2"}
    item = root.find(".//cac:InvoiceLine/cac:Item", ns)
    tags = [etree.QName(el).localname for el in item]
    assert tags.index("AdditionalItemProperty") > tags.index("ClassifiedTaxCategory")
    pairs = [(p.findtext("cbc:Name", namespaces=ns), p.findtext("cbc:Value", namespaces=ns))
             for p in item.findall("cac:AdditionalItemProperty", ns)]
    assert pairs[:3] == [("N.DOC.COMM", "0001-0042"), ("N.DOC.COMM", "2026-09-29"),
                         ("ALI-COMP", "7.30")]
    # BR-54: every attribute has a value; a TipoDato alone repeats its name.
    assert ("NB2", "NB2") in pairs and all(value for _name, value in pairs)


def test_cii_basic_profile_leaves_the_attributes_out():
    from einvoice import CiiRenderer

    xml = CiiRenderer(profile="basic").render(_invoice()).content
    assert b"ApplicableProductCharacteristic" not in xml
    assert b"ApplicableProductCharacteristic" in build_cii_xml(_invoice())


def test_json_keeps_the_blocks():
    original = _invoice()
    assert invoice_from_json(invoice_to_json(original)) == original


def test_numbers_are_decimals_on_the_way_in():
    data = ManagementData("NUM", number="7.3")    # type: ignore[arg-type]
    assert data.number == Decimal("7.3")
    with pytest.raises(ValidationError):
        ManagementData("NUM", number="NaN")       # type: ignore[arg-type]


def test_lines_do_not_share_the_default_list():
    first = LineItem("A", Decimal("1"), Decimal("1"), Decimal("22"))
    first.management_data.append(ManagementData("X"))
    assert LineItem("B", Decimal("1"), Decimal("1"), Decimal("22")).management_data == []

"""La Natura italiana in UBL e CII, come la mappa l'Agenzia (0.12.1).

Fonte: Agenzia delle Entrate, «Regole tecniche relative alla gestione delle
fatture europee» v2.7 del 20 novembre 2026, letta l'8 dicembre 2026:
Appendice 5.1 (Natura → categoria BT-118, codice VATEX BT-121, BT-120),
Appendice 4.2 campo 32.2.3.4 (BT-120 = Natura e RiferimentoNormativo), campo
2.2.1.14 (la Natura della riga nell'attributo BT-160 «Natura»), BR-IT per
BT-151 («I valori accettati sono esclusivamente AE E S G K Z B»).

Fino alla 0.12.0 N1, N2.x e N7 uscivano in categoria «O»: la CIUS-IT non la
accetta, e EN 16931 la riserva a chi non ha un identificativo IVA (BR-O-02),
mentre un cedente italiano ce l'ha sempre. N3.3–N3.6 uscivano «E». Il codice
VATEX non c'era, e le nature di una stessa categoria davano due riepiloghi,
dove EN 16931 ne vuole uno (BR-E-01 e simili).
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from lxml import etree

from einvoice import (
    Address,
    Invoice,
    LineItem,
    ManagementData,
    Party,
    Payment,
    PaymentMeans,
    VatNature,
    parse_invoice,
)
from einvoice.formats import get_renderer
from einvoice.mock.rules import check_en16931, read_en16931

UBL = {"cac": "urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2",
       "cbc": "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2"}
CII = {"ram": "urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:100"}
SELLER = Party(name="Studio Rossi", vat_number="07643520567",
               address=Address("Via Roma 1", "20100", "Milano", "MI"))
BUYER = Party(name="ACME Srl", vat_number="09876543217", sdi_code="ABCDEFG",
              address=Address("Via Verdi 9", "00100", "Roma", "RM"))
#: Appendice 5.1, fatture domestiche.
AGID = {
    "N1": ("Z", None), "N2.1": ("E", "VATEX-EU-132"), "N2.2": ("E", "VATEX-EU-132"),
    "N3.1": ("G", "VATEX-EU-G"), "N3.2": ("K", "VATEX-EU-IC"), "N3.3": ("G", "VATEX-EU-G"),
    "N3.4": ("G", "VATEX-EU-G"), "N3.5": ("G", "VATEX-EU-G"), "N3.6": ("K", "VATEX-EU-IC"),
    "N4": ("E", "VATEX-EU-132"), "N5": ("E", "VATEX-EU-132"), "N7": ("K", "VATEX-EU-151"),
    **{f"N6.{i}": ("AE", "VATEX-EU-AE") for i in range(1, 10)},
}


def _invoice(*lines: LineItem) -> Invoice:
    return Invoice(number="9/2026", date=date(2026, 12, 7), seller=SELLER, buyer=BUYER,
                   lines=list(lines),
                   payments=[Payment(PaymentMeans.CASH, due_date=date(2027, 1, 6))])


def _line(nature: VatNature, amount: str = "100", **kw) -> LineItem:
    return LineItem("Voce", Decimal("1"), Decimal(amount), Decimal("0"), nature=nature, **kw)


def _breakdown(xml: bytes, standard: str) -> list[tuple[str, str | None, str | None, str]]:
    """(category, BT-121, BT-120, taxable) of each VAT breakdown."""
    root = etree.fromstring(xml)
    if standard == "ubl":
        return [(s.findtext("cac:TaxCategory/cbc:ID", namespaces=UBL),
                 s.findtext("cac:TaxCategory/cbc:TaxExemptionReasonCode", namespaces=UBL),
                 s.findtext("cac:TaxCategory/cbc:TaxExemptionReason", namespaces=UBL),
                 s.findtext("cbc:TaxableAmount", namespaces=UBL))
                for s in root.iterfind("cac:TaxTotal/cac:TaxSubtotal", UBL)]
    return [(t.findtext("ram:CategoryCode", namespaces=CII),
             t.findtext("ram:ExemptionReasonCode", namespaces=CII),
             t.findtext("ram:ExemptionReason", namespaces=CII),
             t.findtext("ram:BasisAmount", namespaces=CII))
            for t in root.iterfind(".//ram:ApplicableHeaderTradeSettlement/"
                                   "ram:ApplicableTradeTax", CII)]


def _categories(xml: bytes) -> set[str]:
    """Every VAT category the file names, lines and charges included."""
    root = etree.fromstring(xml)
    return ({el.text for el in root.iter(f"{{{UBL['cbc']}}}ID")
             if el.getparent().tag.endswith(("TaxCategory", "ClassifiedTaxCategory"))}
            | {el.text for el in root.iter(f"{{{CII['ram']}}}CategoryCode")})


@pytest.mark.parametrize("standard", ["ubl", "cii"])
@pytest.mark.parametrize("nature", list(VatNature), ids=lambda n: n.value)
def test_each_natura_gets_the_agid_category_code_and_reason(standard, nature):
    xml = get_renderer(standard).render(_invoice(_line(nature))).content
    category, code = AGID[nature.value]

    assert "O" not in _categories(xml)
    ((written, written_code, reason, taxable),) = _breakdown(xml, standard)
    assert (written, written_code, taxable) == (category, code, "100.00")
    if category == "Z":
        assert reason is None                                     # BR-Z-10
    else:                                                         # «Natura riferimento»
        assert reason == f"{nature.value} {nature.default_exemption_reason}"
    assert check_en16931(read_en16931(xml)) == []


@pytest.mark.parametrize("standard", ["ubl", "cii"])
def test_natures_of_one_category_make_one_breakdown(standard):
    """BR-E-01: exactly one "E" breakdown, with every "E" line in it (BR-E-08).
    Up to 0.12.0 N2.2 was "O" and N3.3 "E": now N2.2, N3.3's sibling N4 and N5
    meet in "E", and two riepiloghi would be two "E" breakdowns of a part each."""
    invoice = _invoice(_line(VatNature.NOT_SUBJECT, "100"), _line(VatNature.EXEMPT, "50"),
                       _line(VatNature.MARGIN, "25"))
    xml = get_renderer(standard).render(invoice).content

    assert _breakdown(xml, standard) == [(
        "E", "VATEX-EU-132",
        f"N2.2 {VatNature.NOT_SUBJECT.default_exemption_reason}; "
        f"N4 {VatNature.EXEMPT.default_exemption_reason}; "
        f"N5 {VatNature.MARGIN.default_exemption_reason}", "175.00")]
    assert check_en16931(read_en16931(xml)) == []
    assert [ln.nature for ln in parse_invoice(xml).lines] == [
        VatNature.NOT_SUBJECT, VatNature.EXEMPT, VatNature.MARGIN]


@pytest.mark.parametrize("standard", ["ubl", "cii"])
def test_a_code_is_written_only_when_the_natures_agree_on_it(standard):
    """N3.2 and N7 are both "K", with VATEX-EU-IC and VATEX-EU-151: one code
    would be wrong for the other nature, and BT-120 is enough (BR-IC-10)."""
    xml = get_renderer(standard).render(
        _invoice(_line(VatNature.NOT_TAXABLE), _line(VatNature.VAT_PAID_OTHER_EU))).content

    ((category, code, reason, _taxable),) = _breakdown(xml, standard)
    assert (category, code) == ("K", None)
    assert reason.startswith("N3.2 ") and "; N7 " in reason


@pytest.mark.parametrize("standard", ["ubl", "cii"])
def test_the_line_says_its_natura_before_its_management_data(standard):
    """BT-160 «Natura», BT-161 the code (AgID, campo 2.2.1.14), then the
    AltriDatiGestionali as before; a taxed line has none."""
    invoice = _invoice(_line(VatNature.REVERSE_CHARGE_CONSTRUCTION_SUB,
                             management_data=[ManagementData("NB1")]),
                       LineItem("Vino", Decimal("1"), Decimal("10"), Decimal("22")))
    root = etree.fromstring(get_renderer(standard).render(invoice).content)
    if standard == "ubl":
        lines = root.findall("cac:InvoiceLine", UBL)
        pairs = [[(p.findtext("cbc:Name", namespaces=UBL), p.findtext("cbc:Value", namespaces=UBL))
                  for p in ln.iterfind("cac:Item/cac:AdditionalItemProperty", UBL)]
                 for ln in lines]
    else:
        lines = root.findall(".//ram:IncludedSupplyChainTradeLineItem", CII)
        pairs = [[(p.findtext("ram:Description", namespaces=CII),
                   p.findtext("ram:Value", namespaces=CII))
                  for p in ln.iterfind("ram:SpecifiedTradeProduct/"
                                       "ram:ApplicableProductCharacteristic", CII)]
                 for ln in lines]
    assert pairs == [[("Natura", "N6.3"), ("NB1", "NB1")], []]
    again = parse_invoice(get_renderer(standard).render(invoice).content)
    assert again.lines[0].nature is VatNature.REVERSE_CHARGE_CONSTRUCTION_SUB
    assert [d.kind for d in again.lines[0].management_data] == ["NB1"]


def test_a_natura_attribute_that_contradicts_the_category_is_not_believed():
    """The category is what the arithmetic rests on: N4 on a "K" line is not N4."""
    xml = get_renderer("ubl").render(_invoice(_line(VatNature.NOT_TAXABLE))).content.decode()
    xml = xml.replace("<cbc:Value>N3.2</cbc:Value>", "<cbc:Value>N4</cbc:Value>", 1)
    line = parse_invoice(xml).lines[0]

    assert line.nature is VatNature.NOT_TAXABLE                 # from the breakdown
    assert [(d.kind, d.text) for d in line.management_data] == [("Natura", "N4")]

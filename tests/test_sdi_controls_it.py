"""I controlli SdI che il pacchetto lasciava passare, e ora ferma prima dell'invio.

Ognuno è uno scarto dell'Appendice 1 delle specifiche tecniche 1.9.1 su un
file che il pacchetto sapeva produrre: la prova costruisce il documento col
modello e si aspetta l'errore col suo codice. Il SdI simulato riceve lo stesso
file scritto a mano (il renderer non lo scrive più) e deve dare lo stesso
codice: le due metà del controllo non possono divergere.
"""
from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from lxml import etree

from einvoice import (
    SDI_ERRORS,
    Address,
    DocumentType,
    Invoice,
    LineItem,
    Party,
    SocialSecurityFund,
    ValidationError,
    VatNature,
    WithholdingTax,
    build_fattura_xml,
    build_simplified_fattura_xml,
)
from einvoice.mock.sdi import SdiRegistry, check_sdi_file

SELLER = Party(name="Studio Srl", vat_number="07643520567",
               address=Address("Via Roma 1", "20100", "Milano", "MI"))
BUYER = Party(name="Cliente Spa", vat_number="09876543217", sdi_code="ABCDEFG",
              address=Address("Via Verdi 9", "00100", "Roma", "RM"))
RECEIVED = date(2026, 12, 9)


def _invoice(**kw) -> Invoice:
    base: dict = {"number": "8/2026", "date": date(2026, 12, 1), "seller": SELLER,
                  "buyer": BUYER,
                  "lines": [LineItem("Consulenza", Decimal("1"), Decimal("100"), Decimal("22"))]}
    base.update(kw)
    return Invoice(**base)


def _codes(xml: bytes, registry: SdiRegistry | None = None) -> list[str]:
    return [f.code for f in check_sdi_file(xml, received_on=RECEIVED, registry=registry).findings]


def _mutate(xml: bytes, path: str, value: str) -> bytes:
    root = etree.fromstring(xml)
    root.find(path).text = value
    return etree.tostring(root, xml_declaration=True, encoding="UTF-8")


def _refused(invoice: Invoice, code: str) -> None:
    with pytest.raises(ValidationError, match=code):
        invoice.validate()
    with pytest.raises(ValidationError, match=code):
        build_fattura_xml(invoice)


# ── 00313: XXXXXXX solo per un cessionario con identificativo estero ───────


def test_xxxxxxx_for_a_foreign_consumer_without_an_identifier():
    """«1.4.1.1 IdFiscaleIVA deve essere valorizzato e IdPaese diverso da IT»:
    the package chose XXXXXXX for any foreign buyer, with or without one."""
    consumer = Party(first_name="Hans", last_name="Muster", tax_code="MSTHNS80A01Z112X",
                     country_code="DE",
                     address=Address("Hauptstr. 1", "10115", "Berlin", country="DE"))
    _refused(_invoice(buyer=consumer), "00313")
    with_id = Party(first_name="Hans", last_name="Muster", vat_number="DE-P-123456",
                    country_code="DE",
                    address=Address("Hauptstr. 1", "10115", "Berlin", country="DE"))
    xml = build_fattura_xml(_invoice(buyer=with_id))
    assert etree.fromstring(xml).findtext(".//CodiceDestinatario") == "XXXXXXX"
    assert _codes(xml) == []


def test_xxxxxxx_written_for_an_italian_buyer():
    _refused(_invoice(recipient_code="XXXXXXX"), "00313")
    xml = _mutate(build_fattura_xml(_invoice()), ".//CodiceDestinatario", "XXXXXXX")
    assert _codes(xml) == ["00313"]


# ── 00330: una casella di SdI come destinatario ────────────────────────────


def test_an_sdi_box_as_recipient_pec():
    _refused(_invoice(recipient_code="0000000", recipient_pec="sdi01@pec.fatturapa.it"),
             "00330")


# ── la cassa previdenziale: 00413, 00414, 00415, 00424 ─────────────────────


def test_a_fund_with_the_model_defaults_is_a_00413():
    """`SocialSecurityFund` defaults to rate 0 and no nature: exactly the pair
    SdI refuses."""
    _refused(_invoice(funds=[SocialSecurityFund("TC22", Decimal("4"), Decimal("4"))]), "00413")
    ok = _invoice(funds=[SocialSecurityFund("TC22", Decimal("4"), Decimal("4"),
                                            nature=VatNature.EXCLUDED)])
    assert _codes(build_fattura_xml(ok)) == []


def test_a_taxed_fund_with_a_nature_is_a_00414():
    _refused(_invoice(funds=[SocialSecurityFund("TC22", Decimal("4"), Decimal("4"),
                                                vat_rate=Decimal("22"),
                                                nature=VatNature.EXEMPT)]), "00414")


def test_a_withheld_fund_needs_the_withholding_block():
    fund = SocialSecurityFund("TC04", Decimal("4"), Decimal("4"), vat_rate=Decimal("22"),
                              withheld=True)
    _refused(_invoice(funds=[fund]), "00415")
    ok = _invoice(funds=[fund], withholdings=[WithholdingTax(Decimal("20"), Decimal("20"))])
    assert _codes(build_fattura_xml(ok)) == []


@pytest.mark.parametrize("where", ["line", "fund"])
def test_a_rate_written_as_a_fraction_is_a_00424(where):
    if where == "line":
        invoice = _invoice(lines=[LineItem("Consulenza", Decimal("1"), Decimal("100"),
                                           Decimal("0.22"))])
    else:
        invoice = _invoice(funds=[SocialSecurityFund("TC22", Decimal("4"), Decimal("4"),
                                                     vat_rate=Decimal("0.22"))])
    _refused(invoice, "00424")


# ── 00420: inversione contabile e scissione dei pagamenti ──────────────────


def test_reverse_charge_with_split_payment():
    rc = [LineItem("Subappalto", Decimal("1"), Decimal("100"), Decimal("0"),
                   nature=VatNature.REVERSE_CHARGE_CONSTRUCTION_SUB)]
    _refused(_invoice(lines=rc, split_payment=True), "00420")
    xml = build_fattura_xml(_invoice(lines=rc))
    assert _codes(_mutate(xml, ".//DatiRiepilogo/EsigibilitaIVA", "S")) == ["00420"]


# ── 00473 e 00476 ──────────────────────────────────────────────────────────


def test_td29_reports_an_italian_supplier_only():
    foreign = Party(name="Software GmbH", vat_number="DE136695976", country_code="DE",
                    address=Address("Hauptstr. 1", "10115", "Berlin", country="DE"))
    td29 = _invoice(document_type=DocumentType.OMITTED_INVOICE_REPORT, seller=foreign)
    _refused(td29, "00473")


def test_fatturapa_between_two_foreign_parties():
    """The renderer can be called for any seller; the seller's own profile knows
    nothing of SdI, so the renderer itself refuses the 00476."""
    de = Party(name="Software GmbH", vat_number="DE136695976", country_code="DE",
               address=Address("Hauptstr. 1", "10115", "Berlin", country="DE"))
    fr = Party(name="Client SAS", vat_number="FR40303265045", country_code="FR",
               address=Address("1 rue de Paris", "75001", "Paris", country="FR"))
    two_foreign = _invoice(seller=de, buyer=fr, lines=[
        LineItem("Licenza", Decimal("1"), Decimal("100"), Decimal("0"),
                 nature=VatNature.REVERSE_CHARGE_OTHER)])
    two_foreign.validate()                    # German rules: nothing wrong
    with pytest.raises(ValidationError, match="00476"):
        build_fattura_xml(two_foreign)
    simplified = _invoice(seller=de, buyer=fr, document_type=DocumentType.SIMPLIFIED_INVOICE,
                          lines=[LineItem("Caffè", Decimal("1"), Decimal("1"), Decimal("19"))])
    with pytest.raises(ValidationError, match="00476"):
        build_simplified_fattura_xml(simplified)


# ── i gruppi IVA nel SdI simulato: 00321, 00322, 00325, 00326, 00327 ───────


SELLER_GROUP = {"07643520567": {"RSSMRA80A01F205X"}}
BUYER_GROUP = {"09876543217": {"BNCLRA85B41H501Y"}}
MEMBER = "RSSMRA80A01F205X"


def _groups(*groups: dict[str, set[str]]) -> SdiRegistry:
    merged: dict[str, set[str]] = {}
    for group in groups or (BUYER_GROUP,):
        merged.update(group)
    return SdiRegistry(vat_groups=merged)


def test_a_group_buyer_identified_by_the_group_tax_code_alone_is_00327():
    """Specifiche 1.9.1 (dal 15 maggio 2026): «il CF deve essere valorizzato con
    il CF della società partecipante al gruppo Iva»."""
    group_cf = Party(name="Gruppo IVA Cliente", tax_code="09876543217",
                     address=Address("Via Verdi 9", "00100", "Roma", "RM"))
    xml = build_fattura_xml(_invoice(buyer=group_cf))
    assert _codes(xml) == []
    assert _codes(xml, _groups()) == ["00327"]


def test_a_group_buyer_needs_the_member_tax_code():
    assert _codes(build_fattura_xml(_invoice()), _groups()) == ["00326"]
    stranger = Party(name="Cliente Spa", vat_number="09876543217", tax_code=MEMBER,
                     sdi_code="ABCDEFG", address=Address("Via Verdi 9", "00100", "Roma", "RM"))
    assert _codes(build_fattura_xml(_invoice(buyer=stranger)), _groups()) == ["00325"]
    member = Party(name="Cliente Spa", vat_number="09876543217", tax_code="BNCLRA85B41H501Y",
                   sdi_code="ABCDEFG", address=Address("Via Verdi 9", "00100", "Roma", "RM"))
    assert _codes(build_fattura_xml(_invoice(buyer=member)), _groups()) == []


def test_a_group_seller_needs_the_member_tax_code():
    plain = build_fattura_xml(_invoice(buyer=Party(
        name="Cliente Spa", vat_number="01234567897", sdi_code="ABCDEFG",
        address=Address("Via Verdi 9", "00100", "Roma", "RM"))))
    assert _codes(plain, _groups(SELLER_GROUP)) == ["00322"]
    seller = Party(name="Studio Srl", vat_number="07643520567", tax_code="BNCLRA85B41H501Y",
                   address=Address("Via Roma 1", "20100", "Milano", "MI"))
    other = build_fattura_xml(_invoice(seller=seller, buyer=Party(
        name="Cliente Spa", vat_number="01234567897", sdi_code="ABCDEFG",
        address=Address("Via Verdi 9", "00100", "Roma", "RM"))))
    assert _codes(other, _groups(SELLER_GROUP)) == ["00321"]


# ── nessun codice inventato ────────────────────────────────────────────────


def test_the_new_modules_cite_only_official_codes():
    source = Path(__file__).parent.parent / "src" / "einvoice"
    cited: set[str] = set()
    for name in ("intent.py", "stamp_duty.py", "variations.py", "integrations.py",
                 "models.py", "parsing.py"):
        cited |= set(re.findall(r"\b00[0-4]\d{2}\b", (source / name).read_text(encoding="utf-8")))
    cited.discard("00000")           # il CAP di un indirizzo estero, non un codice
    assert cited <= set(SDI_ERRORS), sorted(cited - set(SDI_ERRORS))
    assert "00327" in SDI_ERRORS and SDI_ERRORS["00327"].family == "identity"

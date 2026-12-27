"""Reading an invoice back — the half of every integration that was missing.

The strongest property available here is the round trip: render an invoice,
parse it, and the two must agree. It exercises both directions at once and
catches an asymmetry the moment it appears.
"""
import re
from datetime import date
from decimal import Decimal
from xml.etree import ElementTree as ET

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
    TransmissionFormat,
    VatNature,
    compare_declared_totals,
    detect_standard,
    parse_invoice,
    profile_for,
    supported_countries,
)
from einvoice.errors import ValidationError
from einvoice.formats import get_renderer
from test_fatturapa_schema import SCHEMA

STANDARDS = ["fatturapa", "ubl", "cii"]
#: FatturaPA is Italy's format; rendering a German seller through it is not a
#: thing anyone does, so the cross-country sweep uses the EN 16931 pair.
EN16931 = ["ubl", "cii"]


def _italian(**kw) -> Invoice:
    base = {
        "number": "RT-1", "date": date(2026, 8, 24),
        "seller": Party(name="Studio Rossi", vat_number="07643520567",
                        address=Address("Via Roma 1", "20100", "Milano", "MI")),
        "buyer": Party(name="ACME Srl", vat_number="09876543217", sdi_code="ABCDEFG",
                       address=Address("Via Verdi 9", "00100", "Roma", "RM")),
        "lines": [LineItem("Consulenza", Decimal("10"), Decimal("100"), Decimal("22"))],
    }
    base.update(kw)
    return Invoice(**base)


def _rendered(invoice: Invoice, standard: str) -> bytes:
    return get_renderer(standard).render(invoice).content


# ── detection ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("standard", STANDARDS)
def test_format_is_detected_from_the_root_element(standard):
    assert detect_standard(_rendered(_italian(), standard)) == standard


def test_a_credit_note_is_still_recognised_as_ubl():
    """Credit notes live on a different UBL root; detection must know both."""
    cn = _italian(document_type=DocumentType.CREDIT_NOTE,
                  references=[DocumentReference("invoice", "INV-1", date(2026, 1, 1))])
    assert detect_standard(_rendered(cn, "ubl")) == "ubl"


def test_an_unrecognised_document_says_what_it_expected():
    with pytest.raises(ValidationError, match="FatturaPA"):
        detect_standard(b"<?xml version='1.0'?><purchaseOrder/>")


def test_malformed_xml_is_a_validation_error_not_a_crash():
    with pytest.raises(ValidationError, match="XML non valido"):
        parse_invoice(b"<not-closed")


def test_parsing_accepts_str_as_well_as_bytes():
    xml = _rendered(_italian(), "ubl").decode()
    assert parse_invoice(xml).number == "RT-1"


# ── round trip: the core property ──────────────────────────────────────────


@pytest.mark.parametrize("standard", STANDARDS)
def test_round_trip_preserves_the_money(standard):
    original = _italian(
        lines=[LineItem("A", Decimal("10"), Decimal("100"), Decimal("22")),
               LineItem("B", Decimal("2"), Decimal("55.55"), Decimal("10"))])
    restored = parse_invoice(_rendered(original, standard))

    assert restored.lines_total() == original.lines_total()
    assert restored.taxable_total() == original.taxable_total()
    assert restored.tax_total() == original.tax_total()
    assert restored.total_document() == original.total_document()


@pytest.mark.parametrize("standard", STANDARDS)
def test_round_trip_preserves_identity_and_parties(standard):
    original = _italian()
    restored = parse_invoice(_rendered(original, standard))

    assert restored.number == original.number
    assert restored.date == original.date
    assert restored.currency == original.currency
    assert restored.seller.vat_number == original.seller.vat_number
    assert restored.buyer.vat_number == original.buyer.vat_number
    assert restored.seller.address.city == original.seller.address.city
    assert restored.buyer.address.postcode == original.buyer.address.postcode


@pytest.mark.parametrize("office", ["ABC123", "ABCDEFG"])
def test_round_trip_preserves_who_the_file_is_for(office):
    """Un ente pubblico ha un codice di sei caratteri e il formato FPA12: letta senza il suo formato,
    la fattura non passava più i controlli che ne guardano la lunghezza."""
    public = len(office) == 6
    original = _italian(transmission_format=TransmissionFormat.PA if public else TransmissionFormat.PRIVATE)
    original.buyer.sdi_code = office
    restored = parse_invoice(_rendered(original, "fatturapa"))
    assert (restored.transmission_format, restored.recipient_code) == (original.transmission_format, office)
    restored.validate()
    assert (b"FPA12" if public else b"FPR12") in _rendered(restored, "fatturapa")


@pytest.mark.parametrize("standard", STANDARDS)
def test_round_trip_preserves_line_detail(standard):
    original = _italian(lines=[LineItem(
        "Abbonamento", Decimal("3"), Decimal("120"), Decimal("22"),
        unit_of_measure="MON", article_code="SKU-9",
        period_start=date(2026, 1, 1), period_end=date(2026, 3, 31))])
    line = parse_invoice(_rendered(original, standard)).lines[0]

    assert line.description == "Abbonamento"
    assert line.quantity == Decimal("3")
    assert line.unit_price == Decimal("120")
    assert line.vat_rate == Decimal("22")
    assert line.unit_of_measure == "MON"
    assert line.article_code == "SKU-9"
    assert line.period_start == date(2026, 1, 1)
    assert line.period_end == date(2026, 3, 31)


@pytest.mark.parametrize("standard", STANDARDS)
def test_round_trip_preserves_payment_details(standard):
    original = _italian(payments=[Payment(
        means=PaymentMeans.BANK_TRANSFER, due_date=date(2026, 9, 30),
        account=BankAccount("IT60X0542811101000000123456"))])
    restored = parse_invoice(_rendered(original, standard))

    assert restored.payments
    assert restored.payments[0].means is PaymentMeans.BANK_TRANSFER
    assert restored.payments[0].due_date == date(2026, 9, 30)
    assert restored.payments[0].account.iban == "IT60X0542811101000000123456"


@pytest.mark.parametrize("standard", STANDARDS)
def test_round_trip_preserves_references(standard):
    original = _italian(references=[
        DocumentReference("order", "PO-1"),
        DocumentReference("contract", "C-7"),
        # A DDT without its date is not a reference SdI accepts (DataDDT is
        # mandatory in DatiDDT), so the fixture carries one.
        DocumentReference("ddt", "DDT-3", date(2026, 8, 20)),
    ])
    restored = parse_invoice(_rendered(original, standard))
    kinds = {r.kind: r.doc_id for r in restored.references}

    assert kinds["order"] == "PO-1"
    assert kinds["contract"] == "C-7"
    assert kinds["ddt"] == "DDT-3"


@pytest.mark.parametrize("standard", EN16931)
def test_round_trip_preserves_attachments(standard):
    original = _italian(attachments=[Attachment(
        "spec.pdf", b"%PDF-1.4 payload", mime="application/pdf",
        description="Capitolato")])
    restored = parse_invoice(_rendered(original, standard))

    assert len(restored.attachments) == 1
    assert restored.attachments[0].content == b"%PDF-1.4 payload"
    assert restored.attachments[0].filename == "spec.pdf"


@pytest.mark.parametrize("standard", EN16931)
def test_round_trip_preserves_document_discounts(standard):
    original = _italian(allowances_charges=[
        AllowanceCharge(Decimal("25"), vat_rate=Decimal("22"), reason="Sconto")])
    restored = parse_invoice(_rendered(original, standard))

    assert restored.taxable_total() == original.taxable_total()
    assert any(a.amount == Decimal("25") and not a.is_charge
               for a in restored.allowances_charges)


@pytest.mark.parametrize("standard", STANDARDS)
def test_round_trip_preserves_line_discounts(standard):
    original = _italian(lines=[LineItem(
        "A", Decimal("2"), Decimal("100"), Decimal("22"),
        discounts=[AllowanceCharge(Decimal("15"), reason="promo")])])
    restored = parse_invoice(_rendered(original, standard))

    assert restored.lines[0].total == original.lines[0].total


@pytest.mark.parametrize("standard", STANDARDS)
def test_a_credit_note_stays_a_credit_note(standard):
    original = _italian(
        document_type=DocumentType.CREDIT_NOTE,
        references=[DocumentReference("invoice", "INV-1", date(2026, 1, 1))])
    restored = parse_invoice(_rendered(original, standard))

    assert restored.document_type.is_credit_note
    assert any(r.kind == "invoice" and r.doc_id == "INV-1" for r in restored.references)


# ── every country, both EN 16931 syntaxes ──────────────────────────────────


def _domestic(code: str) -> Invoice:
    from test_all_countries import _domestic_invoice

    return _domestic_invoice(code)


@pytest.mark.parametrize("code", sorted(supported_countries()))
@pytest.mark.parametrize("standard", EN16931)
def test_every_country_round_trips(code, standard):
    """A parser that works only for the country it was written against is a
    parser that will surprise someone."""
    profile = profile_for(code)
    kwargs = {} if profile.tax_scheme == "VAT" else {"tax_scheme": profile.tax_scheme}
    original = _domestic(code)
    xml = get_renderer(standard, **kwargs).render(original).content

    restored = parse_invoice(xml)

    assert restored.total_document() == original.total_document()
    assert restored.seller.vat_number == original.seller.normalized_vat()
    assert restored.currency == original.currency


# ── totals are recomputed, not believed ────────────────────────────────────


@pytest.mark.parametrize("standard", STANDARDS)
def test_declared_and_computed_totals_agree_on_our_own_output(standard):
    invoice = _italian()
    result = compare_declared_totals(_rendered(invoice, standard))

    assert result["declared"] == result["computed"] == invoice.total_document()
    assert result["difference"] == Decimal("0")


def test_a_supplier_whose_total_disagrees_with_their_lines_is_visible():
    """The reason totals are recomputed rather than read: a stated total that
    does not follow from the lines must not be imported as fact."""
    xml = _rendered(_italian(), "ubl").decode()
    tampered = xml.replace(
        "<cbc:PayableAmount currencyID=\"EUR\">1220.00</cbc:PayableAmount>",
        "<cbc:PayableAmount currencyID=\"EUR\">9999.00</cbc:PayableAmount>")
    assert tampered != xml, "fixture no longer matches the rendered total"

    result = compare_declared_totals(tampered)

    assert result["declared"] == Decimal("9999.00")
    assert result["computed"] == Decimal("1220.00")
    assert result["difference"] == Decimal("8779.00")


def test_a_header_only_profile_declares_a_total_but_carries_no_lines():
    """MINIMUM/BASIC WL are header-only by design, so the computed total is
    zero and the declared one is all there is — worth being explicit about."""
    from einvoice.formats.cii import FACTURX_PROFILES, build_cii_xml

    xml = build_cii_xml(_italian(), guideline=FACTURX_PROFILES["minimum"])
    parsed = parse_invoice(xml)
    assert parsed.lines == []

    result = compare_declared_totals(xml)
    assert result["declared"] == Decimal("1220.00")


# ── Italian specifics survive FatturaPA and only FatturaPA ─────────────────


def test_fatturapa_preserves_the_italian_blocks():
    original = _italian(stamp_duty=Decimal("2.00"), causale="Prestazione")
    restored = parse_invoice(_rendered(original, "fatturapa"))

    assert restored.stamp_duty == Decimal("2.00")
    assert restored.causale == "Prestazione"
    assert restored.recipient_code == "ABCDEFG"


def test_fatturapa_preserves_the_natura_subcode():
    """UBL narrows N6.3 to a single "AE" category; FatturaPA does not."""
    original = _italian(lines=[LineItem(
        "Subappalto", Decimal("1"), Decimal("100"), Decimal("0"),
        nature=VatNature.REVERSE_CHARGE_CONSTRUCTION_SUB)])
    restored = parse_invoice(_rendered(original, "fatturapa"))

    assert restored.lines[0].nature is VatNature.REVERSE_CHARGE_CONSTRUCTION_SUB


@pytest.mark.parametrize("nature", list(VatNature))
@pytest.mark.parametrize("standard", EN16931)
def test_every_natura_survives_en16931(standard, nature):
    """EN 16931 has one category where Italy has several natures (one "AE" for
    nine N6.x, one "E" for N2.1, N2.2, N4 and N5), so up to 0.12.0 the sub-code
    did not survive: N6.3 came back N6.9, N7 came back N2.2. Since 0.12.1 the
    line says its Natura in the item attribute the AgID mapping reads
    (BT-160 «Natura», campo 2.2.1.14), and every nature comes back as it was."""
    original = _italian(lines=[LineItem(
        "Voce", Decimal("1"), Decimal("100"), Decimal("0"), nature=nature)])
    restored = parse_invoice(_rendered(original, standard))

    assert restored.lines[0].nature is nature
    assert restored.lines[0].management_data == []       # the attribute is not data


@pytest.mark.parametrize("standard", EN16931)
def test_without_the_attribute_the_category_still_narrows_the_natura(standard):
    """A third party's file carries the category and nothing else: that loss is
    still the standard's, and still documented (docs/PARSING.md)."""
    original = _italian(lines=[LineItem(
        "Subappalto", Decimal("1"), Decimal("100"), Decimal("0"),
        nature=VatNature.REVERSE_CHARGE_CONSTRUCTION_SUB)])
    xml = _rendered(original, standard).decode()
    xml = re.sub(r"<(cac:AdditionalItemProperty|ram:ApplicableProductCharacteristic)>.*?"
                 r"</\1>", "", xml, flags=re.S)
    xml = xml.replace("N6.3 ", "")                  # the reason without the AgID code
    restored = parse_invoice(xml)

    assert restored.lines[0].nature is VatNature.REVERSE_CHARGE_OTHER
    assert restored.lines[0].nature.en16931_category == "AE"


def test_cii_basic_reads_the_natura_from_the_breakdown():
    """The BASIC profile has no item attributes: the breakdown's reason (BT-120,
    «Natura riferimento») names the nature when its category has only one."""
    from einvoice.formats.cii import FACTURX_PROFILES, build_cii_xml

    alone = _italian(lines=[LineItem("Corso", Decimal("1"), Decimal("100"), Decimal("0"),
                                     nature=VatNature.NOT_SUBJECT)])
    xml = build_cii_xml(alone, guideline=FACTURX_PROFILES["basic"])
    assert b"ApplicableProductCharacteristic" not in xml
    assert parse_invoice(xml).lines[0].nature is VatNature.NOT_SUBJECT

    # Two natures in one category ("E"): the breakdown names both, the line
    # neither, and the general nature of the family is what is left.
    both = _italian(lines=[
        LineItem("Corso", Decimal("1"), Decimal("100"), Decimal("0"), nature=VatNature.NOT_SUBJECT),
        LineItem("Visita", Decimal("1"), Decimal("50"), Decimal("0"), nature=VatNature.EXEMPT)])
    lines = parse_invoice(build_cii_xml(both, guideline=FACTURX_PROFILES["basic"])).lines
    assert [ln.nature for ln in lines] == [VatNature.EXEMPT, VatNature.EXEMPT]


# ── a parsed invoice is a usable invoice ───────────────────────────────────


@pytest.mark.parametrize("standard", STANDARDS)
def test_a_parsed_invoice_validates(standard):
    restored = parse_invoice(_rendered(_italian(), standard))
    restored.validate()


@pytest.mark.parametrize("standard", EN16931)
def test_a_parsed_invoice_can_be_re_rendered_to_the_same_totals(standard):
    """Receive, store, forward — the shape of any real AP workflow."""
    original = _italian(
        lines=[LineItem("A", Decimal("3"), Decimal("99.99"), Decimal("22"))])
    once = parse_invoice(_rendered(original, standard))
    twice = parse_invoice(_rendered(once, standard))

    assert twice.total_document() == once.total_document() == original.total_document()


def test_parse_invoice_can_be_told_the_format():
    xml = _rendered(_italian(), "ubl")
    assert parse_invoice(xml, standard="ubl").number == "RT-1"


def test_an_unknown_forced_format_lists_the_real_ones():
    with pytest.raises(ValidationError, match="fatturapa"):
        parse_invoice(_rendered(_italian(), "ubl"), standard="edifact")


# ── fidelity: what each format is contractually able to carry ─────────────


def _maximal() -> Invoice:
    """Every field the model has, so the round trip has something to lose."""
    from einvoice import SocialSecurityFund, WithholdingTax

    return Invoice(
        number="MAX-1", date=date(2026, 8, 24),
        seller=Party(name="Studio Rossi SRL", vat_number="07643520567",
                     tax_code="RSSMRA80A01H501U", country_code="IT",
                     tax_regime="RF19", email="info@studio.it",
                     registration_number="MI-123456",
                     address=Address("Via Roma 1", "20100", "Milano", "MI", "IT")),
        buyer=Party(name="ACME Srl", vat_number="09876543217",
                    tax_code="ACMTAX00X00X000X", country_code="IT",
                    sdi_code="ABCDEFG", email="ap@acme.it",
                    address=Address("Via Verdi 9", "00100", "Roma", "RM", "IT")),
        lines=[LineItem("Consulenza", Decimal("10"), Decimal("100.00"), Decimal("22"),
                        unit_of_measure="ORE", article_code="C-1",
                        period_start=date(2026, 1, 1), period_end=date(2026, 3, 31),
                        discounts=[AllowanceCharge(Decimal("50"), reason="Sconto")])],
        causale="Prestazione Q1", buyer_reference="PO-42",
        payments=[Payment(means=PaymentMeans.BANK_TRANSFER, due_date=date(2026, 9, 30),
                          account=BankAccount("IT60X0542811101000000123456",
                                              "Banca X", "Studio", "BCITITMM"))],
        withholdings=[WithholdingTax(Decimal("200"), Decimal("20"))],
        funds=[SocialSecurityFund("TC01", Decimal("4"), Decimal("40.00"),
                                  taxable=Decimal("1000"), vat_rate=Decimal("22"))],
        attachments=[Attachment("spec.pdf", b"%PDF-1.4", mime="application/pdf")],
        references=[DocumentReference("order", "PO-1", date(2026, 1, 5)),
                    DocumentReference("contract", "C-7"),
                    DocumentReference("ddt", "DDT-3", date(2026, 3, 20)),
                    DocumentReference("invoice", "INV-9", date(2026, 3, 1))],
        stamp_duty=Decimal("2.00"), art73=True, rounding=Decimal("0.01"),
        recipient_code="ABCDEFG",
    )


#: Fields no EN 16931 syntax models. Losing them through UBL/CII is the
#: standard's limitation, not ours — but it must stay a *known* list, so a new
#: silent loss shows up here as a failure rather than as a support ticket.
EN16931_CANNOT_CARRY = {
    # stamp_duty left this list in 0.12.1: the CIUS-IT zero mark (SAE) carries
    # it, and it comes back as the 2 euro the Agenzia counts.
    "recipient_code",  # CodiceDestinatario — SdI routing, not an EU concept
    "art73",           # art. 73 DPR 633/72
    "withholdings",    # ritenuta d'acconto
    "funds",           # cassa previdenziale
}


def test_fatturapa_is_lossless():
    """The format that is *meant* to be lossless has to actually be.

    Every one of these was silently dropped by the parser before: the ritenuta,
    the cassa, the attachments and the document discounts were rendered into
    the XML and then thrown away on the way back in.
    """
    original = _maximal()
    xml = _rendered(original, "fatturapa")
    # A round trip proves nothing on a file SdI discards. Twice the renderer wrote a field
    # where schema 1.2.3 has no place for it (the buyer's email, the buyer reference), the
    # parser read it back from the same wrong place, and this test called FatturaPA lossless.
    assert SCHEMA.validate(etree.fromstring(xml)), SCHEMA.error_log
    restored = parse_invoice(xml)

    for field in ("number", "date", "currency", "causale", "buyer_reference",
                  "stamp_duty", "rounding", "recipient_code", "art73"):
        assert getattr(restored, field) == getattr(original, field), field
    for role in ("seller", "buyer"):
        for field in ("name", "vat_number", "tax_code", "registration_number"):
            assert getattr(getattr(restored, role), field) \
                == getattr(getattr(original, role), field), f"{role}.{field}"
    assert restored.seller.email == original.seller.email
    # The second documented loss: the schema has no `Contatti` for the buyer. Before 0.10.1 the
    # renderer wrote it anyway and the parser read it back, so this test passed on files SdI
    # discards (00200).
    assert original.buyer.email and restored.buyer.email is None
    assert len(restored.withholdings) == 1
    assert restored.withholdings[0].amount == Decimal("200")
    assert len(restored.funds) == 1
    assert restored.funds[0].kind == "TC01"
    assert len(restored.attachments) == 1
    assert restored.attachments[0].content == b"%PDF-1.4"
    assert len(restored.references) == 4


def test_fatturapa_preserves_the_full_bank_details():
    original = _maximal()
    account = parse_invoice(_rendered(original, "fatturapa")).payments[0].account

    assert account.iban == "IT60X0542811101000000123456"
    assert account.holder == "Studio"
    assert account.bank_name == "Banca X"
    assert account.bic == "BCITITMM"


def test_a_buyer_reference_written_by_0_10_0_is_still_read():
    """Up to 0.10.0 BT-10 went into `CessionarioCommittente/RiferimentoAmministrazione`. SdI
    discarded those files, but they may sit in an archive."""
    root = etree.fromstring(_rendered(_italian(), "fatturapa"))
    etree.SubElement(root.find(".//CessionarioCommittente"),
                     "RiferimentoAmministrazione").text = "PO-42"
    assert parse_invoice(etree.tostring(root)).buyer_reference == "PO-42"


def test_a_line_level_order_does_not_carry_the_buyer_reference():
    """On an order covering some lines, `CodiceCommessaConvenzione` is BT-128, not BT-10."""
    invoice = _italian(buyer_reference="PO-42",
                       references=[DocumentReference("order", "PO-1", line_numbers=[1])])
    xml = _rendered(invoice, "fatturapa")
    assert b"PO-42" not in xml
    assert parse_invoice(xml).buyer_reference is None


@pytest.mark.parametrize("standard", EN16931)
def test_en16931_carries_everything_except_the_known_list(standard):
    """A regression fence around the documented losses.

    If a field starts disappearing that is not on the list, this fails — which
    is the only way a silent loss gets noticed before a customer finds it.
    """
    original = _maximal()
    restored = parse_invoice(_rendered(original, standard))

    for field in ("number", "date", "currency", "causale", "buyer_reference", "rounding",
                  "stamp_duty"):
        assert getattr(restored, field) == getattr(original, field), field
    for role in ("seller", "buyer"):
        for field in ("name", "vat_number", "tax_code", "registration_number", "email"):
            assert getattr(getattr(restored, role), field) \
                == getattr(getattr(original, role), field), f"{role}.{field}"
    assert len(restored.attachments) == 1
    assert len(restored.references) == 4
    assert restored.lines[0].article_code == "C-1"
    assert restored.lines[0].period_end == date(2026, 3, 31)


@pytest.mark.parametrize("standard", EN16931)
@pytest.mark.parametrize("field", sorted(EN16931_CANNOT_CARRY))
def test_the_documented_losses_really_are_losses(standard, field):
    """Pins the other direction: if one of these starts surviving, the docs and
    the PARSING.md table are wrong and should be updated."""
    original = _maximal()
    restored = parse_invoice(_rendered(original, standard))
    lost = getattr(restored, field)

    assert lost in (None, False, []), (
        f"{field} now survives {standard} — update docs/PARSING.md"
    )


@pytest.mark.parametrize("standard", EN16931)
def test_contact_email_survives_en16931(standard):
    """BG-6/BG-9 model it, so dropping it was our gap, not the standard's."""
    restored = parse_invoice(_rendered(_maximal(), standard))
    assert restored.seller.email == "info@studio.it"
    assert restored.buyer.email == "ap@acme.it"


def test_ubl_carries_the_payee_account_holder_and_bank():
    account = parse_invoice(_rendered(_maximal(), "ubl")).payments[0].account
    assert account.holder == "Studio"
    assert account.bic == "BCITITMM"


# ── documents nobody here rendered ─────────────────────────────────────────
# Round-tripping our own output proves the two halves agree with each other.
# It does not prove either agrees with the standard. These fixtures are shaped
# the way a third-party sender writes them.


def _third_party_ubl(*, base_quantity: str | None, price: str,
                     quantity: str, stated_total: str) -> str:
    base = (f'<cbc:BaseQuantity unitCode="C62">{base_quantity}</cbc:BaseQuantity>'
            if base_quantity else "")
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<Invoice xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2"
 xmlns:cbc="urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2"
 xmlns:cac="urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2">
 <cbc:ID>  X-1  </cbc:ID><cbc:IssueDate>2026-08-24</cbc:IssueDate>
 <cbc:InvoiceTypeCode>380</cbc:InvoiceTypeCode>
 <cbc:DocumentCurrencyCode>EUR</cbc:DocumentCurrencyCode>
 <cac:AccountingSupplierParty><cac:Party>
   <cac:PostalAddress><cbc:StreetName>A</cbc:StreetName><cbc:CityName>Milano</cbc:CityName>
   <cbc:PostalZone>20100</cbc:PostalZone>
   <cac:Country><cbc:IdentificationCode>IT</cbc:IdentificationCode></cac:Country></cac:PostalAddress>
   <cac:PartyTaxScheme><cbc:CompanyID>IT07643520567</cbc:CompanyID></cac:PartyTaxScheme>
   <cac:PartyLegalEntity><cbc:RegistrationName>Seller</cbc:RegistrationName></cac:PartyLegalEntity>
 </cac:Party></cac:AccountingSupplierParty>
 <cac:AccountingCustomerParty><cac:Party>
   <cac:PostalAddress><cbc:StreetName>B</cbc:StreetName><cbc:CityName>Roma</cbc:CityName>
   <cbc:PostalZone>00100</cbc:PostalZone>
   <cac:Country><cbc:IdentificationCode>IT</cbc:IdentificationCode></cac:Country></cac:PostalAddress>
   <cac:PartyLegalEntity><cbc:RegistrationName>Buyer</cbc:RegistrationName></cac:PartyLegalEntity>
 </cac:Party></cac:AccountingCustomerParty>
 <cac:InvoiceLine><cbc:ID>1</cbc:ID>
   <cbc:InvoicedQuantity unitCode="C62">{quantity}</cbc:InvoicedQuantity>
   <cbc:LineExtensionAmount currencyID="EUR">{stated_total}</cbc:LineExtensionAmount>
   <cac:Item><cbc:Name>Widget</cbc:Name><cac:ClassifiedTaxCategory><cbc:ID>S</cbc:ID>
     <cbc:Percent>22</cbc:Percent></cac:ClassifiedTaxCategory></cac:Item>
   <cac:Price><cbc:PriceAmount currencyID="EUR">{price}</cbc:PriceAmount>{base}</cac:Price>
 </cac:InvoiceLine></Invoice>"""


@pytest.mark.parametrize(("base", "price", "quantity", "stated"), [
    ("10", "50.00", "10", "50.00"),        # price per 10
    ("100", "12.00", "250", "30.00"),      # price per 100
    ("1000", "2.50", "3000", "7.50"),      # per-mille pricing
    ("1", "7.50", "4", "30.00"),           # explicit base of 1
    (None, "50.00", "10", "500.00"),       # no base quantity at all
])
def test_a_price_quoted_per_n_units_is_normalised(base, price, quantity, stated):
    """Wholesale prices are routinely quoted per 100 or per 1000, and both
    syntaxes express that by pairing the amount with a base quantity.

    Reading the amount and ignoring the base multiplies the line by that base:
    "50.00 per 10" with a quantity of 10 came out as 500.00 instead of 50.00 —
    a tenfold error on a perfectly valid document from a real supplier.
    """
    invoice = parse_invoice(_third_party_ubl(
        base_quantity=base, price=price, quantity=quantity, stated_total=stated))

    assert invoice.lines[0].total == Decimal(stated)


def test_a_third_party_document_agrees_with_its_own_stated_total():
    """The strongest check available on foreign input: what we compute from the
    lines has to match what the sender put in the totals block."""
    xml = _third_party_ubl(base_quantity="10", price="50.00",
                           quantity="10", stated_total="50.00")
    invoice = parse_invoice(xml)
    assert invoice.lines_total() == Decimal("50.00")
    assert invoice.total_document() == Decimal("61.00")   # + 22% VAT


def test_whitespace_around_values_is_stripped():
    """Pretty-printed XML from another system puts newlines inside elements."""
    invoice = parse_invoice(_third_party_ubl(
        base_quantity=None, price="50.00", quantity="1", stated_total="50.00"))
    assert invoice.number == "X-1"


FATTURAPA_WITHOUT_NAMESPACE = """<?xml version="1.0"?>
<FatturaElettronica versione="FPR12">
<FatturaElettronicaHeader>
<DatiTrasmissione><CodiceDestinatario>ABCDEFG</CodiceDestinatario></DatiTrasmissione>
<CedentePrestatore><DatiAnagrafici>
<IdFiscaleIVA><IdPaese>IT</IdPaese><IdCodice>07643520567</IdCodice></IdFiscaleIVA>
<Anagrafica><Denominazione>Seller</Denominazione></Anagrafica>
<RegimeFiscale>RF01</RegimeFiscale></DatiAnagrafici>
<Sede><Indirizzo>A</Indirizzo><CAP>20100</CAP><Comune>Milano</Comune>
<Nazione>IT</Nazione></Sede></CedentePrestatore>
<CessionarioCommittente><DatiAnagrafici>
<IdFiscaleIVA><IdPaese>IT</IdPaese><IdCodice>09876543217</IdCodice></IdFiscaleIVA>
<Anagrafica><Denominazione>Buyer</Denominazione></Anagrafica></DatiAnagrafici>
<Sede><Indirizzo>B</Indirizzo><CAP>00100</CAP><Comune>Roma</Comune>
<Nazione>IT</Nazione></Sede></CessionarioCommittente>
</FatturaElettronicaHeader><FatturaElettronicaBody>
<DatiGenerali><DatiGeneraliDocumento><TipoDocumento>TD01</TipoDocumento>
<Divisa>EUR</Divisa><Data>2026-08-24</Data><Numero>F-1</Numero>
</DatiGeneraliDocumento></DatiGenerali>
<DatiBeniServizi><DettaglioLinee><NumeroLinea>1</NumeroLinea>
<Descrizione>A</Descrizione><Quantita>1.00</Quantita>
<PrezzoUnitario>100.00</PrezzoUnitario><PrezzoTotale>100.00</PrezzoTotale>
<AliquotaIVA>22.00</AliquotaIVA></DettaglioLinee></DatiBeniServizi>
</FatturaElettronicaBody></FatturaElettronica>"""


def test_fatturapa_stripped_of_its_namespace_is_still_read():
    """Intermediaries do strip it, and a document that only parses when it has
    been through our own renderer is not a parser."""
    assert detect_standard(FATTURAPA_WITHOUT_NAMESPACE) == "fatturapa"
    invoice = parse_invoice(FATTURAPA_WITHOUT_NAMESPACE)
    assert invoice.number == "F-1"
    assert invoice.seller.vat_number == "07643520567"
    assert invoice.total_document() == Decimal("122.00")


def _as_written_before_0_11(xml: bytes | str) -> str:
    """The same invoice in the shape this package wrote up to 0.10.1.

    Since 0.11.0 a document allowance is a line typed SC/AC, which carries its
    VAT rate. Files in the old shape — a rate-less `ScontoMaggiorazione` in
    DatiGeneraliDocumento — are in every archive and still arrive from other
    software, so the reader that reconstructs the rate from the riepiloghi
    stays, and stays tested: here on the very files it was written for.
    """
    root = ET.fromstring(xml)
    body = root.find("FatturaElettronicaBody")
    doc = body.find("DatiGenerali/DatiGeneraliDocumento")
    beni = body.find("DatiBeniServizi")
    anchor = list(doc).index(doc.find("ImportoTotaleDocumento"))
    for det in beni.findall("DettaglioLinee"):
        kind = det.findtext("TipoCessionePrestazione")
        if kind not in ("SC", "AC"):
            continue
        beni.remove(det)
        block = ET.Element("ScontoMaggiorazione")
        ET.SubElement(block, "Tipo").text = "MG" if kind == "AC" else "SC"
        ET.SubElement(block, "Importo").text = det.findtext("PrezzoTotale").lstrip("-")
        doc.insert(anchor, block)
        anchor += 1
    return ET.tostring(root, encoding="unicode")


def test_a_document_charge_at_a_rate_no_line_uses_comes_back_at_its_own_rate():
    """`ScontoMaggiorazione` has no field for the VAT rate the charge belongs
    to, so the rate is read back from where the file does state it: the
    riepilogo of that rate (see ``_attribute_document_allowances``).

    That lookup only considered the rates some LINE uses. A charge at 5% on an
    invoice whose lines are all at 22% has a riepilogo of its own and nothing
    to be compared with, so it came back without a rate — and on re-issue
    landed on the first line's bucket: fifty euros taxed at 22% instead of 5%,
    eight euros and a half of VAT that the original never had.
    """
    original = Invoice(
        number="SC-1", date=date(2026, 8, 24),
        seller=Party(name="S", vat_number="07643520567",
                     address=Address("Via Roma 1", "20100", "Milano", "MI")),
        buyer=Party(name="B", vat_number="09876543217", sdi_code="ABCDEFG",
                    address=Address("Via Verdi 9", "00100", "Roma", "RM")),
        lines=[LineItem("A", Decimal("1"), Decimal("100"), Decimal("22"))],
        allowances_charges=[AllowanceCharge(Decimal("50"), is_charge=True,
                                            vat_rate=Decimal("5"))],
    )
    xml = _rendered(original, "fatturapa").decode()
    assert "<ImportoTotaleDocumento>174.50</ImportoTotaleDocumento>" in xml
    assert "<AliquotaIVA>5.00</AliquotaIVA>" in xml

    # In both shapes: the line written since 0.11.0, and the rate-less block
    # of the files written before it.
    for shape in (xml, _as_written_before_0_11(xml)):
        restored = parse_invoice(shape)
        assert restored.allowances_charges[0].vat_rate == Decimal("5")
        assert restored.allowances_charges[0].is_charge is True
        assert restored.total_document() == original.total_document()
        assert restored.tax_total() == original.tax_total()


def test_a_document_charge_nothing_can_place_is_left_without_a_rate():
    """Two charges and two riepiloghi that moved, neither matching exactly: the
    file does not say which went where, and guessing would move taxable amount
    from one rate to another while looking deliberate."""
    original = Invoice(
        number="SC-3", date=date(2026, 8, 24),
        seller=Party(name="S", vat_number="07643520567",
                     address=Address("Via Roma 1", "20100", "Milano", "MI")),
        buyer=Party(name="B", vat_number="09876543217", sdi_code="ABCDEFG",
                    address=Address("Via Verdi 9", "00100", "Roma", "RM")),
        lines=[LineItem("A", Decimal("1"), Decimal("100"), Decimal("22")),
               LineItem("B", Decimal("1"), Decimal("100"), Decimal("10"))],
        allowances_charges=[AllowanceCharge(Decimal("6"), vat_rate=Decimal("22")),
                            AllowanceCharge(Decimal("4"), vat_rate=Decimal("22"))],
    )
    xml = _rendered(original, "fatturapa")
    restored = parse_invoice(_as_written_before_0_11(xml))
    # One bucket moved by ten, and no single charge is ten.
    assert [ac.vat_rate for ac in restored.allowances_charges] == [None, None]

    # Written as lines there is nothing left to guess: each says its rate.
    exact = parse_invoice(xml)
    assert [ac.vat_rate for ac in exact.allowances_charges] == [Decimal("22"), Decimal("22")]
    assert [ac.amount for ac in exact.allowances_charges] == [Decimal("6"), Decimal("4")]
    assert len(exact.lines) == 2


@pytest.mark.parametrize("standard", EN16931)
def test_en16931_does_carry_the_rate_of_a_document_charge(standard):
    """UBL and CII have cac:TaxCategory / ram:CategoryTradeTax, so here the
    round trip is exact — including the stamp duty rendered as a zero-rated
    charge, which used to come back attracting the first line's VAT."""
    original = Invoice(
        number="SC-2", date=date(2026, 8, 24),
        seller=Party(name="S", vat_number="07643520567",
                     address=Address("Via Roma 1", "20100", "Milano", "MI")),
        buyer=Party(name="B", vat_number="09876543217", sdi_code="ABCDEFG",
                    address=Address("Via Verdi 9", "00100", "Roma", "RM")),
        lines=[LineItem("A", Decimal("1"), Decimal("100"), Decimal("22"))],
        allowances_charges=[AllowanceCharge(Decimal("50"), is_charge=True,
                                            vat_rate=Decimal("5"))],
        stamp_duty=Decimal("2.00"),
    )
    restored = parse_invoice(_rendered(original, standard))
    assert restored.total_document() == original.total_document()


# ── il lotto ──────────────────────────────────────────────────────────


def _lotto() -> str:
    """Due fatture nello stesso file, come le manda un fornitore."""
    from datetime import date
    from decimal import Decimal

    from einvoice import Address, Invoice, LineItem, Party, build_fattura_xml

    def one(number: str, amount: str) -> str:
        doc = Invoice(
            number=number, date=date(2026, 8, 27),
            seller=Party(name="Fornitore", vat_number="IT12345678903", country_code="IT",
                         tax_regime="RF01",
                         address=Address(street="Via Roma 1", postcode="20100", city="Milano")),
            buyer=Party(name="Cliente", vat_number="IT02786201533", country_code="IT",
                        address=Address(street="Via Verdi 9", postcode="00100", city="Roma")),
            lines=[LineItem("Voce", Decimal("1"), Decimal(amount), Decimal("22"))],
        )
        return build_fattura_xml(doc).decode()

    first, second = one("1", "100.00"), one("2", "250.00")
    start = second.index("<FatturaElettronicaBody>")
    end = second.index("</FatturaElettronicaBody>") + len("</FatturaElettronicaBody>")
    return first.replace("</p:FatturaElettronica>", second[start:end] + "</p:FatturaElettronica>")


def test_a_batch_no_longer_loses_every_invoice_after_the_first():
    """Il difetto: ``parse_invoice`` ne restituiva **una** e le altre sparivano
    senza un errore. Su un flusso di fatture ricevute significa che non entrano
    in contabilità e nessuno se ne accorge — il file è valido, il parsing non
    fallisce, e mancano dei soldi.
    """
    from einvoice.parsing import parse_invoices

    fatture = parse_invoices(_lotto())

    assert [f.number for f in fatture] == ["1", "2"]
    assert [str(f.total_document()) for f in fatture] == ["122.00", "305.00"]


def test_the_singular_parser_refuses_a_batch_instead_of_truncating_it():
    """Restituire la prima con un warning sarebbe ancora perdita di dati per
    chiunque non legga i log."""
    from einvoice.errors import ValidationError
    from einvoice.parsing import parse_invoice

    with pytest.raises(ValidationError, match="lotto"):
        parse_invoice(_lotto())


def test_a_single_invoice_still_parses_both_ways():
    """La correzione non deve rendere più scomodo il caso normale."""
    from einvoice.parsing import parse_invoice, parse_invoices

    singola = _lotto()[: _lotto().index("<FatturaElettronicaBody>")] + \
        _lotto()[_lotto().index("<FatturaElettronicaBody>"):]
    from datetime import date
    from decimal import Decimal

    from einvoice import Address, Invoice, LineItem, Party, build_fattura_xml

    doc = Invoice(
        number="7", date=date(2026, 8, 27),
        seller=Party(name="F", vat_number="IT12345678903", country_code="IT", tax_regime="RF01",
                     address=Address(street="Via Roma 1", postcode="20100", city="Milano")),
        buyer=Party(name="C", vat_number="IT02786201533", country_code="IT",
                    address=Address(street="Via Verdi 9", postcode="00100", city="Roma")),
        lines=[LineItem("Voce", Decimal("1"), Decimal("10.00"), Decimal("22"))],
    )
    xml = build_fattura_xml(doc).decode()
    assert parse_invoice(xml).number == "7"
    assert len(parse_invoices(xml)) == 1
    assert singola  # il lotto resta a due corpi


def test_parse_invoices_works_on_the_other_formats_too():
    """UBL e CII portano una fattura per file: la lista ne contiene una, così
    chi legge fatture in ingresso usa sempre la stessa funzione."""
    from datetime import date
    from decimal import Decimal

    from einvoice import Address, Invoice, LineItem, Party, build_ubl_xml
    from einvoice.parsing import parse_invoices

    doc = Invoice(
        number="9", date=date(2026, 8, 27),
        seller=Party(name="Seller", vat_number="DE136695976", country_code="DE",
                     address=Address(street="Str 1", postcode="10115", city="Berlin")),
        buyer=Party(name="Buyer", vat_number="DE811907980", country_code="DE",
                    address=Address(street="Str 2", postcode="80331", city="München")),
        lines=[LineItem("Item", Decimal("1"), Decimal("10.00"), Decimal("19"))],
    )
    assert len(parse_invoices(build_ubl_xml(doc))) == 1

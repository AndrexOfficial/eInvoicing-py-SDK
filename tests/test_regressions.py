"""Bugs found and fixed, each pinned so it cannot come back.

One test per defect, named for the behaviour rather than the fix, and written
so that reverting the corresponding change turns it red.
"""
import os
import pathlib
from datetime import date
from decimal import Decimal

import pytest

from einvoice import (
    Address,
    AllowanceCharge,
    Invoice,
    LineItem,
    Party,
    SocialSecurityFund,
    VatNature,
    WithholdingTax,
    profile_for,
)
from einvoice.formats import get_renderer
from einvoice.formats.cii import FACTURX_PROFILES, build_cii_xml
from einvoice.taxid import normalize_tax_id, validate_tax_id_full


def _invoice(**kw) -> Invoice:
    base = {
        "number": "FR-1",
        "date": date(2026, 8, 24),
        "seller": Party(name="S", vat_number="40303265045", country_code="FR",
                        address=Address("1 rue", "75001", "Paris", country="FR")),
        "buyer": Party(name="B", vat_number="136695976", country_code="DE",
                       address=Address("Haupt 1", "10115", "Berlin", country="DE")),
        "lines": [LineItem("Conseil", Decimal("2"), Decimal("150"), Decimal("20"))],
    }
    base.update(kw)
    return Invoice(**base)


# ── CII: a US tax id is not a VAT registration ─────────────────────────────


def _us_invoice() -> Invoice:
    return Invoice(
        number="US-1", date=date(2026, 8, 24),
        seller=Party(name="Acme Inc", vat_number="12-3456789", country_code="US",
                     address=Address("Main 1", "10001", "New York", country="US")),
        buyer=Party(name="Buyer LLC", vat_number="987654321", country_code="US",
                    address=Address("2nd", "94105", "San Francisco", country="US")),
        lines=[LineItem("Widget", Decimal("1"), Decimal("100"), Decimal("8.875"))],
        currency="USD",
    )


def test_sales_tax_seller_is_not_labelled_as_vat_registered():
    """UNCL 1153: "VA" means VAT registration, "FC" a fiscal number.

    Stamping a US EIN as "VA" asserts the seller is registered for a tax the
    United States does not levy.
    """
    xml = build_cii_xml(_us_invoice(), tax_scheme="STT").decode()
    assert '<ram:ID schemeID="FC">123456789</ram:ID>' in xml
    assert 'schemeID="VA"' not in xml


def test_vat_seller_is_still_labelled_va():
    xml = build_cii_xml(_invoice()).decode()
    assert '<ram:ID schemeID="VA">FR40303265045</ram:ID>' in xml


# ── CII: the header-only Factur-X profiles carry no lines ──────────────────


@pytest.mark.parametrize("profile", ["minimum", "basicwl"])
def test_header_only_profiles_emit_no_line_items(profile):
    """"BASIC WL" is literally "Basic Without Lines", and MINIMUM is smaller
    still. Emitting lines while declaring one of them produces a document that
    claims a profile it does not satisfy — a validating receiver rejects it."""
    xml = build_cii_xml(_invoice(), guideline=FACTURX_PROFILES[profile]).decode()
    assert "<ram:IncludedSupplyChainTradeLineItem>" not in xml


@pytest.mark.parametrize("profile", ["basic", "en16931", "extended", "xrechnung"])
def test_line_bearing_profiles_still_carry_lines(profile):
    xml = build_cii_xml(_invoice(), guideline=FACTURX_PROFILES[profile]).decode()
    assert xml.count("<ram:IncludedSupplyChainTradeLineItem>") == 1


@pytest.mark.parametrize("profile", sorted(FACTURX_PROFILES))
def test_totals_describe_the_whole_document_whatever_the_profile(profile):
    """Dropping the lines must not drop the money: the header totals still
    describe the entire invoice, which is the point of those profiles."""
    invoice = _invoice()
    xml = build_cii_xml(invoice, guideline=FACTURX_PROFILES[profile]).decode()
    assert f"<ram:GrandTotalAmount>{invoice.total_document():.2f}</ram:GrandTotalAmount>" in xml


# ── tax ids: France is the one country where the prefix is ambiguous ───────


def test_a_french_key_of_fr_is_not_mistaken_for_a_country_prefix():
    """The French VAT key is 2 characters from [0-9A-HJ-NP-Z] — which includes
    both F and R. So a bare "FR123456789" has the key "FR", and stripping those
    two characters as a country prefix leaves a 9-character stub that fails
    validation for a number that is perfectly well formed.
    """
    assert normalize_tax_id("FR", "FR123456789") == "FR123456789"
    # ...while a genuinely prefixed number still loses its prefix.
    assert normalize_tax_id("FR", "FRFR123456789") == "FR123456789"
    assert normalize_tax_id("FR", "FR40303265045") == "40303265045"


def test_the_real_french_number_validates_either_way():
    assert validate_tax_id_full("FR", "FR40303265045", pattern=None)
    assert validate_tax_id_full("FR", "40303265045", pattern=None)


def test_no_other_country_needs_the_guard():
    """If a second country ever gains an alphabetic-leading bare form, it needs
    its own minimum length — this is what would notice."""
    import re

    from einvoice.countries import _VAT_PATTERNS

    ambiguous = [
        code for code, pattern in _VAT_PATTERNS.items()
        if re.match(pattern, code + "0" * 11)
    ]
    assert ambiguous == ["FR"], f"new ambiguous country codes: {ambiguous}"


# ── country profiles: don't assert what you don't know ─────────────────────


def test_an_unprofiled_country_claims_no_usual_currency():
    """The generic fallback used to hint EUR, so a perfectly ordinary USD
    invoice from an unlisted country produced a spurious currency advisory."""
    generic = profile_for("ZZ")
    assert generic.currency_hint == ""

    invoice = Invoice(
        number="Z-1", date=date(2026, 8, 24),
        seller=Party(name="S", vat_number="X123", country_code="ZZ",
                     address=Address("a", "1", "c", country="ZZ")),
        buyer=Party(name="B", vat_number="Y456", country_code="ZZ",
                    address=Address("b", "2", "d", country="ZZ")),
        lines=[LineItem("X", Decimal("1"), Decimal("100"), Decimal("0"))],
        currency="USD",
    )
    assert invoice.check() == []


# ── money: the paths the unit tests do not reach ───────────────────────────


MONEY_CASES = {
    "zero-rated bucket plus stamp duty": {
        "lines": [LineItem("A", Decimal("1"), Decimal("1000"), Decimal("22")),
                  LineItem("Escluso", Decimal("1"), Decimal("50"), Decimal("0"),
                           nature=VatNature.EXCLUDED)],
        "stamp_duty": Decimal("2.00"),
    },
    "stamp duty with no zero-rated bucket to join": {"stamp_duty": Decimal("2.00")},
    "withholding, stamp and negative rounding": {
        "withholdings": [WithholdingTax(Decimal("200"), Decimal("20"))],
        "stamp_duty": Decimal("2.00"), "rounding": Decimal("-0.01"),
    },
    "social-security fund, stamp and a document discount": {
        "funds": [SocialSecurityFund(
            "TC01", Decimal("4"), Decimal("40.00"), vat_rate=Decimal("22"))],
        "allowances_charges": [AllowanceCharge(
            Decimal("30"), vat_rate=Decimal("22"), reason="Sconto")],
        "stamp_duty": Decimal("2.00"),
    },
    "line-level discounts": {
        "lines": [LineItem("A", Decimal("2"), Decimal("100"), Decimal("22"),
                           discounts=[AllowanceCharge(
                               Decimal("15"), reason="promo")])],
    },
}


def _italian(**kw) -> Invoice:
    base = {
        "number": "IT-1", "date": date(2026, 8, 24),
        "seller": Party(name="S", vat_number="07643520567",
                        address=Address("Via Roma 1", "20100", "Milano", "MI")),
        "buyer": Party(name="B", vat_number="09876543217", sdi_code="ABCDEFG",
                       address=Address("Via Verdi 9", "00100", "Roma", "RM")),
        "lines": [LineItem("A", Decimal("1"), Decimal("1000"), Decimal("22"))],
    }
    base.update(kw)
    return Invoice(**base)


@pytest.mark.parametrize("name", sorted(MONEY_CASES))
def test_both_syntaxes_agree_on_the_payable_total(name):
    from xml.etree import ElementTree as ET

    from einvoice.formats.cii import RAM

    invoice = _italian(**MONEY_CASES[name])
    cii = ET.fromstring(get_renderer("cii").render(invoice).content)
    ubl = ET.fromstring(get_renderer("ubl").render(invoice).content)
    cac = "{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}"
    cbc = "{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}"

    # BT-115 in both: PayableAmount and DuePayableAmount (until 0.12.0 this
    # compared CII's GrandTotalAmount, which carried the rounding by mistake).
    payable = ubl.find(f"{cac}LegalMonetaryTotal/{cbc}PayableAmount").text
    due = cii.find(f".//{{{RAM}}}DuePayableAmount").text
    assert payable == due == f"{invoice.total_document():.2f}"
    assert (cii.find(f".//{{{RAM}}}GrandTotalAmount").text
            == ubl.find(f"{cac}LegalMonetaryTotal/{cbc}TaxInclusiveAmount").text)


@pytest.mark.parametrize("name", sorted(MONEY_CASES))
def test_cii_tax_buckets_sum_to_the_declared_basis(name):
    from xml.etree import ElementTree as ET

    from einvoice.formats.cii import RAM

    invoice = _italian(**MONEY_CASES[name])
    root = ET.fromstring(get_renderer("cii").render(invoice).content)
    settlement = root.find("rsm:SupplyChainTradeTransaction/"
                           "ram:ApplicableHeaderTradeSettlement",
                           {"rsm": "urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100",
                            "ram": RAM})
    buckets = sum(
        Decimal(b.find(f"{{{RAM}}}BasisAmount").text)
        for b in settlement.findall(f"{{{RAM}}}ApplicableTradeTax")
    )
    basis = Decimal(settlement.find(
        f"{{{RAM}}}SpecifiedTradeSettlementHeaderMonetarySummation/"
        f"{{{RAM}}}TaxBasisTotalAmount").text)
    assert buckets == basis


# ── unit prices with more than two decimals ────────────────────────────────

PRICE_CASES = [
    ("3", "0.123456"),   # six decimals — the case that exposed it
    ("2.5", "40"),
    ("7", "1.005"),
    ("12", "0.0833"),    # a monthly twelfth
    ("1", "19.99"),
]


def _priced(quantity: str, price: str) -> Invoice:
    return Invoice(
        number="P-1", date=date(2026, 8, 24),
        seller=Party(name="S", vat_number="07643520567",
                     address=Address("Via Roma 1", "20100", "Milano", "MI")),
        buyer=Party(name="B", vat_number="09876543217", sdi_code="ABCDEFG",
                    address=Address("Via Verdi 9", "00100", "Roma", "RM")),
        lines=[LineItem("A", Decimal(quantity), Decimal(price), Decimal("22"))],
    )


@pytest.mark.parametrize(("quantity", "price"), PRICE_CASES)
@pytest.mark.parametrize("standard", ["ubl", "cii", "fatturapa"])
def test_the_printed_price_explains_the_printed_line_total(quantity, price, standard):
    """EN 16931: line net amount = round(quantity x price, 2).

    Rendering the unit price with two decimals broke this silently. A price of
    0.123456 was written as "0.12" beside a line total computed from the full
    value, so a receiver recomputing the line got a different answer — an
    internally inconsistent document, not merely a lossy one.
    """
    import re
    from decimal import ROUND_HALF_UP

    xml = get_renderer(standard).render(_priced(quantity, price)).content.decode()
    printed_price = re.search(
        r"(?:PriceAmount[^>]*|ChargeAmount|PrezzoUnitario)>([\d.]+)", xml).group(1)
    printed_total = re.search(
        r"(?:LineExtensionAmount[^>]*|LineTotalAmount|PrezzoTotale)>([\d.]+)", xml).group(1)

    expected = (Decimal(quantity) * Decimal(printed_price)).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP)
    assert expected == Decimal(printed_total)


@pytest.mark.parametrize(("quantity", "price"), PRICE_CASES)
@pytest.mark.parametrize("standard", ["ubl", "cii", "fatturapa"])
def test_a_fine_grained_price_survives_the_round_trip(quantity, price, standard):
    from einvoice import parse_invoice

    original = _priced(quantity, price)
    restored = parse_invoice(get_renderer(standard).render(original).content)
    assert restored.total_document() == original.total_document()


def test_ordinary_prices_still_print_with_two_decimals():
    """The fix must not make every invoice look strange."""
    from einvoice.money import fmt_price

    assert fmt_price(Decimal("100")) == "100.00"
    assert fmt_price(Decimal("19.99")) == "19.99"
    assert fmt_price(Decimal("0.5")) == "0.50"
    assert fmt_price(Decimal("0")) == "0.00"


def test_precision_beyond_six_decimals_is_capped():
    """FatturaPA caps the unit price at six decimals; so do we, rather than
    emitting a precision no format accepts."""
    from einvoice.money import fmt_price

    assert fmt_price(Decimal("0.1234567")) == "0.123457"


# ── amounts must be real numbers ───────────────────────────────────────────


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity", "sNaN"])
def test_a_non_finite_amount_is_refused_where_it_enters(value):
    """NaN and the infinities are valid Decimals and arithmetically contagious.

    One of them in a line price used to pass `validate()` untouched and then
    surface either as a document total of NaN or as an `InvalidOperation` from
    inside XML generation — both far from the mistake that caused them.
    """
    from einvoice.errors import ValidationError

    with pytest.raises(ValidationError, match="non finito"):
        LineItem("A", Decimal("1"), Decimal(value), Decimal("22"))


def test_an_unparseable_amount_names_the_value():
    from einvoice.errors import ValidationError

    with pytest.raises(ValidationError, match="non valido"):
        LineItem("A", Decimal("1"), "centoventi", Decimal("22"))


def test_a_non_finite_amount_from_json_is_refused_too():
    """JSON is the realistic entry point for someone else's data."""
    from einvoice import invoice_from_dict
    from einvoice.errors import ValidationError

    payload = {
        "number": "1", "date": "2026-08-24",
        "seller": {"name": "S", "vat_number": "07643520567",
                   "address": {"street": "a", "postcode": "20100",
                               "city": "Milano", "province": "MI"}},
        "buyer": {"name": "B", "vat_number": "09876543217", "sdi_code": "ABCDEFG",
                  "address": {"street": "b", "postcode": "00100",
                              "city": "Roma", "province": "RM"}},
        "lines": [{"description": "A", "quantity": "1",
                   "unit_price": "NaN", "vat_rate": "22"}],
    }
    with pytest.raises(ValidationError):
        invoice_from_dict(payload)


def test_ordinary_amounts_are_unaffected():
    line = LineItem("A", Decimal("2"), Decimal("19.99"), Decimal("22"))
    assert line.total == Decimal("39.98")


# ── money must not silently disappear ──────────────────────────────────────


def _one_line_at_22() -> dict:
    return {
        "number": "AC-1", "date": date(2026, 8, 24),
        "seller": Party(name="S", vat_number="07643520567",
                        address=Address("Via Roma 1", "20100", "Milano", "MI")),
        "buyer": Party(name="B", vat_number="09876543217", sdi_code="ABCDEFG",
                       address=Address("Via Verdi 9", "00100", "Roma", "RM")),
        "lines": [LineItem("A", Decimal("1"), Decimal("100"), Decimal("22"))],
    }


@pytest.mark.parametrize(("rate", "expected_total"), [
    ("22", "183.00"),   # the bucket already exists
    ("5", "174.50"),    # no line uses 5% — the charge needs its own riepilogo
    ("0", "172.00"),    # nor 0%
])
def test_a_document_charge_is_counted_whatever_its_rate(rate, expected_total):
    """A charge at a rate no line uses used to vanish from the totals while
    still being rendered into the XML — an invoice that under-bills by the
    amount of the charge and does not add up.
    """
    invoice = Invoice(**_one_line_at_22(), allowances_charges=[
        AllowanceCharge(Decimal("50"), is_charge=True, vat_rate=Decimal(rate))])

    assert invoice.total_document() == Decimal(expected_total)
    assert invoice.taxable_total() == Decimal("150.00")


def test_a_document_discount_at_an_unused_rate_is_counted_too():
    invoice = Invoice(**_one_line_at_22(), allowances_charges=[
        AllowanceCharge(Decimal("10"), vat_rate=Decimal("5"))])
    assert invoice.taxable_total() == Decimal("90.00")


def test_every_charge_appears_in_exactly_one_vat_bucket():
    """The riepiloghi must account for the whole document."""
    invoice = Invoice(**_one_line_at_22(), allowances_charges=[
        AllowanceCharge(Decimal("50"), is_charge=True, vat_rate=Decimal("5")),
        AllowanceCharge(Decimal("30"), is_charge=True, vat_rate=Decimal("0")),
        AllowanceCharge(Decimal("10"), vat_rate=Decimal("22")),
    ])
    summary = invoice.vat_summary()
    assert sum(v.taxable for v in summary) == invoice.taxable_total()
    assert {str(v.vat_rate) for v in summary} == {"22.00", "5.00", "0.00"}


# ── stamp duty survives every format, and moves no money in any ────────────


def test_stamp_duty_round_trips_through_every_format_without_moving_a_total():
    """Up to 0.12.0 UBL and CII rendered the bollo as a 2.00 out-of-scope
    charge, and reading it back with no rate sent it to the first line's
    bucket, where it attracted 22% VAT. Since 0.12.1 it is a zero-amount mark
    (CIUS-IT, BR-IT-DC-480) that comes back as the bollo, and no total moves.
    """
    from einvoice import parse_invoice

    original = Invoice(**_one_line_at_22(), stamp_duty=Decimal("2.00"))
    for standard in ("fatturapa", "ubl", "cii"):
        restored = parse_invoice(get_renderer(standard).render(original).content)
        assert restored.total_document() == original.total_document(), standard
        assert restored.stamp_duty == Decimal("2.00"), standard


def test_an_out_of_scope_charge_keeps_a_zero_rate_not_an_inherited_one():
    """A UBL written by 0.12.0 (or by another program) with the bollo as a 2.00
    charge in "O", no percent: it stays a charge, at rate zero."""
    from einvoice import parse_invoice

    xml = get_renderer("ubl").render(Invoice(**_one_line_at_22())).content.decode()
    xml = xml.replace(
        "<cac:TaxTotal>",
        "<cac:AllowanceCharge><cbc:ChargeIndicator>true</cbc:ChargeIndicator>"
        "<cbc:AllowanceChargeReason>Imposta di bollo</cbc:AllowanceChargeReason>"
        '<cbc:Amount currencyID="EUR">2.00</cbc:Amount><cac:TaxCategory><cbc:ID>O</cbc:ID>'
        "<cac:TaxScheme><cbc:ID>VAT</cbc:ID></cac:TaxScheme></cac:TaxCategory>"
        "</cac:AllowanceCharge><cac:TaxTotal>", 1)
    restored = parse_invoice(xml)
    stamp = next(a for a in restored.allowances_charges
                 if a.amount == Decimal("2.00"))
    assert stamp.vat_rate == Decimal("0"), "inherited the line's 22% instead"
    assert restored.stamp_duty is None          # no CIUS-IT mark: money, not a declaration


# ── 0.11.0 ─────────────────────────────────────────────────────────────────


def _italian(**kw) -> Invoice:
    base = {
        "number": "7/2026", "date": date(2026, 12, 1),
        "seller": Party(name="Trattoria da Mario S.r.l.", vat_number="07643520567",
                        address=Address("Via Roma 1", "20100", "Milano", "MI")),
        "buyer": Party(name="ACME S.p.A.", vat_number="09876543217", sdi_code="ABCDEFG",
                       address=Address("Via Verdi 9", "00100", "Roma", "RM")),
        "lines": [LineItem("Menu", Decimal("2"), Decimal("45"), Decimal("10"))],
    }
    base.update(kw)
    return Invoice(**base)


def test_a_certificate_is_judged_on_the_clock_it_was_dated_in(monkeypatch):
    """Validity is read in UTC; "today" was the LOCAL date. Just after local
    midnight the two differ, and every answer was a day off: this is the test
    that failed only when the suite ran between midnight and one."""
    from datetime import UTC, datetime

    import einvoice.signer as signer
    from einvoice import SigningCertificate

    class _JustAfterLocalMidnight(datetime):
        @classmethod
        def now(cls, tz=None):
            # 00:30 in Rome on the 4th is still 23:30 on the 3rd in UTC.
            return datetime(2026, 12, 3, 23, 30, tzinfo=UTC) if tz else datetime(2026, 12, 4, 0, 30)

    monkeypatch.setattr(signer, "datetime", _JustAfterLocalMidnight)
    cert = SigningCertificate(subject="CN=x", issuer="CN=y", serial_number="1",
                              valid_from=date(2026, 1, 1), valid_until=date(2026, 12, 3))

    assert not cert.is_expired(), "expired a day early: judged on the local date"
    assert cert.days_until_expiry() == 0


def test_a_consumer_abroad_needs_no_tax_identifier():
    """Outside Italy an invoice to a private person carries a name and an
    address. Requiring a VAT number or tax code for every buyer refused every
    B2C invoice of a German, French, British or American seller."""
    for code, tax_id, postcode in (("DE", "136695976", "10115"), ("FR", "40303265045", "75001"),
                                   ("GB", "434031494", "SW1A 1AA")):
        invoice = Invoice(
            number="B2C-1", date=date(2026, 12, 1),
            seller=Party(name="Seller", vat_number=tax_id, country_code=code,
                         address=Address("Main 1", postcode, "City", country=code)),
            buyer=Party(first_name="Anna", last_name="Muster", country_code=code,
                        address=Address("Weg 2", postcode, "Town", country=code)),
            lines=[LineItem("Dinner", Decimal("1"), Decimal("50"), Decimal("19"))],
        )
        invoice.validate()
        for standard in ("ubl", "cii"):
            assert get_renderer(standard).render(invoice).content.startswith(b"<?xml")


def test_italy_still_requires_the_buyer_to_be_identified():
    """SdI discards a file with neither IdFiscaleIVA nor CodiceFiscale (00417)."""
    buyer = Party(first_name="Anna", last_name="Rossi",
                  address=Address("Via Verdi 9", "00100", "Roma", "RM"))
    assert profile_for("IT").buyer_tax_id_required
    assert not profile_for("DE").buyer_tax_id_required
    with pytest.raises(Exception, match=r"P\.IVA oppure Codice Fiscale"):
        _italian(buyer=buyer).validate()


def test_a_document_with_no_lines_still_totals_and_checks():
    """`check()` promises never to raise. A credit note with a document
    discount and no lines yet took the rate of `lines[0]`: IndexError."""
    from einvoice import DocumentType

    draft = _italian(lines=[], document_type=DocumentType.CREDIT_NOTE,
                     allowances_charges=[AllowanceCharge(Decimal("5"))])
    assert draft.total_document() == Decimal("-5.00")
    assert isinstance(draft.check(), list)


@pytest.mark.parametrize(("doc_type", "code"), [("TD21", "00472"), ("TD27", "00472")])
def test_a_self_invoice_must_name_the_same_taxpayer_twice(doc_type, code):
    from einvoice import DocumentType

    with pytest.raises(Exception, match=code):
        _italian(document_type=DocumentType(doc_type)).validate()
    same = _italian(document_type=DocumentType(doc_type))
    same.buyer = Party(name=same.seller.name, vat_number=same.seller.vat_number,
                       sdi_code="ABCDEFG", address=same.seller.address)
    same.lines = [LineItem("Splafonamento", Decimal("1"), Decimal("100"), Decimal("22"))]
    same.validate()


@pytest.mark.parametrize("doc_type", ["TD17", "TD18", "TD19", "TD28"])
def test_an_integration_document_cannot_have_an_italian_supplier(doc_type):
    """00473: these types exist to integrate the invoice of a FOREIGN supplier."""
    from einvoice import DocumentType

    with pytest.raises(Exception, match="00473"):
        _italian(document_type=DocumentType(doc_type)).validate()


def test_a_plafond_self_invoice_cannot_carry_a_zero_rated_line():
    from einvoice import DocumentType

    invoice = _italian(document_type=DocumentType.SELF_INVOICE_PLAFOND,
                       lines=[LineItem("Voce", Decimal("1"), Decimal("100"), Decimal("0"),
                                       nature=VatNature.NOT_TAXABLE_DECLARATION_INTENT)])
    invoice.buyer = Party(name=invoice.seller.name, vat_number=invoice.seller.vat_number,
                          sdi_code="ABCDEFG", address=invoice.seller.address)
    with pytest.raises(Exception, match="00474"):
        invoice.validate()


@pytest.mark.parametrize("doc_type", ["TD16", "TD20", "TD22", "TD23", "TD29"])
def test_these_types_need_the_buyers_vat_number(doc_type):
    """00475 — a tax code alone is not enough for them."""
    from einvoice import DocumentType

    buyer = Party(name="Ditta Rossi", tax_code="RSSMRA80A01H501U", sdi_code="ABCDEFG",
                  address=Address("Via Verdi 9", "00100", "Roma", "RM"))
    with pytest.raises(Exception, match="00475"):
        _italian(document_type=DocumentType(doc_type), buyer=buyer).validate()
    _italian(document_type=DocumentType(doc_type)).validate()


def test_td29_exists_and_reaches_the_xml():
    """Specifiche tecniche 1.9 (1 April 2025): the report of an omitted or
    irregular invoice is its own type, no longer a TD20 self-invoice."""
    from einvoice import DocumentType, build_fattura_xml, parse_invoice

    report = _italian(document_type=DocumentType.OMITTED_INVOICE_REPORT)
    xml = build_fattura_xml(report)
    assert b"<TipoDocumento>TD29</TipoDocumento>" in xml
    assert parse_invoice(xml).document_type is DocumentType.OMITTED_INVOICE_REPORT
    assert DocumentType.OMITTED_INVOICE_REPORT.uncl1001 == "380"


def test_the_pdf_font_error_names_what_the_tried_fonts_lack(monkeypatch, tmp_path):
    """The message listed every character outside Latin-1 — including letters
    the font it had tried draws perfectly well — and repeated a font found
    under two paths."""
    pytest.importorskip("reportlab")
    import einvoice.pdf as pdf

    # A font that draws Latin-1 and nothing else, found under two paths.
    base = next((path for path in pdf.SYSTEM_FONT_CANDIDATES if os.path.isfile(path)), None)
    if base is None:
        pytest.skip("nessun font di sistema su questa macchina")
    twin = tmp_path / "a" / os.path.basename(base)
    twin.parent.mkdir()
    twin.write_bytes(pathlib.Path(base).read_bytes())
    monkeypatch.setattr(pdf, "SYSTEM_FONT_CANDIDATES", (base, str(twin)))

    with pytest.raises(pdf.PdfFontUnavailable) as raised:
        pdf.font_for_text(["Ăă \U0001F355"])       # Romanian letters and a slice of pizza
    message = str(raised.value)
    name = os.path.basename(base)
    # Named once among the fonts tried, however many paths it was found under.
    tried = message.split("Provati senza successo: ")[1].split(". ")[0]
    assert tried.split(", ") == [name]
    # Ă and ă are in every candidate: what it lacks is the pizza.
    assert "\U0001f355" in message.lower() or "🍕" in message
    assert "Ă" not in message.split("Provati")[0]


def test_the_pdf_font_advice_never_recommends_what_was_just_tried(monkeypatch):
    """«Provati senza successo: DejaVuSans.ttf. Passa un TrueType … con
    PdfBranding(font_path='DejaVuSans.ttf') … fonts-dejavu-core»: on a Debian
    image, where DejaVu is the system font, the advice sent the reader back to
    the font that had just failed. It is also why the test above, which counted
    the name in the whole message, was green on a Mac and red in CI: there the
    font tried has the very name the advice gave as its example."""
    import einvoice.pdf as pdf

    on_debian = pdf._font_advice(["DejaVuSans.ttf"])
    assert "DejaVu" not in on_debian and "fonts-dejavu-core" not in on_debian
    assert "PdfBranding(font_path=" in on_debian
    assert "fonts-noto-cjk" in on_debian and "fonts-noto-core" in on_debian

    all_tried = pdf._font_advice([font for font, _ in pdf._FONT_PACKAGES])
    assert "PdfBranding(font_path=" in all_tried
    assert "installalo" not in all_tried and "fonts-" not in all_tried

    # Nothing tried, or fonts no package here provides: the full advice.
    for tried in ([], ["Arial Unicode.ttf"]):
        full = pdf._font_advice(tried)
        assert "PdfBranding(font_path='DejaVuSans.ttf')" in full
        assert all(label in full for _, label in pdf._FONT_PACKAGES)

    # And the message is built from the fonts really tried, on any machine:
    # the first system font here stands in for DejaVu on Linux.
    pytest.importorskip("reportlab")
    base = next((path for path in pdf.SYSTEM_FONT_CANDIDATES if os.path.isfile(path)), None)
    if base is None:
        pytest.skip("nessun font di sistema su questa macchina")
    name = os.path.basename(base)
    monkeypatch.setattr(pdf, "SYSTEM_FONT_CANDIDATES", (base,))
    monkeypatch.setattr(pdf, "_FONT_PACKAGES", ((name, "pacchetto-del-font-provato"),
                                                ("Altro.ttf", "pacchetto-di-un-altro-font")))
    with pytest.raises(pdf.PdfFontUnavailable) as raised:
        pdf.font_for_text(["\U0001F355"])
    message = str(raised.value)
    assert message.count(name) == 1
    assert "pacchetto-del-font-provato" not in message
    assert "pacchetto-di-un-altro-font" in message


# ── 0.11.0: ciò che l'ambiente di mock ha fatto emergere ──────────────────
#
# Il verificatore dei controlli SdI e delle regole EN 16931, usato come
# oracolo sui documenti che il pacchetto stesso scrive, ha trovato difetti che
# il round trip col proprio parser non poteva vedere. Ognuno ha qui la sua
# guardia.


def test_a_document_discount_is_a_line_sdi_can_add_up():
    """SdI recomputes the taxable amount of each rate from the lines alone
    (check 00422, tolerance 1 euro). The document discount used to sit in
    `ScontoMaggiorazione` (2.1.1.8), which that formula does not count: every
    invoice with a document discount above one euro was a discarded file."""
    from xml.etree import ElementTree as ET

    from einvoice import AllowanceCharge, build_fattura_xml, parse_invoice
    from einvoice.mock import check_sdi_file

    invoice = _italian()
    invoice.allowances_charges = [AllowanceCharge(Decimal("15"), reason="Sconto fedeltà"),
                                  AllowanceCharge(Decimal("4"), is_charge=True)]
    xml = build_fattura_xml(invoice)
    root = ET.fromstring(xml)
    assert root.find("FatturaElettronicaBody/DatiGenerali/DatiGeneraliDocumento/"
                     "ScontoMaggiorazione") is None
    kinds = [line.findtext("TipoCessionePrestazione") for line in
             root.findall("FatturaElettronicaBody/DatiBeniServizi/DettaglioLinee")]
    assert kinds[-2:] == ["SC", "AC"]
    assert check_sdi_file(xml).findings == []
    # And it comes back as what it was: a document allowance, with its reason
    # and — which the old block could not carry — its rate.
    back = parse_invoice(xml)
    assert len(back.lines) == len(invoice.lines)
    assert [(a.amount, a.is_charge, a.reason) for a in back.allowances_charges] == [
        (Decimal("15"), False, "Sconto fedeltà"), (Decimal("4"), True, None)]
    assert all(a.vat_rate is not None for a in back.allowances_charges)
    assert back.total_document() == invoice.total_document()


def test_a_discount_line_written_by_someone_else_stays_a_line():
    """Only the exact shape this package writes is read back as a document
    allowance: a discount line with a quantity is a line of the invoice."""
    from einvoice import AllowanceCharge, build_fattura_xml, parse_invoice

    invoice = _italian()
    invoice.allowances_charges = [AllowanceCharge(Decimal("15"))]
    from xml.etree import ElementTree as ET

    root = ET.fromstring(build_fattura_xml(invoice))
    discount = next(line for line in
                    root.findall("FatturaElettronicaBody/DatiBeniServizi/DettaglioLinee")
                    if line.findtext("TipoCessionePrestazione") == "SC")
    quantity = ET.Element("Quantita")
    quantity.text = "1.00"
    discount.insert(list(discount).index(discount.find("Descrizione")) + 1, quantity)
    back = parse_invoice(ET.tostring(root))
    assert back.allowances_charges == []
    assert len(back.lines) == len(invoice.lines) + 1
    assert back.total_document() == invoice.total_document()


def test_a_seller_contact_can_be_written_at_all():
    """XRechnung demands the seller's contact name and telephone (BR-DE-5,
    BR-DE-6). The model had neither field, so a document declaring that CIUS
    could only ever be rejected."""
    from einvoice import parse_invoice, renderer_for_country

    seller = Party(name="Verkäufer GmbH", vat_number="DE136695976", country_code="DE",
                   email="rechnung@example.de", phone="+49 30 1234567",
                   contact_name="Buchhaltung",
                   address=Address("Hauptstr. 1", "10115", "Berlin", country="DE"))
    buyer = Party(name="Stadt Beispiel", vat_number="DE811907980", country_code="DE",
                  address=Address("Rathausplatz 1", "80331", "München", country="DE"))
    invoice = Invoice(number="R-1", date=date(2026, 12, 1), seller=seller, buyer=buyer,
                      lines=[LineItem("Beratung", Decimal("1"), Decimal("100"), Decimal("19"))],
                      buyer_reference="04011000-12345-06")
    for standard in ("ubl", "cii"):
        xml = renderer_for_country("DE", b2g=True, standard=standard).render(invoice).content
        back = parse_invoice(xml)
        assert (back.seller.contact_name, back.seller.phone, back.seller.email) == (
            "Buchhaltung", "+49 30 1234567", "rechnung@example.de"), standard
        assert back.buyer.phone is None and back.buyer.contact_name is None


def test_the_seller_telephone_in_fatturapa_is_whole_or_absent():
    """`Telefono` is 5–12 characters: a number that does not fit is left out,
    never cut — and what is written passes the official schema."""
    from einvoice import build_fattura_xml, parse_invoice
    from test_fatturapa_schema import assert_valid

    invoice = _italian()
    invoice.seller.phone = "+39 02 1234567"
    xml = assert_valid(invoice)
    assert b"<Telefono>+39021234567</Telefono>" in xml
    assert parse_invoice(xml).seller.phone == "+39021234567"
    invoice.seller.phone = "+39 02 1234567 int. 204"
    assert b"Telefono" not in build_fattura_xml(invoice)


def test_romania_gets_its_profile_without_being_asked():
    """e-Factura takes CIUS-RO between businesses exactly as towards the public
    sector. It used to be selected only with ``b2g=True``: the default document
    of a Romanian seller was one ANAF refuses."""
    from einvoice import CIUS_RO_CUSTOMIZATION, PEPPOL_CUSTOMIZATION, renderer_for_country

    def customization(code: str, **kwargs) -> str:
        seller = Party(name="S", vat_number={"RO": "14388698", "DE": "DE136695976",
                                             "NL": "004495445B01"}[code], country_code=code,
                       address=Address("Str. 1", "400001", "Cluj", "RO-CJ", country=code))
        invoice = Invoice(number="1", date=date(2026, 12, 1), seller=seller, buyer=seller,
                          lines=[LineItem("x", Decimal("1"), Decimal("1"), Decimal("19"))])
        text = renderer_for_country(code, **kwargs).render(invoice).text()
        return text.split("<cbc:CustomizationID>")[1].split("<")[0]

    assert customization("RO") == CIUS_RO_CUSTOMIZATION
    assert customization("RO", b2g=True) == CIUS_RO_CUSTOMIZATION
    # Where the national profile is only for the public sector, nothing changes.
    assert customization("DE") == PEPPOL_CUSTOMIZATION
    assert customization("NL") == PEPPOL_CUSTOMIZATION


def test_a_dutch_or_french_legal_identifier_says_which_register_it_is_from():
    """NLCIUS wants the KvK number labelled 0106 (BR-NL-1) and Chorus Pro finds
    the recipient by a SIRET labelled 0009. Written without a scheme, a right
    number was unfindable."""
    cases = {("NL", "12345678"): "0106", ("NL", "00000001234567890123"): "0190",
             ("FR", "123 456 789"): "0002", ("FR", "12345678901234"): "0009",
             ("IT", "MI-1234567"): None, ("NL", "ABC"): None, ("DE", "12345678"): None}
    for (code, number), scheme in cases.items():
        assert Party(name="x", country_code=code,
                     registration_number=number).legal_id_scheme() == scheme, (code, number)


def test_a_code_on_a_receipt_is_never_cut_by_a_long_label():
    """On 58 mm paper, or in a language with long labels, the line was cut at
    the paper width — taking the last characters of the lottery code with it."""
    from einvoice import CommercialDocument, ReceiptPayment, receipt_lines
    from einvoice.i18n import LOCALES

    for locale in LOCALES:
        doc = CommercialDocument(
            number="0001-0001", date=date(2026, 12, 1), locale=locale, fiscal=True,
            rt_serial="99MEX000001", lottery_code="ABCD1234",
            customer_tax_id="RSSMRA80A01H501U",
            lines=[LineItem.from_gross("Pane", 1, "3.00", 4)],
            payments=[ReceiptPayment("card", "3.00")])
        for width in (32, 42, 48):
            lines = receipt_lines(doc, width)
            for value in ("ABCD1234", "RSSMRA80A01H501U", "99MEX000001"):
                assert any(line.endswith(value) for line in lines), (locale, width, value)
            assert all(len(line) <= width for line in lines), (locale, width)

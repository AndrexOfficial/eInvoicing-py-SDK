"""Le cifre scritte con un'altra tastiera, e i segni invisibili di un copia e incolla.

Una tastiera giapponese scrive «１２３», una araba «١٢٣»; un numero copiato da una chat
porta con sé un segno di direzione che non si vede. Per Python sono cifre come le altre
(``isdigit``, ``\\d``, ``int``): il numero passava i controlli e finiva così com'era nel
file, che SdI scarta.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest

from einvoice import (
    Address,
    Invoice,
    LineItem,
    Party,
    get_renderer,
    parse_invoice,
    profile_for,
    validate_codice_fiscale,
)
from einvoice.errors import ValidationError
from einvoice.formats.facturae import build_facturae_xml

WIDE = str.maketrans("0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ",
                     "".join(chr(ord(c) + 0xFEE0) for c in "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"))
ARABIC = str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩")

NUMBERS = {
    "IT": "12345678903", "DE": "136695976", "FR": "40303265045", "ES": "A28015865",
    "PL": "5260250274", "BE": "0203201340", "AT": "U13585627", "NL": "004495445B01",
    "PT": "501442600", "CH": "CHE109322551",
}


def _spelled(number: str) -> dict[str, str]:
    return {
        "larghe": number.translate(WIDE),
        "arabe": number.translate(ARABIC),
        "segno di direzione": f"\u200e{number}\u200f",
        "spazio a larghezza zero": "\u200b".join(number),
        "BOM": f"\ufeff{number}",
        "trattini tipografici": f"{number[:3]}–{number[3:]}",
    }


@pytest.mark.parametrize("spelling", _spelled("0"))
@pytest.mark.parametrize("country", NUMBERS)
def test_a_tax_number_is_the_same_however_it_was_typed(country, spelling):
    typed = _spelled(NUMBERS[country])[spelling]
    profile = profile_for(country)
    assert profile.normalize_tax_id(typed) == NUMBERS[country]
    assert profile.validate_tax_id(typed)


def _invoice(seller_vat: str, buyer_code: str, postcode: str, country: str = "IT") -> Invoice:
    seller = Party(name="Trattoria", country_code=country, vat_number=seller_vat,
                   address=Address("Via Roma 1", postcode, "Milano", "MI", country))
    buyer = Party(name="Cliente", country_code="IT", tax_code=buyer_code,
                  address=Address("Via Po 2", "10100", "Torino", "TO"))
    return Invoice(number="1", date=date(2026, 12, 20), seller=seller, buyer=buyer,
                   lines=[LineItem("Pranzo", Decimal("1"), Decimal("10"), Decimal("10"))])


@pytest.mark.parametrize("standard", ["fatturapa", "ubl", "cii"])
@pytest.mark.parametrize("table", [WIDE, ARABIC], ids=["larghe", "arabe"])
def test_the_file_carries_ascii(standard, table):
    invoice = _invoice("12345678903".translate(table), "RSSMRA80A01H501U".translate(table),
                       "20100".translate(table))
    invoice.validate()
    content = get_renderer(standard).render(invoice)
    xml = getattr(content, "content", content)
    read = parse_invoice(xml)
    assert read.seller.vat_number == "12345678903"
    assert read.buyer.tax_code == "RSSMRA80A01H501U"
    if standard == "fatturapa":
        assert xml.isascii()


@pytest.mark.parametrize("table", [WIDE, ARABIC], ids=["larghe", "arabe"])
def test_a_spanish_file_carries_ascii(table):
    invoice = _invoice("A28015865".translate(table), "RSSMRA80A01H501U", "28001".translate(table),
                       "ES")
    invoice.seller.address = replace(invoice.seller.address, province="Madrid", city="Madrid")
    xml = build_facturae_xml(invoice)
    assert b"<TaxIdentificationNumber>A28015865<" in xml.replace(b"ESA28015865", b"A28015865")
    assert b"<PostCode>28001</PostCode>" in xml


@pytest.mark.parametrize("spelling", ["larghe", "arabe", "segno di direzione"])
def test_the_codice_fiscale_too(spelling):
    assert validate_codice_fiscale(_spelled("RSSMRA80A01H501U")[spelling])
    assert validate_codice_fiscale(_spelled("12345678903")[spelling])


def test_what_is_not_a_number_is_still_refused():
    for wrong in ("１２３４５６７８９０４", "一二三四五六七八九〇三", "12345678903x", "²²²²²²²²²²²"):
        assert not profile_for("IT").validate_tax_id(wrong)
    with pytest.raises(ValidationError, match="CAP"):
        _invoice("12345678903", "RSSMRA80A01H501U", "２０１００１").validate()

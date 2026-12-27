"""Lo scontrino come lo legge il cliente: anteprima, termica e PDF.

Una descrizione lunga perdeva la coda, e in italiano gli importi uscivano col
punto: «1234.56» si legge milleduecento. Le tre uscite dicono le stesse parole.
"""
from __future__ import annotations

import re
from datetime import date
from decimal import Decimal

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from einvoice import (
    CommercialDocument,
    DeliveryLine,
    DeliveryNote,
    Deposit,
    LineItem,
    Party,
    PosPaymentMethod,
    ReceiptPayment,
    ValidationError,
    deposit_lines,
    percent_discounts,
    print_receipt,
    receipt_lines,
)
from einvoice.i18n import LOCALES, number_marks
from einvoice.pdf import document_pdf, receipt_pdf
from test_pdf_branding import _pages

D = Decimal
DAY = date(2026, 12, 23)
LONG = "Kit frizione con volano bimassa, cuscinetto reggispinta e viti, per motore 2.0 diesel"


def _receipt(*lines: LineItem, **changes) -> CommercialDocument:
    fields: dict = {"number": "0001-0007", "date": DAY, "lines": list(lines) or [
        LineItem.from_gross("Kit", 1, "1234.56", 22)]}
    return CommercialDocument(**{**fields, **changes})


def _words(rows: list[str]) -> str:
    return " ".join(" ".join(rows).split())


# ── le cifre ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("locale", LOCALES)
def test_amounts_are_written_as_the_language_writes_them(locale):
    mark = number_marks(locale)[1]
    doc = _receipt(payments=[ReceiptPayment("cash", "1300")], tips=[ReceiptPayment("card", "2.5")])
    text = "\n".join(receipt_lines(doc, locale=locale))
    for amount in ("1234.56 EUR", "1011.93", "222.63", "1300.00", "65.44", "2.50"):
        assert amount.replace(".", mark) in text
    assert not re.search(r"\d\.\d" if mark == "," else r"\d,\d", text)


def test_quantities_and_rates_follow_the_same_rule():
    """«2.000 x 1,22» in italiano è duemila: gli zeri in coda non si scrivono."""
    rows = receipt_lines(_receipt(
        LineItem("Prosciutto", D("0.350"), D("40"), D("5.5")),
        LineItem("Viti", D("2.000"), D("1"), D(22)),
        LineItem("Bulloni", D("1E+3"), D("0.01"), D(22)),
        LineItem("Olio", D(2), D(10), D(22), discounts=percent_discounts("10", 2, "12.5"))))
    text = "\n".join(rows)
    for piece in ("  0,35 x 42,20", "  2 x 1,22", "  1000 x 0,01", "Sconto 12,5%", "IVA 5,5%"):
        assert piece in text


def test_the_receipt_of_a_deposit_writes_them_the_same_way():
    rows = deposit_lines(Deposit("C-4", DAY, "300", "confirmatory", method="card"))
    assert sum(row.endswith("300,00 EUR") or row.endswith("300,00") for row in rows) == 2


# ── le parole intere ───────────────────────────────────────────────────────


@pytest.mark.parametrize("width", [32, 42, 48])
def test_a_long_description_is_printed_whole(width):
    """Sulla carta restava «Kit frizione con volano bimassa,»: quale kit, non si sapeva."""
    doc = _receipt(LineItem.from_gross(LONG, 1, "812.40", 22))
    rows = receipt_lines(doc, width)
    start = next(i for i, row in enumerate(rows) if row.startswith("Kit frizione"))
    end = next(i for i in range(start, len(rows)) if rows[i].endswith("812,40"))
    assert _words(rows[start:end + 1]) == f"{LONG} 812,40"
    assert all(len(row) <= width for row in rows)
    assert all("812,40" not in row for row in rows[start:end]), "l'importo sta su una riga sola"


def test_a_name_wider_than_the_paper_goes_to_a_new_line():
    doc = _receipt(merchant="Officina Meccanica e Ricambi Originali Fratelli Bianchi",
                   merchant_details=["Via delle Industrie Metalmeccaniche 128 bis, 24126 Bergamo"],
                   footer=["Il reso si accetta entro trenta giorni con questo documento"])
    rows = receipt_lines(doc, 32)
    text = _words(rows)
    for whole in (doc.merchant, *doc.merchant_details, *doc.footer):
        assert whole in text
    assert all(len(row) <= 32 for row in rows)


def test_a_word_wider_than_the_paper_is_cut_into_pieces_and_kept():
    code = "ABCDEFGHIJ" * 9
    rows = receipt_lines(_receipt(LineItem.from_gross(code, 1, "5", 22)), 32)
    assert code in "".join(row.removesuffix("5,00").strip() for row in rows)


def test_a_page_of_text_does_not_become_a_metre_of_paper():
    rows = receipt_lines(_receipt(LineItem.from_gross("parola " * 5000, 1, "5", 22)), 42)
    assert len(rows) < 50 and any("..." in row and row.endswith("5,00") for row in rows)


@settings(max_examples=200, deadline=None)
@given(width=st.integers(1, 60), name=st.text(max_size=80), text=st.text(max_size=120),
       price=st.decimals("0.01", "999999.99", places=2))
def test_no_row_is_ever_wider_than_the_paper(width, name, text, price):
    doc = _receipt(LineItem.from_gross(text, 3, price, 22), merchant=name, merchant_details=[text],
                   payments=[ReceiptPayment("cash", price * 3)], customer_tax_id="RSSMRA80A01H501U")
    assert all(len(row) <= width for row in receipt_lines(doc, width))


# ── la stampante ───────────────────────────────────────────────────────────


class _Printer:
    def __init__(self) -> None:
        self.rows: list[tuple[str, dict]] = []
        self._now: dict = {}

    def set(self, **how) -> None:
        self._now = how

    def text(self, text: str) -> None:
        self.rows.append((text.removesuffix("\n"), self._now))

    def cut(self) -> None:
        pass


def test_the_name_of_the_shop_is_centred_once():
    """Il testo ha già i suoi spazi: centrato di nuovo dalla stampante finiva a
    destra, a metà strada fra il centro e il bordo."""
    printer = _Printer()
    doc = _receipt(merchant="Officina Meccanica e Ricambi Originali Fratelli Bianchi",
                   merchant_details=["Via Roma 1"])
    print_receipt(doc, printer, width=32)
    assert [row for row, _ in printer.rows] == receipt_lines(doc, 32)
    assert {how["align"] for _, how in printer.rows} == {"left"}
    bold = [row.strip() for row, how in printer.rows if how["bold"]]
    assert bold == ["Officina Meccanica e Ricambi", "Originali Fratelli Bianchi",
                    "TOTALE               1234,56 EUR"]


# ── il PDF ─────────────────────────────────────────────────────────────────


def test_the_pdf_says_the_same_words_as_the_paper():
    pytest.importorskip("reportlab")
    doc = _receipt(LineItem.from_gross(LONG, 1, "1812.40", 22), merchant="Officina Bianchi")
    page, = _pages(receipt_pdf(doc))
    printed = [row for row in receipt_lines(doc) if row]
    assert [text.text for text in page.texts if text.text] == printed
    assert f"{LONG} 1812,40" in _words(printed) and "1812,40 EUR" in _words(printed)


def test_the_wrong_function_says_which_one_to_call():
    """Chi stampa tutti i documenti con una funzione sola leggeva «CommercialDocument
    non è un documento stampabile»."""
    pytest.importorskip("reportlab")
    with pytest.raises(ValidationError, match=r"receipt_pdf\(doc\)") as caught:
        document_pdf(_receipt())
    assert isinstance(caught.value, TypeError), "chi intercettava TypeError lo fa ancora"
    with pytest.raises(TypeError, match="Invoice, Quote, ProForma, DeliveryNote"):
        document_pdf(object())
    shop = Party(name="Officina", country_code="IT")
    note = DeliveryNote(number="D1", date=DAY, seller=shop, buyer=shop, lines=[DeliveryLine("Kit", 1)])
    assert document_pdf(note).startswith(b"%PDF-")


@pytest.mark.parametrize("method", list(PosPaymentMethod))
def test_every_tender_keeps_its_amount(method):
    rows = receipt_lines(_receipt(payments=[ReceiptPayment(method, "1234.56")]), 32)
    assert sum(row.endswith("1234,56") for row in rows) >= 2

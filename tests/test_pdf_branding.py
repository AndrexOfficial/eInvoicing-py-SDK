"""Il vestito e l'impaginazione dei PDF: colore, filigrana, avviso, righe in più.

Le prove leggono il flusso di disegno della pagina (testo, posizione, corpo,
colore) e non solo se una parola c'è: una filigrana che copre le cifre, o una
descrizione stampata sopra l'unità di misura, contengono tutte le parole giuste.
"""
from __future__ import annotations

import base64
import re
import zlib
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

import pytest
from reportlab.pdfbase.pdfmetrics import stringWidth

from einvoice import (
    Address,
    AllowanceCharge,
    ArticleCode,
    CommercialDocument,
    DeliveryLine,
    DeliveryNote,
    DocumentReference,
    Invoice,
    LineItem,
    Party,
    PdfBranding,
    PdfFontUnavailable,
    Quote,
    TransportDetails,
    credit_note_for,
    document_pdf,
    group_for_deferred,
    receipt_pdf,
    system_unicode_font,
)
from einvoice.errors import ValidationError
from einvoice.i18n import LOCALES, NUMBER_MARKS, number_marks
from test_pdf import PNG, senza_font_di_sistema  # noqa: F401 - fixture

MM = 72 / 25.4
SELLER = Party(name="Ricambi Dimostrativi S.r.l.", vat_number="07643520567",
               address=Address("Via dell'Industria 12", "24126", "Bergamo", "BG"))
BUYER = Party(name="Officina Alfa S.n.c.", vat_number="09876543217", sdi_code="ABCDEFG",
              address=Address("Via Borgo Palazzo 88", "24125", "Bergamo", "BG"))
LONG_NAME = Party(
    name="Autofficina Carrozzeria Elettrauto e Soccorso Stradale Fratelli Bianchi di Bianchi "
         "Giovanni e Luca Società in Nome Collettivo", vat_number="09876543217", sdi_code="ABCDEFG",
    address=Address("Strada Provinciale per Cassano d'Adda chilometro 14, capannone 7/bis",
                    "24047", "Treviglio", "BG"))
DAY = date(2027, 1, 11)
BLUE, YELLOW = "#0B5FA5", "#FFC400"


# ── che cosa è disegnato ───────────────────────────────────────────────────


@dataclass
class Text:
    text: str
    x: float
    y: float
    font: str
    size: float
    colour: str

    @property
    def right(self) -> float:
        return self.x + stringWidth(self.text, self.font, self.size)


@dataclass
class Page:
    texts: list[Text] = field(default_factory=list)
    #: Le scritte ruotate: la filigrana.
    slanted: list[Text] = field(default_factory=list)
    #: ``(colore, x da, x a, y)``
    lines: list[tuple[str, float, float, float]] = field(default_factory=list)
    frames: list[tuple[float, float, float, float]] = field(default_factory=list)
    stream: str = ""

    def find(self, piece: str) -> Text:
        return next(t for t in self.texts if piece in t.text)

    def has(self, piece: str) -> bool:
        return any(piece in t.text for t in self.texts)

    def row(self, y: float) -> list[str]:
        return [t.text for t in sorted(self.texts, key=lambda t: t.x) if abs(t.y - y) < 0.01]


_FONTS = {"/F1": "Helvetica", "/F2": "Helvetica-Bold"}


def _pages(pdf: bytes) -> list[Page]:
    pages = []
    for raw in re.findall(rb"stream\r?\n(.*?)\r?\n?endstream", pdf, re.S):
        data = raw.strip()
        try:
            data = zlib.decompress(base64.a85decode(data[:-2]) if data.endswith(b"~>") else data)
        except (ValueError, zlib.error):
            continue
        if b" Tf " in data:
            pages.append(_page(data.decode("latin-1")))
    return pages


def _page(stream: str) -> Page:
    page, font, size, fill, stroke, slanted = Page(stream=stream), "", 0.0, "black", "black", False
    for row in stream.splitlines():
        if m := re.match(r"BT (/F\S+) (\S+) Tf ", row):
            font, size = _FONTS.get(m[1], m[1]), float(m[2])
        elif m := re.match(r"BT 1 0 0 1 (\S+) (\S+) Tm \((.*)\) Tj", row):
            text = re.sub(r"\\([0-7]{3}|.)", lambda e: chr(int(e[1], 8)) if len(e[1]) == 3 else e[1], m[3])
            text = text.encode("latin-1").decode("cp1252")
            (page.slanted if slanted else page.texts).append(
                Text(text, float(m[1]), float(m[2]), font, size, fill))
        elif row.endswith((" rg", " g")):
            fill = "black" if row in ("0 0 0 rg", "0 g") else row
        elif row.endswith((" RG", " G")):
            stroke = "black" if row in ("0 0 0 RG", "0 G") else row
        elif m := re.match(r"n (\S+) (\S+) m (\S+) \S+ l S", row):
            page.lines.append((stroke, float(m[1]), float(m[3]), float(m[2])))
        elif m := re.match(r"n (\S+) (\S+) (\S+) (\S+) re S", row):
            page.frames.append(tuple(float(v) for v in m.groups()))
        elif row.endswith(" cm") and not row.startswith("1 0 0 1"):
            slanted = True
        elif row == "Q":
            slanted, fill = False, "black"
    return page


def _line(i: int = 0, **changes: object) -> LineItem:
    base: dict = {"description": f"Articolo {i}", "quantity": Decimal("2"),
                  "unit_price": Decimal("80"), "vat_rate": Decimal("22"),
                  "unit_of_measure": "PZ", "article_code": f"DEM-{i:03d}"}
    return LineItem(**{**base, **changes})


def _invoice(*lines: LineItem, **changes: object) -> Invoice:
    base: dict = {"number": "FT-1/2027", "date": DAY, "seller": SELLER, "buyer": BUYER,
                  "lines": list(lines) or [_line()]}
    return Invoice(**{**base, **changes})


def _note(number: str = "A/12", day: date = date(2027, 1, 7), lines: int = 1, *,
          priced: bool = True, **changes: object) -> DeliveryNote:
    base: dict = {"lines": [DeliveryLine.from_line(_line(i), include_prices=priced)
                            for i in range(lines)], "buyer": BUYER}
    base.update(changes)
    return DeliveryNote(number, day, SELLER, base.pop("buyer"), base.pop("lines"), **base)


def _documents() -> dict[str, object]:
    quote = Quote("P-7", date(2027, 1, 5), SELLER, BUYER, [_line()])
    invoice = _invoice()
    return {"invoice": invoice, "quote": quote,
            "proforma": quote.to_proforma(number="PF-1", date=DAY), "delivery_note": _note(),
            "credit_note": credit_note_for(invoice, number="NC-1", date=DAY)}


DOCUMENTS = _documents()


def _print(document: object, *, info: object = (), locale: str | None = None,
           **branding: object) -> list[Page]:
    return _pages(document_pdf(document, branding=PdfBranding(**branding), info=info, locale=locale))


# ── il colore ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("wrong", ["red", "#12F", "#GG0000", "0B5FA5", "#0B5FA5FF", " #0B5FA5", 12])
def test_a_colour_that_is_not_one_is_refused_before_drawing(wrong):
    with pytest.raises(ValidationError, match="#RRGGBB"):
        PdfBranding(accent=wrong)
    # Il branding è modificabile: chi lo cambia dopo trova lo stesso controllo.
    branding = PdfBranding()
    branding.accent = wrong
    for print_it in (lambda: document_pdf(_invoice(), branding=branding),
                     lambda: receipt_pdf(CommercialDocument("1", DAY, [_line()]), branding=branding)):
        with pytest.raises(ValidationError, match="#RRGGBB"):
            print_it()


@pytest.mark.parametrize("name", DOCUMENTS)
def test_without_options_nothing_is_coloured_or_added(name):
    plain = _pages(document_pdf(DOCUMENTS[name]))
    assert [p.stream for p in _print(DOCUMENTS[name], accent="", watermark="", notice=" ")] == \
        [p.stream for p in plain]
    for page in plain:
        assert not page.slanted and not page.frames
        assert {t.colour for t in page.texts} <= {"black", ".35 g"}      # i codici, in grigio
        assert {colour for colour, *_ in page.lines} == {"black"}


def test_the_accent_is_on_the_title_the_header_rule_and_the_total():
    page, = _print(_invoice(), accent=BLUE)
    blue = ".043137 .372549 .647059"
    assert {t.text for t in page.texts if t.colour == f"{blue} rg"} == {
        "FATTURA", "TOTALE", "195.20 EUR"}
    assert [colour for colour, *_ in page.lines] == [f"{blue} RG"] * 2


def test_a_light_accent_colours_the_rules_and_leaves_the_text_black():
    """Giallo su bianco non si legge: il titolo e il totale restano neri."""
    page, = _print(_invoice(), accent=YELLOW)
    assert {t.colour for t in page.texts} == {"black", ".35 g"}
    assert [colour for colour, *_ in page.lines] == ["1 .768627 0 RG"] * 2


@pytest.mark.parametrize(("accent", "readable"), [
    ("#767676", True), ("#777777", False),         # i due lati di 4,5:1
    ("#000000", True), ("#FFFFFF", False), ("#c2410c", True), ("#38BDF8", False)])
def test_the_contrast_decides(accent, readable):
    page, = _print(_invoice(), accent=accent)
    title = page.find("FATTURA")
    if accent != "#000000":
        assert (title.colour != "black") is readable


# ── la filigrana ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("name", DOCUMENTS)
def test_the_watermark_is_drawn_before_anything_else(name):
    page, = _print(DOCUMENTS[name], watermark=" DEMO ")
    assert [t.text for t in page.slanted] == ["DEMO"]
    assert page.slanted[0].colour == ".92 g"
    assert page.stream.index("(DEMO)") < page.stream.index(f"({page.texts[0].text})")
    # Il testo sopra è lo stesso, nello stesso posto e dello stesso colore.
    assert page.texts == _print(DOCUMENTS[name])[0].texts


def test_the_watermark_is_on_every_page_and_stays_inside():
    pages = _print(_invoice(*(_line(i) for i in range(90))),
                   watermark="DOCUMENTO DIMOSTRATIVO SENZA VALORE")
    assert len(pages) > 2
    for page in pages:
        mark, = page.slanted
        assert page.stream.index("DIMOSTRATIVO") < page.stream.index("Tj", page.stream.index("Q\n"))
        # Lungo la diagonale di un A4 (364 mm), con margine alle due estremità.
        assert stringWidth(mark.text, mark.font, mark.size) <= 0.72 * 364 * MM


def test_on_a_long_receipt_the_watermark_repeats_along_the_paper():
    short = CommercialDocument("1", DAY, [_line()])
    long = CommercialDocument("1", DAY, [_line(i) for i in range(60)])
    once, = _pages(receipt_pdf(short, branding=PdfBranding(watermark="DEMO")))
    many, = _pages(receipt_pdf(long, branding=PdfBranding(watermark="DEMO")))
    assert len(once.slanted) == 1 and len(many.slanted) > 2


# ── l'avviso ───────────────────────────────────────────────────────────────


NOTICE = "Documento dimostrativo: non valido ai fini fiscali"


@pytest.mark.parametrize("name", DOCUMENTS)
def test_the_notice_is_framed_between_the_heading_and_the_parties(name):
    page, = _print(DOCUMENTS[name], notice=NOTICE)
    text, frame = page.find(NOTICE), page.frames[0]
    x, bottom, width, height = frame
    assert x < text.x and text.right < x + width and bottom < text.y < bottom + height
    assert page.find("Data: ").y > bottom + height and page.find("Cedente").y < bottom


def test_the_notice_is_on_the_first_page_only():
    pages = _print(_invoice(*(_line(i) for i in range(90))), notice=NOTICE)
    assert [page.has(NOTICE) for page in pages] == [True] + [False] * (len(pages) - 1)


def test_a_long_notice_wraps_inside_its_frame():
    page, = _print(_invoice(), notice=" ".join([NOTICE] * 6))
    x, bottom, width, height = page.frames[0]
    inside = [t for t in page.texts if bottom < t.y < bottom + height]
    assert len(inside) > 1 and all(t.right < x + width for t in inside)
    assert "".join(t.text + " " for t in inside).split() == (" ".join([NOTICE] * 6)).split()


def test_the_receipt_carries_the_notice_and_the_same_text():
    document = CommercialDocument("1", DAY, [_line()], merchant="Banco ricambi")
    plain, = _pages(receipt_pdf(document))
    page, = _pages(receipt_pdf(document, branding=PdfBranding(notice=NOTICE, accent=BLUE)))
    assert page.has(NOTICE) and len(page.frames) == 1
    assert [t.text for t in page.texts][1:] == [t.text for t in plain.texts]
    assert {t.colour for t in page.texts} == {"black"}


# ── le righe di chi emette ─────────────────────────────────────────────────


INFO = [("Veicolo", "AB123CD"), ("Rappresentante", "Agente 02"), ("Giro", "Bergamo nord"),
        ("Riferimento ordine", "OC-2027-000123")]


@pytest.mark.parametrize("name", DOCUMENTS)
def test_the_rows_stand_beside_the_parties_on_every_document(name):
    page, = _print(DOCUMENTS[name], info=INFO)
    party = page.find("Cedente")
    for label, value in INFO:
        left, right = page.find(label), page.find(value)
        assert left.y == right.y and party.right < left.x < right.x < 192 * MM
        assert left.font == "Helvetica-Bold" and right.font == "Helvetica"
    assert page.find("Veicolo").y == party.y


def test_a_row_without_a_value_is_not_printed():
    page, = _print(_invoice(), info=[("Veicolo", ""), ("Giro", None), ("Agente", "  "), ("Km", 0)])
    assert not page.has("Veicolo") and not page.has("Giro") and not page.has("Agente")
    assert page.has("Km") and page.has("0")


@pytest.mark.parametrize("wrong", [["Veicolo"], [("Veicolo",)], [("a", "b", "c")], ["ab"], [7],
                                   {"Veicolo": "AB123CD"}])
def test_a_row_that_is_not_a_pair_is_named(wrong):
    with pytest.raises(ValidationError, match="coppie"):
        document_pdf(_invoice(), info=wrong)


def test_a_long_name_gives_way_to_the_rows():
    page, = _print(_invoice(buyer=LONG_NAME), info=INFO)
    column = page.find("Veicolo").x
    names = [t for t in page.texts if t.x < column and t.y > page.find("Descrizione").y
             and t.size == 9]
    assert len(names) > 8 and all(t.right < column for t in names)


def test_too_many_rows_go_under_the_parties():
    many = [(f"Etichetta {i}", f"valore {i}") for i in range(70)]
    pages = _print(_invoice(), info=many)
    assert pages[0].find("Etichetta 0: valore 0").y < pages[0].find("Cessionario").y
    assert sum(page.has(f"Etichetta {i}: valore {i}") for page in pages for i in range(70)) >= 70


# ── codici, quantità, importi ──────────────────────────────────────────────


CODES = [ArticleCode("PRODUTTORE", "DEMO-BRK-DISC-280-22-V"), ArticleCode("EAN", "0000000000017"),
         ArticleCode("OE", "1K0 698 151 E")]


def test_a_priced_document_prints_every_code_under_the_description():
    page, = _print(_invoice(_line(article_code="DEM-FR-001", article_codes=CODES)))
    small = [t for t in page.texts if t.size == 7]
    joined = " · ".join(t.text for t in sorted(small, key=lambda t: -t.y))
    assert joined == ("Codice DEM-FR-001 · PRODUTTORE DEMO-BRK-DISC-280-22-V · EAN 0000000000017 · "
                      "OE 1K0 698 151 E")
    # Il tipo e il suo valore stanno sulla stessa riga.
    assert all(" " in t.text for t in small)
    assert _print(_invoice(_line(article_code="X", article_codes=[])), locale="de")[0].has("Art.-Nr. X")


def test_a_long_code_is_wrapped_in_its_column_and_not_cut():
    """La colonna tagliava a 14 caratteri: due articoli diversi uscivano uguali."""
    long_code = "DEM-FR-002-VENT-280-ANT-SX"
    page, = _print(DeliveryNote("1", DAY, SELLER, BUYER,
                                [DeliveryLine("Disco", Decimal("1"), "PZ", long_code)]))
    column = page.find("Descrizione").x
    pieces = sorted((t for t in page.texts if t.size == 8 and t.right < column
                     and t.y < page.find("Descrizione").y), key=lambda t: -t.y)
    assert "".join(t.text for t in pieces) == long_code and len(pieces) > 1


@pytest.mark.parametrize(("quantity", "printed"), [
    ("2.000", "2 PZ"), ("1E+1", "10 PZ"), ("0.5", "0.5 PZ"), ("1200", "1200 PZ")])
def test_a_quantity_is_not_read_as_a_thousand(quantity, printed):
    """Un magazzino con tre decimali stampava «2.000»: in italiano è duemila."""
    page, = _print(_invoice(_line(quantity=Decimal(quantity))))
    assert page.has(printed) and not page.has("2.000 ")
    note, = _print(DeliveryNote("1", DAY, SELLER, BUYER,
                                [DeliveryLine("Olio", Decimal(quantity), "PZ")]))
    assert note.has(printed.removesuffix(" PZ")) and not note.has("2.000")


@pytest.mark.parametrize("price, printed", [
    ("3.333", "3.333"), ("0.1234", "0.1234"), ("1234.5670", "1 234.567"),
    ("80", "80.00"), ("80.000", "80.00"), ("12.5", "12.50"),
    ("8.196721", "8.20")])                       # 10,00 IVA compresa: nessuno l'ha pattuito
def test_a_price_keeps_the_decimals_of_its_price_list(price, printed):
    """«10 × 3.33 = 33.33» non torna: il listino diceva 3,333."""
    page, = _print(_invoice(_line(quantity=Decimal(10), unit_price=Decimal(price))))
    note, = _print(DeliveryNote("1", DAY, SELLER, BUYER, [DeliveryLine(
        "Lampada", Decimal(10), "PZ", unit_price=Decimal(price), vat_rate=Decimal(22))]))
    for sheet in (page, note):
        assert printed in [t.text for t in sheet.texts]


def test_the_figures_follow_the_language_when_asked():
    invoice = _invoice(_line(quantity=Decimal("1.5"), unit_price=Decimal("1234.5"),
                             vat_rate=Decimal("22")))
    plain, = _print(invoice)
    assert plain.has("1 851.75") and plain.has("1.5 PZ") and plain.has("2 259.14 EUR")
    italian, = _print(invoice, localized_numbers=True)
    assert italian.has("1.851,75") and italian.has("1,5 PZ") and italian.has("2.259,14 EUR")
    english, = _print(invoice, localized_numbers=True, locale="en")
    assert english.has("1,851.75") and english.has("1.5 PZ")
    french, = _print(invoice, localized_numbers=True, locale="fr")
    assert french.has("1 851,75")


def test_every_language_has_its_number_marks():
    assert set(NUMBER_MARKS) == set(LOCALES)
    assert number_marks("it-IT") == (".", ",") and number_marks("en") == (",", ".")
    assert all(group != decimal for group, decimal in NUMBER_MARKS.values())


# ── più pagine ─────────────────────────────────────────────────────────────


def test_the_pages_of_a_long_document_say_which_document_and_how_many():
    pages = _print(_invoice(*(_line(i) for i in range(90))))
    count = len(pages)
    assert count > 2
    for number, page in enumerate(pages, start=1):
        assert page.has(f"{number}/{count}")
        assert page.has("FATTURA N. FT-1/2027 · Data: 11/01/2027 · Ricambi Dimostrativi S.r.l.") \
            is (number > 1)
    assert not _print(_invoice())[0].has("1/1")


@pytest.mark.parametrize("lines", range(14, 34))
def test_a_line_stays_whole_across_pages(lines):
    """Codici e sconti con la loro riga: «— Sconto 5%» in cima a una pagina non
    dice di che cosa."""
    pages = _print(_invoice(*(
        _line(i, article_codes=CODES, discounts=[AllowanceCharge(Decimal("8"), reason="5%")])
        for i in range(lines))))
    assert sum(t.text.startswith("Articolo ") for page in pages for t in page.texts) == lines
    for page in pages:
        table = [t.text for t in page.texts if t.x < 52 and t.text.startswith(("Articolo ", "— "))]
        assert table == [text for i in range(0, len(table), 2)
                         for text in (table[i], "— Sconto 5%")]
        assert all(text.startswith("Articolo ") for text in table[::2])


def _deferred(notes: int, lines: int) -> Invoice:
    group = group_for_deferred(
        _note(f"A/{n}", date(2027, 1, 4 + n), lines) for n in range(1, notes + 1))[0]
    return group.to_invoice(number="FT-9/2027", date=date(2027, 1, 31))


def test_a_deferred_invoice_shows_the_note_of_each_line_again_on_a_new_page():
    pages = _print(_deferred(6, 9))
    assert len(pages) > 1
    current = None
    for number, page in enumerate(pages):
        table = page.find("Descrizione").y
        body = sorted((t for t in page.texts if t.y < table and t.x < 52), key=lambda t: -t.y)
        if number and body and body[0].text.startswith(("DDT", "Articolo")):
            assert body[0].text.startswith("DDT N. A/")      # mai righe senza il loro DDT
        for text in body:
            if text.text.startswith("DDT N. "):
                current = text.text
            elif text.text == "Articolo 0":
                assert current is not None
    headings = [t.text for page in pages for t in page.texts
                if t.font == "Helvetica-Bold" and t.text.startswith("DDT N. ")]
    assert list(dict.fromkeys(headings)) == [
        f"DDT N. A/{n} — {4 + n:02d}/01/2027" for n in range(1, 7)]
    assert len(headings) > 6                     # ripetuto dove la pagina cambia a metà


def test_a_line_of_no_note_does_not_look_like_part_of_the_last_one():
    invoice = _deferred(2, 1)
    invoice.lines += [_line(7, description="Spese di trasporto", article_code=None)]
    page, = _print(invoice)
    last, carriage = [t for t in page.texts if t.text.startswith(("Articolo", "Spese"))][-2:]
    ordinary, = _print(_invoice(_line(0), _line(7, description="Spese di trasporto")))
    first, second = [t for t in ordinary.texts if t.text.startswith(("Articolo", "Spese"))]
    assert last.y - carriage.y > first.y - second.y + 1


def test_one_delivery_note_has_no_heading_of_its_own():
    """Un DDT solo copre tutta la fattura: è già fra i riferimenti."""
    page, = _print(_deferred(1, 3))
    assert [t.text for t in page.texts if "DDT" in t.text] == ["Riferimenti: DDT N. A/1 — 05/01/2027"]


@pytest.mark.parametrize(("document", "closing"), [
    (lambda n: _note(lines=n), "Firma del destinatario"),
    (lambda n: _note(lines=n, priced=False), "Firma del destinatario"),
    (lambda n: _invoice(*(_line(i) for i in range(n))), "TOTALE"),
    (lambda n: _invoice(*(_line(i, article_codes=CODES) for i in range(n))), "TOTALE"),
])
def test_what_closes_a_document_is_never_alone_on_a_page(document, closing):
    """Le firme, o il totale, su un foglio senza merce non provano nulla."""
    for n in range(1, 75):
        last = _print(document(n))[-1]
        assert last.find(closing).y > 20 * MM                        # sopra il piè di pagina
        assert any(t.text.startswith("Articolo ") for t in last.texts), n


# ── nulla sopra a nulla ────────────────────────────────────────────────────


WORDY = "Disco freno ventilato anteriore con rivestimento antiossidante e viti di fissaggio"
#: Parole corte: ogni riga arriva a un paio di millimetri dal suo limite.
FILLED = "di " * 120
CROWDED = {
    "importi enormi": lambda: _invoice(_line(
        quantity=Decimal("123456.789"), unit_price=Decimal("98765.4321"), unit_of_measure="CONFEZIONE",
        description=WORDY)),
    "un milione": lambda: _invoice(_line(quantity=Decimal("1"), unit_price=Decimal("1234567.89"))),
    "parole senza spazi": lambda: _invoice(
        _line(description="X" * 300, article_code="A" * 80), buyer=Party(
            name="Y" * 200, vat_number="09876543217", sdi_code="ABCDEFG", address=BUYER.address)),
    "motivo lungo": lambda: _invoice(
        _line(discounts=[AllowanceCharge(Decimal("5"), reason=WORDY * 2)]),
        allowances_charges=[AllowanceCharge(Decimal("5"), reason=WORDY * 2, vat_rate=Decimal("22"))]),
    "DDT con prezzi": lambda: DeliveryNote(
        "1", DAY, SELLER, LONG_NAME, [DeliveryLine(
            WORDY * 2, Decimal("1200.5"), "CONFEZIONE", "DEM-FR-002-VENT-280-ANTERIORE",
            unit_price=Decimal("12345.67"), vat_rate=Decimal("22"), article_codes=CODES)],
        transport=TransportDetails(goods_appearance=WORDY)),
    "DDT con le righe piene": lambda: DeliveryNote("1", DAY, SELLER, BUYER, [DeliveryLine(
        FILLED, Decimal(2), unit, unit_price=Decimal(80), vat_rate=Decimal(22))
        for unit in ("PZ", "CONFEZIONE")]),
    "DDT senza prezzi, righe piene": lambda: DeliveryNote("1", DAY, SELLER, BUYER, [
        DeliveryLine(FILLED, Decimal(2), unit) for unit in ("PZ", "CONFEZIONE")]),
    "DDT senza prezzi": lambda: DeliveryNote(
        "1", DAY, SELLER, LONG_NAME, [DeliveryLine(
            WORDY * 3, Decimal("1200.5"), "CONFEZIONE", "DEM-FR-002-VENT-280-ANTERIORE",
            article_codes=CODES)]),
    "molti riferimenti": lambda: _invoice(references=[
        DocumentReference("ddt", f"A/{n}", date(2027, 1, 7)) for n in range(40)]),
}


@pytest.mark.parametrize("name", CROWDED)
@pytest.mark.parametrize("localized", [False, True])
def test_no_text_is_printed_over_another_or_off_the_page(name, localized):
    """Fino a 0.12.1 una descrizione lunga finiva sopra l'unità di misura del DDT, un
    totale oltre il milione sopra la parola «TOTALE», un codice senza spazi fuori
    dal foglio."""
    for page in _print(CROWDED[name](), localized_numbers=localized, info=INFO, notice=NOTICE):
        for text in page.texts:
            assert text.x >= 17.9 * MM and text.right <= 192.1 * MM, text
        for one in page.texts:
            for other in page.texts:
                if one is not other and abs(one.y - other.y) < 1 and one.x <= other.x:
                    assert one.right <= other.x + 0.1, (one, other)


@pytest.mark.parametrize("price", [None, Decimal("1234.56")])
def test_a_full_description_leaves_the_unit_its_size(price):
    """Una cella che non entra si stampa più piccola: quelle di sempre entrano."""
    note, = _print(DeliveryNote("1", DAY, SELLER, BUYER, [DeliveryLine(
        FILLED, Decimal("120.5"), unit, unit_price=price, vat_rate=Decimal(22))
        for unit in ("PZ", "CONF")]))
    assert {t.size for t in note.texts if t.text in ("PZ", "CONF", "120.5", "1 234.56")} == {8.0}


# ── font e nome del file ───────────────────────────────────────────────────


@pytest.mark.parametrize("branding", [{"watermark": "ΔΕΙΓΜΑ"}, {"notice": "Образец"}])
def test_the_font_is_asked_about_the_new_texts_too(branding, senza_font_di_sistema):  # noqa: F811
    with pytest.raises(PdfFontUnavailable):
        _print(_invoice(), **branding)
    with pytest.raises(PdfFontUnavailable):
        receipt_pdf(CommercialDocument("1", DAY, [_line()]), branding=PdfBranding(**branding))


@pytest.mark.parametrize("document", [
    lambda: _invoice(_line(discounts=[AllowanceCharge(Decimal("1"), reason="έκπτωση")])),
    lambda: _invoice(_line(article_codes=[ArticleCode("ΚΩΔ", "1")])),
    lambda: _invoice(_line(unit_of_measure="τεμ")),
    lambda: _invoice(allowances_charges=[
        AllowanceCharge(Decimal("1"), reason="έκπτωση", vat_rate=Decimal("22"))]),
])
def test_every_text_of_a_line_is_checked_before_printing(document, senza_font_di_sistema):  # noqa: F811
    """Il motivo di uno sconto non era fra i testi controllati: usciva «???»."""
    with pytest.raises(PdfFontUnavailable):
        document_pdf(document())
    with pytest.raises(PdfFontUnavailable):
        document_pdf(_invoice(), info=[("Όχημα", "1")])


@pytest.mark.skipif(system_unicode_font() is None, reason="nessun font Unicode di sistema")
def test_a_receipt_with_its_own_logo_keeps_the_font_of_the_branding(monkeypatch):
    """``logo=`` ricostruiva il branding campo per campo e dimenticava il font."""
    receipt = CommercialDocument("1", DAY, [_line(description="Φίλτρο λαδιού")], locale="el")
    font = system_unicode_font()
    # Senza i font di sistema a cui ripiegare: dove si stampa può non essercene uno.
    monkeypatch.setattr("einvoice.pdf.SYSTEM_FONT_CANDIDATES", ())
    pdf = receipt_pdf(receipt, logo=PNG, branding=PdfBranding(font_path=font))
    assert pdf.startswith(b"%PDF") and b"/Subtype /TrueType" in pdf


def test_the_file_has_the_name_of_the_document():
    """Il titolo della finestra di chi lo apre: era «untitled»."""
    pdf = document_pdf(_invoice())
    assert b"(FATTURA N. FT-1/2027 \\267 Data: 11/01/2027)" in pdf
    assert b"/Author (Ricambi Dimostrativi S.r.l.)" in pdf

"""L'impaginazione moderna: ``PdfBranding(layout="modern")``.

Due promesse. La prima è di chi non la chiede: i documenti classici escono come
prima, confrontati con l'impronta della versione che non aveva ``layout``. La
seconda è di chi la chiede: lo stesso contenuto, con gli stessi importi, e niente
sopra a niente, che qui vuol dire anche nessun fondino steso sopra un testo.

Come in ``test_pdf_branding`` si legge il disegno, non le parole: qui nell'ordine in
cui è steso, perché chi viene dopo copre chi viene prima.
"""
from __future__ import annotations

import hashlib
import random
import re
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from decimal import Decimal

import pytest

from einvoice import (
    Address,
    AllowanceCharge,
    ArticleCode,
    BankAccount,
    CommercialDocument,
    DeliveryLine,
    DeliveryNote,
    DocumentReference,
    DocumentType,
    LineItem,
    Party,
    Payment,
    PaymentMeans,
    PdfBranding,
    PdfFontUnavailable,
    Quote,
    SocialSecurityFund,
    TransportDetails,
    VatNature,
    WithholdingTax,
    document_pdf,
    receipt_pdf,
    system_unicode_font,
)
from einvoice.errors import ValidationError
from einvoice.pdf import locales_without_font
from test_pdf import PNG, senza_font_di_sistema  # noqa: F401 - fixture
from test_pdf_branding import (
    BLUE,
    BUYER,
    CODES,
    CROWDED,
    DAY,
    DOCUMENTS,
    INFO,
    LONG_NAME,
    MM,
    NOTICE,
    SELLER,
    YELLOW,
    Text,
    _deferred,
    _invoice,
    _line,
    _note,
    _pages,
)

IBAN = "IT60X0542811101000000123456"
GROUPED = "IT60 X054 2811 1010 0000 0123 456"


# ── che cosa è disegnato, e in che ordine ──────────────────────────────────


@dataclass
class Fill:
    x: float
    y: float
    right: float
    top: float
    colour: str
    order: int

    def over(self, x: float, y: float, right: float, top: float) -> bool:
        return self.x < right and x < self.right and self.y < top and y < self.top


@dataclass
class Sheet:
    texts: list[Text] = field(default_factory=list)
    fills: list[Fill] = field(default_factory=list)
    slanted: list[Text] = field(default_factory=list)
    #: Quando è stato steso ogni testo, e la filigrana.
    order: dict[int, int] = field(default_factory=dict)
    images: list[int] = field(default_factory=list)

    def find(self, piece: str) -> Text:
        return next(t for t in self.texts if piece in t.text)

    def has(self, piece: str) -> bool:
        return any(piece in t.text for t in self.texts)

    def row(self, y: float) -> list[str]:
        return [t.text for t in sorted(self.texts, key=lambda t: t.x) if abs(t.y - y) < 0.01]

    def under(self, text: Text) -> list[Fill]:
        """I fondini su cui il testo è scritto."""
        return [f for f in self.fills if f.order < self.order[id(text)]
                and f.x <= text.x and text.right <= f.right and f.y <= text.y <= f.top]


def _sheets(pdf: bytes) -> list[Sheet]:
    return [_sheet(page.stream) for page in _pages(pdf)]


def _sheet(stream: str) -> Sheet:
    sheet, font, size, colour, slanted = Sheet(), "", 0.0, "black", False
    fonts, path = {"/F1": "Helvetica", "/F2": "Helvetica-Bold"}, []
    for order, row in enumerate(stream.splitlines()):
        if m := re.match(r"BT (/F\S+) (\S+) Tf ", row):
            font, size = fonts.get(m[1], m[1]), float(m[2])
        elif m := re.match(r"BT 1 0 0 1 (\S+) (\S+) Tm \((.*)\) Tj", row):
            text = re.sub(r"\\([0-7]{3}|.)", lambda e: chr(int(e[1], 8)) if len(e[1]) == 3 else e[1], m[3])
            found = Text(text.encode("latin-1").decode("cp1252"), float(m[1]), float(m[2]), font, size, colour)
            (sheet.slanted if slanted else sheet.texts).append(found)
            sheet.order[id(found)] = order
        elif row.endswith(" rg"):
            colour = row
        elif m := re.match(r"n (\S+) (\S+) (\S+) (\S+) re f", row):
            x, y, width, height = (float(v) for v in m.groups())
            sheet.fills.append(Fill(x, y, x + width, y + height, colour, order))
        elif row == "n":                                # un riquadro arrotondato, un tratto per riga
            path = []
        elif row.endswith((" m", " l", " c")):
            path += [float(v) for v in row.split()[:-1]]
        elif row == "f*":
            sheet.fills.append(Fill(min(path[::2]), min(path[1::2]), max(path[::2]), max(path[1::2]),
                                    colour, order))
        elif row.endswith(" Do"):
            sheet.images.append(order)
        elif row.endswith(" cm") and not row.startswith("1 0 0 1"):
            slanted = slanted or bool(re.match(r"\S*\.\d+ \S*\.\d+ -", row))
        elif row == "Q":
            slanted = False
    return sheet


def _heading(sheet: Sheet) -> Fill:
    """Il blocco di colore in cima alla prima pagina, da bordo a bordo."""
    return next(f for f in sheet.fills if f.x == 0)


def _modern(document: object, *, info: object = (), locale: str | None = None,
            **branding: object) -> list[Sheet]:
    return _sheets(document_pdf(document, info=info, locale=locale,
                                branding=PdfBranding(layout="modern", **branding)))


def _colour(rgb: str) -> str:
    """``#0B5FA5`` come lo scrive il PDF."""
    return " ".join(f"{int(rgb[i:i + 2], 16) / 255:.6f}".rstrip("0").rstrip(".").lstrip("0") or "0"
                    for i in (1, 3, 5)) + " rg"


def _faults(pdf: bytes) -> list[str]:
    """Un testo fuori dai margini, uno sopra l'altro, uno sotto un fondino."""
    out = []
    for number, sheet in enumerate(_sheets(pdf), start=1):
        texts = [t for t in sheet.texts if t.text.strip()]
        for t in texts:
            if t.x < 15.9 * MM or t.right > 194.1 * MM or not 4 * MM < t.y < 293 * MM:
                out.append(f"pagina {number}: fuori dai margini «{t.text}»")
            for f in sheet.fills:
                if f.order > sheet.order[id(t)] and f.over(t.x, t.y, t.right, t.y + 0.7 * t.size):
                    out.append(f"pagina {number}: coperto «{t.text}»")
        for i, one in enumerate(texts):
            for other in texts[i + 1:]:
                if (one.x < other.right - 0.15 and other.x < one.right - 0.15
                        and one.y - 0.18 * one.size < other.y + 0.7 * other.size
                        and other.y - 0.18 * other.size < one.y + 0.7 * one.size):
                    out.append(f"pagina {number}: «{one.text}» sopra «{other.text}»")
    return out


PLANS = [Payment(PaymentMeans.RIBA, Decimal("97.60"), date(2027, 2, 28)),
         Payment(PaymentMeans.RIBA, Decimal("97.60"), date(2027, 3, 31))]
TRANSFER = Payment(PaymentMeans.BANK_TRANSFER, None, date(2027, 2, 28), BankAccount(
    IBAN, bank_name="Banca Dimostrativa", holder=SELLER.name, bic="BPPIITRRXXX"))


def _rich() -> object:
    """Una fattura con ogni voce che una fattura può avere."""
    return _invoice(
        _line(0, article_codes=CODES, discounts=[AllowanceCharge(Decimal("8"), reason="5%")]),
        _line(1, vat_rate=Decimal("10")),
        _line(2, vat_rate=Decimal("0"), nature=VatNature.EXEMPT),
        causale="Fornitura di gennaio", stamp_duty=Decimal("2"), rounding=Decimal("0.01"),
        payments=[TRANSFER, *PLANS],
        withholdings=[WithholdingTax(Decimal("20"), Decimal("20"))],
        funds=[SocialSecurityFund("TC22", Decimal("4"), Decimal("6"), vat_rate=Decimal("22"))],
        allowances_charges=[AllowanceCharge(Decimal("5"), reason="Fedeltà", vat_rate=Decimal("22")),
                            AllowanceCharge(Decimal("3"), True, Decimal("22"), "Trasporto")],
        references=[DocumentReference("order", "OC-1", date(2027, 1, 2))])


# ── chi non la chiede ──────────────────────────────────────────────────────


#: Impronta delle pagine, disegnate dalla versione che non aveva ``layout``.
CLASSIC = {
    "invoice": "bb3de5f6d145b9f5",
    "quote": "e8d02a7f9f941a42",
    "proforma": "372396440e9870df",
    "delivery_note": "d7cd626c81d9b149",
    "credit_note": "c08b235ac8292b13",
    "tante righe": "ed42acdc706900e1",
    "DDT senza prezzi, tante righe": "979f3ff60ad88835",
    "un bonifico": "53ca1ba4c6e002d0",
    "con il vestito": "a6172b104c84bfb0",
    "in tedesco": "6190b6ea10bc58d2",
    "importi enormi": "cda24298540ed327",
    "un milione": "adbfdaf60a654382",
    "parole senza spazi": "bc41ae91a96ed662",
    "motivo lungo": "b388b5cd293c0e1c",
    "DDT con prezzi": "256201392fd3f55b",
    "DDT con le righe piene": "a419aa75a0d0f8b6",
    "DDT senza prezzi, righe piene": "39507bcc1a3ad46a",
    "DDT senza prezzi": "8663022e5866414f",
    "molti riferimenti": "8697c106085e58ae",
}

CLASSIC_DOCUMENTS = {
    **{name: lambda name=name: document_pdf(DOCUMENTS[name]) for name in DOCUMENTS},
    "tante righe": lambda: document_pdf(_invoice(*(_line(i, article_codes=CODES) for i in range(60)))),
    "DDT senza prezzi, tante righe": lambda: document_pdf(_note(lines=60, priced=False)),
    "un bonifico": lambda: document_pdf(_invoice(payments=[TRANSFER], causale="Acconto")),
    "con il vestito": lambda: document_pdf(_invoice(*(_line(i) for i in range(30))), info=INFO, branding=PdfBranding(
        logo=PNG, accent=BLUE, watermark="DEMO", notice=NOTICE, localized_numbers=True,
        footer_lines=("Ricambi Dimostrativi S.r.l.", "Bergamo"))),
    "in tedesco": lambda: document_pdf(DOCUMENTS["quote"], locale="de"),
    **{name: lambda name=name: document_pdf(CROWDED[name](), info=INFO,
                                            branding=PdfBranding(notice=NOTICE)) for name in CROWDED},
}


def _fingerprint(pdf: bytes) -> str:
    return hashlib.sha256("\f".join(page.stream for page in _pages(pdf)).encode()).hexdigest()[:16]


@pytest.mark.parametrize("name", CLASSIC_DOCUMENTS)
def test_the_classic_layout_has_not_moved_by_a_point(name):
    assert _fingerprint(CLASSIC_DOCUMENTS[name]()) == CLASSIC[name]


@pytest.mark.parametrize("name", DOCUMENTS)
def test_classic_is_what_comes_out_without_asking(name):
    assert PdfBranding().layout == "classic"
    plain = [page.stream for page in _pages(document_pdf(DOCUMENTS[name]))]
    asked = document_pdf(DOCUMENTS[name], branding=PdfBranding(layout="classic"))
    assert [page.stream for page in _pages(asked)] == plain
    assert [t.text for t in _modern(DOCUMENTS[name])[0].texts] != [
        t.text for t in _sheets(document_pdf(DOCUMENTS[name]))[0].texts]


@pytest.mark.parametrize("wrong", ["", "Modern", "moderno", None, 1])
def test_a_layout_that_does_not_exist_is_refused_before_drawing(wrong):
    with pytest.raises(ValidationError, match="classic, modern"):
        PdfBranding(layout=wrong)
    branding = PdfBranding()
    branding.layout = wrong                         # il branding è modificabile
    with pytest.raises(ValidationError, match="classic, modern"):
        document_pdf(_invoice(), branding=branding)


def test_the_receipt_has_one_layout():
    receipt = CommercialDocument("1", DAY, [_line()], merchant="Banco ricambi")
    streams = [[page.stream for page in _pages(receipt_pdf(receipt, branding=branding))]
               for branding in (None, PdfBranding(layout="modern"))]
    assert streams[0] == streams[1]


# ── lo stesso contenuto ────────────────────────────────────────────────────


@pytest.mark.parametrize("name", [*DOCUMENTS, *CROWDED, "ricca", "differita"])
def test_the_modern_layout_says_everything_the_classic_says(name):
    """Le stesse cifre, dagli stessi conti: un importo che c'è in un'impaginazione e
    non nell'altra sarebbe un secondo documento."""
    document = {"ricca": _rich, "differita": lambda: _deferred(3, 4)}.get(name) or CROWDED.get(name) \
        or (lambda: DOCUMENTS[name])
    options = {"notice": NOTICE, "footer_lines": ("Sede di Bergamo",)}
    classic = _sheets(document_pdf(document(), info=INFO, branding=PdfBranding(**options)))
    modern = "".join("".join(t.text.split()) for sheet in _modern(document(), info=INFO, **options)
                     for t in sheet.texts)
    counter = re.compile(r"\d+/\d+$")               # «1/2» qui è «Pagina 1 di 2»
    said = {word.strip(":;·—()") for sheet in classic for t in sheet.texts
            if not counter.fullmatch(t.text) for word in t.text.split()}
    assert not {word for word in said if word not in modern}


def test_the_figures_follow_the_language_in_both_layouts():
    sheet, = _modern(_invoice(_line(unit_price=Decimal("1234.5"))), localized_numbers=True)
    assert sheet.has("2.469,00") and sheet.has("3.012,18 EUR")


# ── nulla sopra a nulla ────────────────────────────────────────────────────


@pytest.mark.parametrize("name", CROWDED)
@pytest.mark.parametrize("dressed", [False, True])
def test_no_text_is_covered_or_printed_over_another(name, dressed):
    options = {"localized_numbers": True, "watermark": "DOCUMENTO DIMOSTRATIVO", "notice": NOTICE * 4,
               "logo": PNG, "footer_lines": (NOTICE,) * 5} if dressed else {}
    pdf = document_pdf(CROWDED[name](), info=INFO * 3 if dressed else (),
                       branding=PdfBranding(layout="modern", accent=BLUE, **options))
    assert _faults(pdf) == []


@pytest.mark.parametrize("locale", sorted(locales_without_font()))
def test_every_language_fits(locale):
    """«Zwischensumme» e «Διεύθυνση» non sono lunghe come «Totale»."""
    note = _note(lines=2, transport=TransportDetails(
        packages=3, means="AB123CD", start=datetime(2027, 1, 11, 8, 30), gross_weight=Decimal("12.5"),
        delivery_address=Address("Via Kennedy 5", "20052", "Vignate", "MI")))
    documents = [_rich(), _deferred(2, 1), note, DOCUMENTS["quote"], DOCUMENTS["proforma"], DOCUMENTS["credit_note"]]
    documents += [_invoice(document_type=kind) for kind in DocumentType]
    for document in documents:
        pdf = document_pdf(document, locale=locale, branding=PdfBranding(layout="modern"))
        assert _faults(pdf) == [], locale


def _random_document(chance: random.Random) -> object:
    words = ["Kit", "pastiglie", "freno", "anteriori", "Disco", "ventilato", "280", "mm", "Filtro", "X-1234/AB", "guarnizione", "parolasenzaspaziepiùlungadellasuacolonna", "di", "e", "a", "viti"]

    def text(least: int, most: int) -> str:
        return " ".join(chance.choice(words) for _ in range(chance.randint(least, most)))

    def line(cls: type) -> object:
        rate = chance.choice([22, 22, 10, 4, 0])
        return cls(text(1, 6) if chance.random() < 0.8 else text(20, 90),
                   Decimal(chance.choice(["1", "2.5", "1200.5", "123456.789"])),
                   unit_price=Decimal(chance.choice(["0.05", "38.90", "98765.4321", "1234567.89"])),
                   vat_rate=Decimal(rate), nature=chance.choice(list(VatNature)) if rate == 0 else None,
                   unit_of_measure=chance.choice(["PZ", "CONFEZIONE", None]),
                   article_code=chance.choice([None, "DEM-1", "DEM-FR-002-VENT-280-ANTERIORE"]),
                   article_codes=CODES[:chance.randint(0, 3)],
                   discounts=[AllowanceCharge(Decimal("0.01"), reason=text(1, 12))
                              for _ in range(chance.choice([0, 0, 1, 2]))])

    buyer = Party(name=text(1, 14), vat_number="09876543217", sdi_code="ABCDEFG",
                  address=Address(text(2, 12), "24121", "Bergamo", "BG"))
    count = chance.choice([1, 2, 5, 14, 27, 33])
    if chance.random() < 0.4:
        return DeliveryNote("A/1", DAY, SELLER, buyer, [line(DeliveryLine) for _ in range(count)],
                            transport=TransportDetails(goods_appearance=text(1, 30)),
                            notes=chance.choice([None, text(40, 200)]))
    return _invoice(
        *(line(LineItem) for _ in range(count)), buyer=buyer,
        document_type=chance.choice(list(DocumentType)), causale=chance.choice([None, text(40, 200)]),
        payments=[Payment(chance.choice(list(PaymentMeans)), Decimal("1234567.89"), date(2027, 2, 28),
                          chance.choice([None, BankAccount(IBAN, text(1, 6), text(1, 6), "BPPIITRRXXX")]))
                  for _ in range(chance.choice([0, 1, 3, 40]))],
        allowances_charges=[AllowanceCharge(Decimal("5"), chance.random() < 0.5, Decimal("22"), text(1, 20))
                            for _ in range(chance.choice([0, 1, 3]))],
        references=[DocumentReference("ddt", f"A/{n}", DAY) for n in range(chance.choice([0, 1, 30]))])


@pytest.mark.parametrize("seed", range(40))
def test_no_document_whatever_covers_its_own_text(seed):
    chance = random.Random(seed)
    document = _random_document(chance)
    pdf = document_pdf(document, info=INFO[:chance.randint(0, 4)], branding=PdfBranding(
        layout="modern", accent=chance.choice([None, BLUE, YELLOW]), notice=chance.choice(["", NOTICE * 3]),
        watermark=chance.choice(["", "DEMO"]), logo=chance.choice([None, PNG]),
        localized_numbers=chance.random() < 0.7))
    assert _faults(pdf) == []


# ── l'intestazione ─────────────────────────────────────────────────────────


def test_the_heading_is_a_block_of_the_company_colour():
    sheet, = _modern(_invoice(), accent=BLUE)
    block = _heading(sheet)
    assert block.colour == _colour(BLUE)
    assert abs(block.right - 210 * MM) < 0.1 and abs(block.top - 297 * MM) < 0.1
    title, number, day = sheet.find("FATTURA"), sheet.find("N. FT-1/2027"), sheet.find("Data: 11/01/2027")
    assert title.size > number.size > day.size and title.y > number.y > day.y > block.y
    assert {t.colour for t in (title, number, day)} == {"1 1 1 rg"}
    # Senza logo, il nome di chi emette: grande, a destra, alla stessa altezza del titolo.
    name = next(t for t in sheet.texts if t.text == SELLER.name)
    assert abs(name.right - 194 * MM) < 0.1 and name.y == title.y and name.right > title.right


@pytest.mark.parametrize(("accent", "ink"), [
    (BLUE, "1 1 1 rg"), (YELLOW, "black"), ("#767676", "1 1 1 rg"), ("#777777", "black"), (None, "1 1 1 rg")])
def test_the_text_on_the_colour_is_the_one_that_can_be_read(accent, ink):
    sheet, = _modern(_invoice(), accent=accent)
    for text in (sheet.find("FATTURA"), sheet.find("TOTALE"), sheet.find("195.20 EUR")):
        assert text.colour.replace("0 0 0 rg", "black") == ink
        assert sheet.under(text)[-1].colour == _colour(accent or "#1F2A3D")


def test_a_logo_stands_on_white_paper_and_a_broken_one_gives_way_to_the_name():
    sheet, = _modern(_invoice(), logo=PNG, accent=BLUE)
    paper = [f for f in sheet.fills if f.colour == "1 1 1 rg"]
    assert len(sheet.images) == len(paper) == 1
    assert _heading(sheet).order < paper[0].order < sheet.images[0]
    assert SELLER.name not in [t.text for t in sheet.texts if t.colour == "1 1 1 rg"]
    cut = PNG[:len(PNG) // 2]
    broken, = _modern(_invoice(), logo=cut, accent=BLUE)
    assert not broken.images and SELLER.name in [t.text for t in broken.texts if t.colour == "1 1 1 rg"]


def test_a_self_invoice_bears_the_name_and_the_language_of_who_writes_it():
    """La TD17 la emette chi ha comprato: è un documento suo, non del fornitore."""
    supplier = Party(name="Parts Demo Inc.", vat_number="123456789", country_code="US",
                     address=Address("Main Street 1", "10001", "New York", country="US"))
    invoice = _invoice(seller=supplier, buyer=SELLER, document_type=DocumentType("TD17"))
    sheet, = _modern(invoice)
    assert sheet.has("AUTOFATTURA") and sheet.has("10001 New York — US") and not sheet.has("— IT")
    assert SELLER.name in [t.text for t in sheet.texts if t.colour == "1 1 1 rg"]
    assert f"/Author ({SELLER.name})".encode() in document_pdf(invoice, branding=PdfBranding(layout="modern"))


def test_the_notice_is_a_band_under_the_heading_of_the_first_page():
    pages = _modern(_invoice(*(_line(i) for i in range(60))), notice=NOTICE, accent=BLUE)
    assert [sheet.has(NOTICE) for sheet in pages] == [True] + [False] * (len(pages) - 1)
    text = pages[0].find(NOTICE)
    assert text.font == "Helvetica-Bold" and pages[0].under(text)
    assert _heading(pages[0]).y > text.y > pages[0].find("Cedente").y


# ── le parti e le righe di chi emette ──────────────────────────────────────


def _cards(sheet: Sheet) -> list[Fill]:
    return [f for f in sheet.fills if f.colour == ".961 .969 .976 rg"]


@pytest.mark.parametrize("name", DOCUMENTS)
def test_the_parties_are_side_by_side_and_the_rows_below_them(name):
    sheet, = _modern(DOCUMENTS[name], info=INFO)
    left, right = _cards(sheet)[:2]
    assert left.right < right.x and (left.y, left.top) == (right.y, right.top)
    for text, card in ((sheet.find("Cedente"), left), (sheet.find("Cessionario"), right),
                       (sheet.find(BUYER.name), right)):
        assert card in sheet.under(text)
    for label, value in INFO:
        above, below = sheet.find(label), sheet.find(value)
        assert left.y > above.y > below.y > sheet.find("Descrizione").y
        assert above.x == below.x and above.size < below.size


def test_a_long_name_stays_in_its_card():
    sheet, = _modern(_invoice(buyer=LONG_NAME), info=INFO)
    card = _cards(sheet)[1]
    inside = [t for t in sheet.texts if card in sheet.under(t)]
    said = " ".join(t.text for t in sorted(inside, key=lambda t: -t.y))
    assert LONG_NAME.name in said and LONG_NAME.address.street in said
    assert sheet.find("Veicolo").y < card.y


def test_a_paragraph_among_the_rows_takes_the_whole_width():
    sheet, = _modern(_invoice(), info=[*INFO, ("Istruzioni di consegna", "Suonare al magazzino. " * 20)])
    paragraph = [t for t in sheet.texts if "magazzino" in t.text]
    assert max(t.right for t in paragraph) > 170 * MM and all(t.x == 16 * MM or abs(t.x - 16 * MM) < 0.1
                                                             for t in paragraph)


def test_the_goods_that_travel_with_an_invoice_are_on_it():
    """La fattura accompagnatoria sta al posto del DDT: senza vettore e destinazione
    chi ferma il furgone ha in mano una fattura qualunque."""
    sheet, = _modern(_invoice(transport=TransportDetails(
        packages=4, means="AB123CD", start=datetime(2027, 1, 11, 8, 30),
        delivery_address=Address("Via Kennedy 5", "20052", "Vignate", "MI"))))
    for piece in ("AB123CD", "11/01/2027 08:30", "Via Kennedy 5", "20052 Vignate (MI)"):
        assert sheet.has(piece)


# ── la tabella ─────────────────────────────────────────────────────────────


def test_sixty_lines_repeat_the_heading_of_the_table_and_count_the_pages():
    pages = _modern(_invoice(*(_line(i) for i in range(60))), accent=BLUE)
    count = len(pages)
    assert count > 1
    lines = [t.text for sheet in pages for t in sheet.texts if t.text.startswith("Articolo ")]
    assert lines == [f"Articolo {i}" for i in range(60)]
    for number, sheet in enumerate(pages, start=1):
        assert sheet.has(f"Pagina {number} di {count}")
        running = "FATTURA N. FT-1/2027 · Data: 11/01/2027 · Ricambi Dimostrativi S.r.l."
        assert sheet.has(running) is (number > 1)
        if sheet.has("Articolo "):
            heading, first = sheet.find("Descrizione"), sheet.find("Articolo ")
            assert heading.y > first.y and sheet.under(heading)
            assert sheet.row(heading.y) == ["Descrizione", "Q.tà", "Prezzo unit.", "IVA", "Importo"]
    assert _modern(_invoice())[0].has("Pagina 1 di 1")


def test_the_figures_line_up_on_the_right_under_their_heading():
    sheet, = _modern(_invoice(_line(0, unit_price=Decimal("1234.56")), _line(1, unit_price=Decimal("8.9"))))
    for heading, cells in (("Prezzo unit.", ("1 234.56", "8.90")), ("Importo", ("2 469.12", "17.80")),
                           ("Q.tà", ("2 PZ",)), ("IVA", ("22%",))):
        edge = next(t.right for t in sheet.texts if t.text == heading)
        for cell in cells:
            assert any(abs(t.right - edge) < 0.05 for t in sheet.texts if t.text == cell), cell


def test_every_other_line_has_a_faint_background():
    sheet, = _modern(_invoice(*(_line(i) for i in range(7))))
    shades = [f for f in sheet.fills if f.colour == ".976 .98 .986 rg"]
    shaded = [t.text for t in sheet.texts if t.text.startswith("Articolo ")
              and any(f in shades for f in sheet.under(t))]
    assert shaded == ["Articolo 1", "Articolo 3", "Articolo 5"] and len(shades) == 3


@pytest.mark.parametrize("lines", range(8, 34))
def test_a_line_stays_whole_with_its_codes_and_its_discounts(lines):
    pages = _modern(_invoice(*(
        _line(i, article_codes=CODES, discounts=[AllowanceCharge(Decimal("8"), reason="5%")])
        for i in range(lines))))
    for sheet in pages:
        table = [t.text for t in sheet.texts if t.text.startswith(("Articolo ", "Codice ", "— "))]
        assert [text.split()[0] for text in table] == ["Articolo", "Codice", "—"] * (len(table) // 3)
    assert sum(t.text.startswith("Articolo ") for sheet in pages for t in sheet.texts) == lines


@pytest.mark.parametrize("words", [288, 300, 312])
def test_a_long_last_line_stays_whole_without_what_closes_the_document(words):
    # Con i totali non sta in una pagina, da sola sì: si separano i totali, non la riga.
    said = " ".join(f"parola{i:04d}" for i in range(words))
    pages = _modern(_invoice(_line(0), _line(1, description=said)))
    assert [sheet.has("parola") for sheet in pages] == [False, True, False]
    assert pages[1].has(f"parola{words - 1:04d}") and pages[2].has("Riepilogo IVA")


def test_a_line_longer_than_a_page_goes_on_with_nothing_lost():
    words = " ".join(f"parola{i:04d}" for i in range(1500))
    pages = _modern(_invoice(_line(0), _line(1, description=words), _line(2)))
    said = " ".join(t.text for sheet in pages for t in sheet.texts)
    assert len(pages) > 2 and all(f"parola{i:04d}" in said for i in range(1500))
    assert all(sheet.has("Descrizione") for sheet in pages if sheet.has("parola"))


def test_a_deferred_invoice_shows_the_note_of_each_line_again_on_a_new_page():
    pages = _modern(_deferred(8, 9))
    assert len(pages) > 2 and pages[0].has("FATTURA DIFFERITA")
    for sheet in pages:
        first = next((t for t in sheet.texts if t.text.startswith("Articolo ")), None)
        if first is not None:
            above = [t for t in sheet.texts if t.y > first.y and t.text.startswith("DDT N. A/")]
            assert above and min(t.y for t in above) - first.y < 8 * MM     # mai righe senza il loro DDT
    headings = [t.text for sheet in pages for t in sheet.texts
                if t.font == "Helvetica-Bold" and t.text.startswith("DDT N. ")]
    assert list(dict.fromkeys(headings)) == [f"DDT N. A/{n} — {4 + n:02d}/01/2027" for n in range(1, 9)]
    assert len(headings) > 8


def test_a_line_of_no_note_does_not_look_like_part_of_the_last_one():
    invoice = _deferred(2, 1)
    invoice.lines += [_line(7, description="Spese di trasporto", article_code=None)]
    page, = _pages(document_pdf(invoice, branding=PdfBranding(layout="modern")))
    last, carriage = [t for t in page.texts if t.text.startswith(("Articolo", "Spese"))][-2:]
    assert any(last.y > y > carriage.y for _, _, _, y in page.lines)


@pytest.mark.parametrize(("document", "closing"), [
    (lambda n: _note(lines=n), "Firma del destinatario"),
    (lambda n: _note(lines=n, priced=False), "Firma del destinatario"),
    (lambda n: _invoice(*(_line(i) for i in range(n))), "TOTALE"),
    (lambda n: _invoice(*(_line(i, article_codes=CODES) for i in range(n)), payments=PLANS), "TOTALE"),
])
def test_what_closes_a_document_is_never_alone_on_a_page(document, closing):
    for n in range(1, 75):
        sheet = next(s for s in _modern(document(n)) if s.has(closing))
        assert sheet.has("Articolo "), n


# ── il fondo del documento ─────────────────────────────────────────────────


def test_the_vat_is_told_rate_by_rate_and_the_amount_due_stands_out():
    document = _rich()
    sheet, = _modern(document)
    heading = sheet.find("Riepilogo IVA")
    assert sheet.row(heading.y) == ["Riepilogo IVA", "Imponibile", "IVA"]
    for rate in document.vat_summary():
        nature = f" · {rate.nature.value}" if rate.nature else ""
        label = f"{rate.vat_rate.normalize():f}%{nature}"
        row = sheet.row(next(t.y for t in sheet.texts if t.text == label and t.y < heading.y))
        assert row[1:3] == [f"{rate.taxable:,.2f}".replace(",", " "), f"{rate.tax:,.2f}".replace(",", " ")]
    assert sheet.has("Art. 10 DPR 633/72") or sheet.has("D.Lgs. 10/2026")      # perché non c'è IVA
    due = sheet.find(f"{document.total_payable():.2f} EUR")
    assert sheet.row(due.y)[-1] == due.text and sheet.has("Netto a pagare")
    assert due.size == max(t.size for t in sheet.texts if t.y < heading.y + 1)
    assert sheet.under(due)[-1].colour == _colour("#1F2A3D")
    for label, amount in (("TOTALE", document.total_document()), ("Arrotondamento", Decimal("0.01")),
                          ("Cassa previdenziale TC22", Decimal("6"))):
        row = sheet.row(sheet.find(label).y)
        assert row[-1].removesuffix(" EUR") == f"{amount:.2f}", label


def test_every_instalment_has_its_row():
    sheet, = _modern(_invoice(_line(quantity=Decimal(2)), payments=PLANS), localized_numbers=True)
    heading = sheet.find("Pagamento")
    assert sheet.row(heading.y) == ["Pagamento", "Scadenza", "Importo"]
    rows = [sheet.row(t.y) for t in sheet.texts if t.text == "RiBa"]
    assert rows == [["RiBa", "MP12", "28/02/2027", "97,60 EUR"], ["RiBa", "MP12", "31/03/2027", "97,60 EUR"]]


def test_a_transfer_says_where_to():
    sheet, = _modern(_invoice(payments=[TRANSFER]))
    row = sheet.row(sheet.find("Bonifico").y)
    assert row == ["Bonifico", "MP05", "28/02/2027", GROUPED, "195.20 EUR"]
    assert sheet.has("Banca Dimostrativa · BIC BPPIITRRXXX")
    # L'intestatario si dice quando non è chi emette: un factor, per esempio.
    factor = replace(TRANSFER, account=replace(TRANSFER.account, holder="Factor Demo S.p.A."))
    assert _modern(_invoice(payments=[factor]))[0].has("Factor Demo S.p.A.")
    assert not any(SELLER.name in t.text and "BIC" in t.text for t in sheet.texts)


def test_a_priced_delivery_note_says_what_the_goods_are_worth():
    """L'imponibile che il cliente ritroverà in fattura; senza prezzi, nessun totale."""
    note = _note(lines=3)
    sheet, = _modern(note, localized_numbers=True)
    label = sheet.find("Totale imponibile")
    assert sheet.has("480,00 EUR") and sheet.under(label)
    assert sum(line.total for line in note.lines) == Decimal("480.00")
    assert not sheet.has("Riepilogo IVA")
    bare, = _modern(_note(lines=3, priced=False))
    assert not bare.has("Totale imponibile") and not bare.has("EUR")


def test_there_is_room_to_sign():
    note, = _pages(document_pdf(_note(), branding=PdfBranding(layout="modern")))
    assert note.stream.count(" S") - len(note.lines) == 3                   # tre riquadri vuoti
    for label in ("Firma del destinatario", "Firma del conducente"):
        assert note.has(label)
    offer, = _modern(DOCUMENTS["quote"])
    assert offer.has("accettazione") and not _modern(DOCUMENTS["proforma"])[0].has("accettazione")
    assert _modern(DOCUMENTS["proforma"])[0].has("non costituisce fattura")


def test_the_footer_has_the_lines_of_the_company_on_every_page():
    lines = ("Ricambi Dimostrativi S.r.l. · Capitale sociale 10.000 euro", "REA BG-123456")
    for number, sheet in enumerate(_modern(_invoice(*(_line(i) for i in range(60))), footer_lines=lines), 1):
        assert all(sheet.find(line).y < sheet.find(f"Pagina {number} di").y + 0.1 for line in lines)


# ── la filigrana ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("name", DOCUMENTS)
def test_the_watermark_is_over_the_backgrounds_and_under_every_text(name):
    """Sotto un riquadro non si vedrebbe che il documento è di prova; sopra una cifra
    non si leggerebbe la cifra."""
    for sheet in _modern(DOCUMENTS[name], watermark="DEMO", accent=BLUE, notice=NOTICE):
        mark, = sheet.slanted
        at = sheet.order[id(mark)]
        assert mark.text == "DEMO" and at < min(sheet.order[id(t)] for t in sheet.texts)
        later = {f.colour for f in sheet.fills if f.order > at}
        assert later <= {_colour(BLUE)}             # dopo, solo i blocchi del colore pieno
        assert any(f.order < at for f in sheet.fills)


def test_the_watermark_changes_nothing_else():
    plain, marked = _modern(_rich())[0], _modern(_rich(), watermark="DEMO")[0]
    assert plain.texts == marked.texts and not plain.slanted


# ── font e nome del file ───────────────────────────────────────────────────


GREEK = "Φίλτρο λαδιού"


@pytest.mark.parametrize("document", [
    lambda: _invoice(_line(description=GREEK)),
    lambda: _invoice(_line(discounts=[AllowanceCharge(Decimal("1"), reason=GREEK)])),
    lambda: _invoice(_line(article_codes=[ArticleCode("ΚΩΔ", "1")])),
    lambda: _invoice(_line(unit_of_measure="τεμ")),
    lambda: _invoice(_line(vat_rate=Decimal("0"), nature=VatNature.EXEMPT, exemption_reason=GREEK)),
    lambda: _invoice(causale=GREEK),
    lambda: _invoice(payments=[replace(TRANSFER, account=BankAccount(IBAN, bank_name=GREEK))]),
    lambda: _invoice(payments=[replace(TRANSFER, account=BankAccount(IBAN, holder=GREEK))]),
    lambda: _note(notes=GREEK),
    lambda: _note(transport=TransportDetails(goods_appearance=GREEK)),
])
def test_every_text_is_asked_of_the_font_before_printing(document, senza_font_di_sistema):  # noqa: F811
    with pytest.raises(PdfFontUnavailable):
        _modern(document())


@pytest.mark.parametrize("branding", [{"watermark": GREEK}, {"notice": GREEK}, {"footer_lines": (GREEK,)}])
def test_so_are_the_texts_of_the_branding(branding, senza_font_di_sistema):  # noqa: F811
    with pytest.raises(PdfFontUnavailable):
        _modern(_invoice(), **branding)
    with pytest.raises(PdfFontUnavailable):
        _modern(_invoice(), info=[(GREEK, "1")])


@pytest.mark.skipif(system_unicode_font() is None, reason="nessun font Unicode di sistema")
@pytest.mark.parametrize("locale", ["el", "bg", "lt", "pl"])
def test_with_a_font_of_its_own_any_alphabet_is_printed(locale):
    quote = Quote("P-1", DAY, SELLER, BUYER, [_line(description=GREEK)], notes=GREEK * 30)
    for document in (quote, _rich(), _note(lines=40)):
        pdf = document_pdf(document, locale=locale, branding=PdfBranding(
            layout="modern", font_path=system_unicode_font(), watermark="ΔΕΙΓΜΑ"))
        assert pdf.startswith(b"%PDF") and b"/Subtype /TrueType" in pdf


def test_the_file_has_the_name_of_the_document():
    pdf = document_pdf(_invoice(), branding=PdfBranding(layout="modern"))
    assert b"(FATTURA N. FT-1/2027 \\267 Data: 11/01/2027)" in pdf
    assert b"/Author (Ricambi Dimostrativi S.r.l.)" in pdf


def test_the_same_document_is_drawn_the_same_way_twice():
    """Il secondo giro stende i fondini del primo: non deve spostare niente."""
    first, second = (_pages(document_pdf(_deferred(6, 9), branding=PdfBranding(layout="modern")))
                     for _ in range(2))
    assert [p.stream for p in first] == [p.stream for p in second]


def test_an_italian_party_says_which_number_is_the_vat_and_which_the_tax_code():
    """«IT 09876543217» da solo non dice che numero è: su una fattura italiana si
    leggono «P.IVA» e «C.F.». Un numero estero resta com'è, e ``classic`` non cambia."""
    buyer = replace(BUYER, vat_number="09876543217", tax_code="RSSMRA80A01H501U")
    foreign = replace(BUYER, name="Teile GmbH", vat_number="DE136695976", tax_code=None, country_code="DE")
    sheet, = _modern(replace(_invoice(_line(0)), buyer=buyer))
    assert sheet.find("P.IVA IT09876543217 · C.F. RSSMRA80A01H501U")
    abroad, = _modern(replace(_invoice(_line(0)), buyer=foreign))
    assert abroad.find("DE 136695976") and "P.IVA IT136695976" not in " ".join(t.text for t in abroad.texts)
    note, = _modern(DeliveryNote(number="1", date=DAY, seller=SELLER, buyer=buyer, lines=[DeliveryLine("Filtro", Decimal(1))], transport=TransportDetails()))
    assert note.find("P.IVA IT09876543217 · C.F. RSSMRA80A01H501U")
    classic, = _sheets(document_pdf(replace(_invoice(_line(0)), buyer=buyer)))
    assert classic.find("IT 09876543217 · RSSMRA80A01H501U") and not classic.has("P.IVA")

"""L'impaginazione ``layout="modern"`` dei documenti A4.

:mod:`einvoice.pdf` decide *che cosa* dice un documento: testi, cifre, totali. Qui
si decide solo *dove* sta, con gli stessi testi e le stesse cifre: due calcoli del
totale, uno per impaginazione, prima o poi direbbero due totali.

Un documento si disegna due volte. La filigrana deve passare **sopra** i fondini
(riquadri, intestazione della tabella, righe alternate) e **sotto** ogni testo, e
un fondino si conosce solo disegnando la riga che gli sta sopra: il primo giro li
annota, il secondo li stende all'inizio della pagina, poi la filigrana, poi tutto
il resto. È lo stesso secondo giro che serve a scrivere «Pagina 1 di 3».

Le misure sono in millimetri, dal fondo della pagina, come in ``pdf.py``.
"""
from __future__ import annotations

import io
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import TYPE_CHECKING

from .formats.fatturapa import legal_reference_on
from .money import q2
from .pdf import (
    _READABLE_CONTRAST,
    PdfBranding,
    _accent_rgb,
    _contrast_on_white,
    _date,
    _draw_watermark,
    _Figures,
    _issuer,
    _logo_reader,
    _one_line,
    _packed,
    _party_rows,
    _payment_amounts,
    _priced_rows,
    _reportlab,
    _resolve_font,
    _Rgb,
    _Row,
    _save,
    _transport_parties,
    _travel,
    _wrap,
)

if TYPE_CHECKING:  # pragma: no cover
    from .models import Payment, VatSummary

_Translator = Callable[..., str]

_WIDE, _HIGH = 210.0, 297.0
_LEFT, _RIGHT = 16.0, 194.0
_ROOM = _RIGHT - _LEFT
#: One point, in millimetres, and the height of a capital letter of Helvetica.
_POINT = 25.4 / 72
_CAP = 0.718 * _POINT

_INK: _Rgb = (0.067, 0.094, 0.153)
_SOFT: _Rgb = (0.216, 0.255, 0.318)
_MUTED: _Rgb = (0.357, 0.400, 0.459)
_HAIRLINE: _Rgb = (0.851, 0.871, 0.894)
_CARD: _Rgb = (0.961, 0.969, 0.976)
_ZEBRA: _Rgb = (0.976, 0.980, 0.986)
_WHITE: _Rgb = (1.0, 1.0, 1.0)
_BLACK: _Rgb = (0.0, 0.0, 0.0)
#: The colour of a company that has not chosen one.
_SLATE = "#1F2A3D"

_Tint = tuple[float, float, float, float, _Rgb, float]
#: Key of the label, edge of the text, alignment.
_Column = tuple[str, float, str]


@dataclass(frozen=True)
class _Grid:
    """The columns of the lines, and how wide the description is."""

    columns: tuple[_Column, ...]
    description: float


_PRICED = _Grid((("doc.description", 3, "l"), ("doc.quantity", 111, "r"),
                 ("doc.unit_price", 136, "r"), ("doc.vat", 151, "r"),
                 ("doc.line_total", 175, "r")), 84)
_DELIVERY = _Grid((("doc.code", 3, "l"), ("doc.description", 40, "l"), ("doc.unit", 150, "r"),
                   ("doc.quantity", 175, "r")), 92)
_DELIVERY_PRICED = _Grid((("doc.code", 3, "l"), ("doc.description", 31, "l"),
                          ("doc.unit", 101, "r"), ("doc.quantity", 117, "r"),
                          ("doc.unit_price", 137, "r"), ("doc.vat", 151, "r"),
                          ("doc.line_total", 175, "r")), 58)


@dataclass
class _Instalment:
    """One payment, as its row says it."""

    means: str
    code: str
    due: str
    amount: str
    #: The IBAN, then what goes under it in small: bank, BIC, holder.
    account: list[str]


@dataclass
class _Document:
    """What a document says, ready to be laid out."""

    title: str
    number: str
    #: The rest of the header, on one line: date, validity, what the title leaves out.
    about: list[str]
    author: str
    parties: list[tuple[str, list[str]]]
    grid: _Grid
    rows: list[_Row]
    facts: list[tuple[str, str]] = field(default_factory=list)
    references: list[str] = field(default_factory=list)
    #: Rate, the reason of a zero one, taxable amount, tax.
    vat: list[tuple[str, str, str, str]] = field(default_factory=list)
    #: Label, amount, and whether it is a total itself.
    totals: list[tuple[str, str, bool]] = field(default_factory=list)
    #: The figure in the coloured block: what the reader looks for.
    due: tuple[str, str] | None = None
    payments: list[_Instalment] = field(default_factory=list)
    #: Label and text: the «Causale», the terms of an offer (no label), the bollo.
    notes: list[tuple[str, str]] = field(default_factory=list)
    statements: list[str] = field(default_factory=list)
    acceptance: str = ""
    signatures: list[str] = field(default_factory=list)

    @property
    def running(self) -> str:
        """Its name: in the title of the file and on the pages after the first."""
        return " · ".join([f"{self.title} {self.number}", *self.about[:1]])

    def texts(self) -> list[str]:
        """Every string it draws, asked of the font before the first page."""
        return [
            self.running, self.author, *self.about,
            *(text for label, rows in self.parties for text in (label, *rows)),
            *(text for pair in (*self.facts, *self.notes) for text in pair),
            *(text for label, amount, _ in self.totals for text in (label, amount)),
            *(self.due or ()), *self.references, *self.statements, self.acceptance,
            *self.signatures, *(text for row in self.vat for text in row),
            *(text for p in self.payments
              for text in (p.means, p.code, p.due, p.amount, *p.account)),
            *(text for row in self.rows
              for text in (row.description, row.code, row.note, *row.codes, *row.cells,
                           *(part for pair in row.adjustments for part in pair))),
        ]


# ── what the documents say ──────────────────────────────────────────────────

def priced_pdf(doc, *, title: str, about: str | None, meta: list[str],
               info: list[tuple[str, str]], references: list[str], closing: list[str],
               acceptance: bool, branding: PdfBranding, logo, t: _Translator,
               figures: _Figures) -> bytes:
    """An invoice, a credit note, a quote, a pro forma."""
    issuer = _issuer(doc)
    home = issuer.country_code
    parties = [(t("doc.seller"), _party_rows(doc.seller, home, named_ids=True)),
               (t("doc.buyer"), _party_rows(doc.buyer, home, named_ids=True))]
    facts = list(info)
    transport = getattr(doc, "transport", None)
    if transport is not None:
        # The invoice that travels with the goods instead of a delivery note.
        parties += _transport_parties(transport, t, home, named_ids=True)
        facts += _named_travel(_travel(transport, t, figures), t)

    def money(amount: Decimal) -> str:
        return figures.money(q2(amount))

    totals = [(t("doc.surcharge" if ac.is_charge else "doc.discount")
               + (f" — {ac.reason}" if ac.reason else ""), money(ac.signed), False)
              for ac in doc.allowances_charges]
    totals += [(f"Cassa previdenziale {fund.kind} {figures.rate(fund.rate)}", money(fund.amount),
                False) for fund in doc.funds]
    totals += [(t("doc.taxable"), money(doc.taxable_total()), False),
               (t("doc.vat"), money(doc.tax_total()), False)]
    if doc.rounding:
        totals.append((t("doc.rounding"), money(doc.rounding), False))
    due = (t("doc.total"), f"{money(doc.total_document())} {doc.currency}")
    if doc.withholdings and doc.withholding_total():
        totals += [(*due, True), (t("doc.withholding"), money(-doc.withholding_total()), False)]
        due = (t("doc.amount_due"), f"{money(doc.total_payable())} {doc.currency}")

    notes = [(t("doc.notes"), getattr(doc, "causale", None) or ""),
             ("", getattr(doc, "notes", None) or "")]
    if doc.stamp_duty:
        notes.append((t("doc.stamp_duty_virtual"), f"{money(doc.stamp_duty)} {doc.currency}"))
    return _compose(_Document(
        title=title, number=meta[0], about=[*meta[1:], *([about] if about else [])],
        author=_party_rows(issuer)[0], parties=parties, grid=_PRICED,
        rows=_priced_rows(doc, t, figures), facts=facts, references=references,
        vat=[_vat_row(v, doc.date, money, figures) for v in doc.vat_summary()],
        totals=totals, due=due,
        payments=[_instalment(p, f"{money(amount)} {doc.currency}", doc.seller.display_name(), t)
                  for p, amount in zip(doc.payments, _payment_amounts(doc), strict=True)],
        notes=[(label, text) for label, text in notes if text], statements=closing,
        acceptance=t("doc.acceptance") if acceptance else ""), branding=branding, logo=logo, t=t)


def delivery_pdf(note, *, title: str, about: str | None, meta: list[str],
                 parties: list[tuple[str, list[str]]], travel: list[tuple[str, str]],
                 info: list[tuple[str, str]], references: list[str], rows: list[_Row],
                 priced: bool, signatures: list[str], branding: PdfBranding, logo,
                 t: _Translator, figures: _Figures) -> bytes:
    """The delivery note. One with prices says what the goods are worth, before VAT:
    it is what the customer will find on the deferred invoice."""
    due = None
    if priced:
        taxable = figures.money(q2(sum((line.total for line in note.lines), Decimal("0"))))
        due = (t("doc.taxable_total"), f"{taxable} {note.currency}")
    return _compose(_Document(
        title=title, number=meta[0], about=[*meta[1:], *([about] if about else [])],
        author=_party_rows(note.seller)[0], parties=parties,
        grid=_DELIVERY_PRICED if priced else _DELIVERY, rows=rows,
        facts=[*_named_travel(travel, t), *info], references=references, due=due,
        notes=[(t("doc.notes"), note.notes)] if note.notes else [],
        signatures=signatures), branding=branding, logo=logo, t=t)


def _named_travel(travel: list[tuple[str, str]], t: _Translator) -> list[tuple[str, str]]:
    # In a grid of labelled values the vehicle needs its label, that the rows of
    # the classic layout do without.
    return [(label or t("doc.transport_means"), value) for label, value in travel]


def _vat_row(v: VatSummary, day, money: Callable[[Decimal], str],
             figures: _Figures) -> tuple[str, str, str, str]:
    """One rate, or one reason not to charge it, with the law the XML cites."""
    nature = v.nature.value if v.nature is not None else ""
    reason = legal_reference_on(v.exemption_reason, v.nature, day) or ""
    return (" · ".join(x for x in (figures.rate(v.vat_rate), nature) if x),
            _one_line(reason) if v.vat_rate == 0 else "", money(v.taxable), money(v.tax))


def _instalment(payment: Payment, amount: str, seller: str, t: _Translator) -> _Instalment:
    code = payment.means.value
    account: list[str] = []
    if payment.account is not None and payment.account.iban:
        iban = "".join(payment.account.iban.split()).upper()
        account.append(" ".join(iban[i:i + 4] for i in range(0, len(iban), 4)))
        holder = _one_line(payment.account.holder)
        account += [_one_line(payment.account.bank_name),
                    f"BIC {payment.account.bic}" if payment.account.bic else "",
                    # An account in another name (a factor) is what one must not miss.
                    holder if holder.casefold() != seller.casefold() else ""]
    return _Instalment(t(f"payment_means.{code}"), code, _date(payment.due_date), amount,
                       [x for x in account if x])


# ── where it goes ───────────────────────────────────────────────────────────

def _compose(document: _Document, *, branding: PdfBranding, logo, t: _Translator) -> bytes:
    canvas, mm = _reportlab()
    if logo is not None:
        branding = replace(branding, logo=logo)
    labels = [t(key) for key, _, _ in document.grid.columns]
    labels += [t(key) for key in ("doc.references", "doc.vat_summary", "doc.taxable", "doc.vat",
                                  "doc.payment", "doc.due_date", "doc.line_total")]
    font = _resolve_font([*document.texts(), *labels, t("doc.page_of", page=1234567890, pages=1),
                          "IBAN", *branding.footer_lines, _one_line(branding.watermark),
                          _one_line(branding.notice)], branding)
    pages, tints = 1, {}  # type: int, dict[int, list[_Tint]]
    while True:
        buffer = io.BytesIO()
        pdf = canvas.Canvas(buffer, pagesize=(_WIDE * mm, _HIGH * mm))
        pdf.setTitle(document.running)
        pdf.setAuthor(document.author)
        pdf.setCreator("einvoice")
        sheet = _Sheet(pdf, mm, (font or "Helvetica", font or "Helvetica-Bold"), branding, t,
                       running=f"{document.running} · {document.author}", pages=pages, under=tints)
        _draw(sheet, document)
        sheet.finish()
        _save(pdf)
        if sheet.page == pages and sheet.tints == tints:
            return buffer.getvalue()
        pages, tints = sheet.page, sheet.tints


def _draw(sheet: _Sheet, document: _Document) -> None:
    _heading(sheet, document)
    _cards(sheet, document.parties)
    _facts(sheet, document.facts, document.references)
    # The last line stays with what closes the document, as in the classic layout.
    closing = 5.0 + max(_vat_height(sheet, document), _totals_height(sheet, document))
    if document.signatures:
        notes = sum(_note_height(rows, label) for label, rows in _note_rows(sheet, document))
        closing += (7 if document.due else 0) + notes + _SIGNATURE
    _lines(sheet, document.grid, document.rows, closing)
    _summary(sheet, document)
    _payments(sheet, document.payments)
    _notes(sheet, document)
    _signatures(sheet, document)


class _Sheet:
    """Pages with a cursor ``y`` in millimetres, and what every page has."""

    def __init__(self, pdf, mm: float, fonts: tuple[str, str], branding: PdfBranding,
                 t: _Translator, *, running: str, pages: int, under: dict[int, list[_Tint]]):
        self.pdf, self.mm, self.t = pdf, mm, t
        self.body, self.bold = fonts
        self.branding, self.running, self.pages = branding, running, pages
        self.accent = _accent_rgb(branding.accent) or _accent_rgb(_SLATE) or _INK
        reads = _contrast_on_white(self.accent) >= _READABLE_CONTRAST
        #: On the coloured blocks white, or black where white would not be read.
        self.on_accent = _WHITE if reads else _BLACK
        self.light = _mix(self.accent, 0.10)
        self.heading = self.accent if _contrast(self.accent, self.light) >= _READABLE_CONTRAST \
            else _INK
        self.footer = [row for line in branding.footer_lines
                       for row in _wrap(_one_line(line), self.body, 7, 138 * mm) if row]
        self.bottom = 8 + 3.3 * max(len(self.footer) - 1, 0) + 4 + 5
        self.under, self.tints = under, {}  # type: dict[int, list[_Tint]], dict[int, list[_Tint]]
        self.page, self.y = 1, _HIGH
        self.on_new_page: Callable[[], None] | None = None
        self._start_page()

    # ── the page ────────────────────────────────────────────────────────────

    def _start_page(self) -> None:
        for x, y, width, height, color, radius in self.under.get(self.page, []):
            self.block(x, y, width, height, color, radius)
        _draw_watermark(self.pdf, _one_line(self.branding.watermark), self.bold,
                        _WIDE * self.mm, _HIGH * self.mm)
        if self.page > 1:
            self.block(0, _HIGH - 3, _WIDE, 3, self.accent)
            self.write(_LEFT, _HIGH - 11.5,
                       _wrap(self.running, self.body, 8, _ROOM * self.mm)[0], 8, color=_MUTED)
            self.y = _HIGH - 17

    def finish(self) -> None:
        top = self.bottom - 5
        self.line(_LEFT, top, _RIGHT)
        baseline = 8 + 3.3 * max(len(self.footer) - 1, 0)
        self.write(_RIGHT, baseline, self.t("doc.page_of", page=self.page, pages=self.pages), 7.5,
                   color=_MUTED, align="r")
        for i, row in enumerate(self.footer):
            self.write(_LEFT, baseline - 3.3 * i, row, 7, color=_MUTED)
        self.pdf.showPage()

    def ensure(self, height: float) -> None:
        # The tolerance is for the rounding of many small steps.
        if self.y - height < self.bottom - 1e-6:
            self.finish()
            self.page += 1
            self._start_page()
            if self.on_new_page is not None:
                self.on_new_page()

    @property
    def capacity(self) -> float:
        """What fits on a page after the first, under the header of the table."""
        return _HIGH - 17 - self.bottom - _HEADER - 1

    # ── the marks ───────────────────────────────────────────────────────────

    def width(self, text: str, size: float, bold: bool = False) -> float:
        from reportlab.pdfbase.pdfmetrics import stringWidth

        return stringWidth(text, self.bold if bold else self.body, size) / self.mm

    def fit(self, text: str, size: float, room: float, bold: bool = False,
            least: float = 0.0) -> float:
        """The size, up to ``size``, at which ``text`` stays within ``room``."""
        wide = self.width(text, size, bold)
        return max(least, size * room / wide) if wide > room > 0 else size

    def rows(self, text: str, size: float, room: float, bold: bool = False) -> list[str]:
        return _wrap(text, self.bold if bold else self.body, size, room * self.mm)

    def write(self, x: float, y: float, text: str, size: float, *, bold: bool = False,
              color: _Rgb = _INK, align: str = "l") -> None:
        self.pdf.setFont(self.bold if bold else self.body, size)
        self.pdf.setFillColorRGB(*color)
        draw = self.pdf.drawString if align == "l" else self.pdf.drawRightString
        draw(x * self.mm, y * self.mm, text)

    def block(self, x: float, y: float, width: float, height: float, color: _Rgb,
              radius: float = 0.0) -> None:
        """A filled rectangle, ``y`` its lower edge, over what is already drawn."""
        self.pdf.setFillColorRGB(*color)
        mm = self.mm
        if radius:
            self.pdf.roundRect(x * mm, y * mm, width * mm, height * mm, radius * mm,
                               stroke=0, fill=1)
        else:
            self.pdf.rect(x * mm, y * mm, width * mm, height * mm, stroke=0, fill=1)

    def tint(self, x: float, y: float, width: float, height: float, color: _Rgb,
             radius: float = 0.0) -> None:
        """A light background: noted now, laid under the watermark on the next round."""
        self.tints.setdefault(self.page, []).append((x, y, width, height, color, radius))

    def line(self, x: float, y: float, to: float, color: _Rgb = _HAIRLINE,
             thickness: float = 0.5) -> None:
        self.pdf.setStrokeColorRGB(*color)
        self.pdf.setLineWidth(thickness)
        self.pdf.line(x * self.mm, y * self.mm, to * self.mm, y * self.mm)

    def frame(self, x: float, y: float, width: float, height: float, radius: float = 1.6) -> None:
        self.pdf.setStrokeColorRGB(*_HAIRLINE)
        self.pdf.setLineWidth(0.7)
        mm = self.mm
        self.pdf.roundRect(x * mm, y * mm, width * mm, height * mm, radius * mm, stroke=1, fill=0)


def _mix(color: _Rgb, share: float) -> _Rgb:
    """``share`` of the colour in white: 0.1 is a tint, 1 the colour itself."""
    red, green, blue = (1 - share * (1 - part) for part in color)
    return red, green, blue


def _contrast(color: _Rgb, background: _Rgb) -> float:
    """WCAG contrast of a colour on a lighter one."""
    return _contrast_on_white(color) / _contrast_on_white(background)


# ── the header ──────────────────────────────────────────────────────────────

def _heading(sheet: _Sheet, document: _Document) -> None:
    """A block in the company's colour: the title, the number, the date; on the
    right the logo on white paper, or the name of the company."""
    logo = _logo(sheet)
    names: list[str] = []
    if logo is not None:
        aside = logo[1] + 6
    else:
        names, name_size = _name_rows(sheet, document.author)
        aside = max(sheet.width(row, name_size, True) for row in names)
    room = _ROOM - aside - 9

    size = sheet.fit(document.title, 20, room, True, least=15)
    titles = sheet.rows(document.title, size, room, True)
    number_size = sheet.fit(document.number, 13, room, True)
    about = _packed(document.about, sheet.body, 9, room * sheet.mm)
    below = 12 + size * _CAP                         # the baseline of the first row
    step = size * _POINT * 1.15
    height = below + step * (len(titles) - 1) + 7.6 + 6 + 4.4 * (len(about) - 1) + 7.4
    if logo is not None:
        height = max(height, logo[2] + 6 + 13)

    sheet.block(0, _HIGH - height, _WIDE, height, sheet.accent)
    y = _HIGH - below
    for i, row in enumerate(titles):
        sheet.write(_LEFT, y - step * i, row, size, bold=True, color=sheet.on_accent)
    y -= step * (len(titles) - 1) + 7.6
    sheet.write(_LEFT, y, document.number, number_size, bold=True, color=sheet.on_accent)
    y -= 6
    for row in about:
        sheet.write(_LEFT, y, row, 9, color=sheet.on_accent)
        y -= 4.4
    if logo is not None:
        reader, width, high = logo
        x, bottom = _RIGHT - width - 6, _HIGH - (height + high + 6) / 2
        sheet.block(x, bottom, width + 6, high + 6, _WHITE, 2)
        mm = sheet.mm
        sheet.pdf.drawImage(reader, (x + 3) * mm, (bottom + 3) * mm, width=width * mm,
                            height=high * mm, mask="auto")
    else:
        y = _HIGH - below
        for row in names:
            sheet.write(_RIGHT, y, row, name_size, bold=True, color=sheet.on_accent, align="r")
            y -= name_size * _POINT * 1.2
    sheet.y = _HIGH - height - 6
    _notice(sheet)


def _logo(sheet: _Sheet):
    """The logo with the size it is drawn at, or ``None``.

    Read to the last pixel before the page is touched: one that turns out to be
    broken while it is being drawn would leave its white frame empty.
    """
    reader = _logo_reader(sheet.branding)
    if reader is None:
        return None
    try:
        reader.getRGBData()
        wide, high = reader.getSize()
        scale = min(min(sheet.branding.logo_width_mm, 74) / wide, 21 / high)
    except Exception:
        return None
    return reader, wide * scale, high * scale


def _name_rows(sheet: _Sheet, name: str) -> tuple[list[str], float]:
    """The company's name in at most three rows; the whole of it is in its box."""
    for size in (12.0, 11.0, 10.0, 9.0):
        rows = sheet.rows(name, size, 66, True)
        if len(rows) <= 3:
            return rows, size
    return [*rows[:2], f"{rows[2]}..."], size


def _notice(sheet: _Sheet) -> None:
    notice = _one_line(sheet.branding.notice)
    if not notice:
        return
    rows = sheet.rows(notice, 8.5, _ROOM - 11, True)
    height = 4.0 * len(rows) + 3.4
    bottom = sheet.y - height
    sheet.tint(_LEFT, bottom, _ROOM, height, sheet.light)
    sheet.block(_LEFT, bottom, 1.2, height, sheet.accent)
    for i, row in enumerate(rows):
        sheet.write(_LEFT + 5, sheet.y - 4.75 - 4.0 * i, row, 8.5, bold=True, color=_INK)
    sheet.y = bottom - 5


# ── who, and what else ──────────────────────────────────────────────────────

def _cards(sheet: _Sheet, parties: list[tuple[str, list[str]]]) -> None:
    """The parties side by side, two in a row, or three when three are all."""
    across = 3 if len(parties) == 3 else 2
    gap = 5.0
    width = (_ROOM - gap * (across - 1)) / across
    for start in range(0, len(parties), across):
        cards = []
        for label, (name, *rows) in parties[start:start + across]:
            names = sheet.rows(name, 10, width - 9, True)
            others = [text for row in rows for text in sheet.rows(row, 8.5, width - 9)]
            cards.append((label, names, others))
        height = max(10.9 + 4.4 * len(names) + 4.1 * len(others) + (0.6 if others else 0)
                     for _, names, others in cards)
        sheet.ensure(height)
        for i, (label, names, others) in enumerate(cards):
            x = _LEFT + (width + gap) * i
            sheet.tint(x, sheet.y - height, width, height, _CARD, 2)
            y = sheet.y - 5.8
            sheet.write(x + 4.5, y, label, 7.5, bold=True, color=sheet.heading)
            y -= 5.4
            for row in names:
                sheet.write(x + 4.5, y, row, 10, bold=True)
                y -= 4.4
            y -= 0.6
            for row in others:
                sheet.write(x + 4.5, y, row, 8.5, color=_SOFT)
                y -= 4.1
        sheet.y -= height + gap
    sheet.y -= 1


def _facts(sheet: _Sheet, facts: list[tuple[str, str]], references: list[str]) -> None:
    """A band of labelled values, and under it, at full width, the values that are
    a paragraph and the documents this one cites."""
    if not facts and not references:
        return
    long = [fact for fact in facts if len(sheet.rows(fact[1], 9, _ROOM / 4 - 5)) > 5]
    facts = [fact for fact in facts if fact not in long]
    if facts:
        across = 3 if len(facts) in (3, 5, 6, 9) else min(len(facts), 4)
        width = _ROOM / across
        for start in range(0, len(facts), across):
            cells = [(sheet.rows(label, 7.5, width - 5), sheet.rows(value, 9, width - 5))
                     for label, value in facts[start:start + across]]
            labels = max(len(label) if any(label) else 0 for label, _ in cells)
            values = max(len(value) for _, value in cells)
            height = 3.4 * labels + 4.2 * values + 3.2
            sheet.ensure(height)
            for i, (label, value) in enumerate(cells):
                x = _LEFT + width * i
                for j, row in enumerate(label):
                    sheet.write(x, sheet.y - 2.6 - 3.4 * j, row, 7.5, color=_MUTED)
                for j, row in enumerate(value):
                    sheet.write(x, sheet.y - 3.0 - 3.4 * labels - 4.2 * j, row, 9)
            sheet.y -= height
    for title, text in long:
        _paragraph(sheet, title, sheet.rows(text, 9, _ROOM), 9)
    if references:
        _paragraph(sheet, sheet.t("doc.references"),
                   _packed(references, sheet.body, 9, _ROOM * sheet.mm, between="  ·  "), 9)
    sheet.y -= 1.5


def _paragraph(sheet: _Sheet, label: str, rows: list[str], size: float) -> None:
    """Text at full width under its label, over as many pages as it takes."""
    step = size * _POINT * 1.33
    if label:
        sheet.ensure(3.6 + step)
        sheet.write(_LEFT, sheet.y - 2.6, label, sheet.fit(label, 7.5, _ROOM), color=_MUTED)
        sheet.y -= 3.6
    for row in rows:
        sheet.ensure(step)
        sheet.write(_LEFT, sheet.y - step + 1.25, row, size)
        sheet.y -= step
    sheet.y -= 3.2


# ── the lines ───────────────────────────────────────────────────────────────

_HEADER = 7.4
#: From the top of a line to its first baseline, and from the last one down.
_ABOVE, _BELOW = 4.3, 2.0

#: How far below the previous row, and what draws it, given the baseline.
_Strip = tuple[float, Callable[[float], None]]


def _table_header(sheet: _Sheet, labels: Sequence[tuple[str, float, str]]) -> None:
    """The tinted band with the names of the columns, none over the next."""
    sheet.tint(_LEFT, sheet.y - _HEADER, _ROOM, _HEADER, sheet.light, 1.2)
    taken = 0.0
    for i, (label, offset, align) in enumerate(labels):
        if align == "l":
            following = labels[i + 1][1:] if i + 1 < len(labels) else (_ROOM, "l")
            # Up to the next column, or up to half of one that is written from the right.
            room = following[0] - offset - 2 - (18 if following[1] == "r" else 0)
            size = sheet.fit(label, 7.5, room, True)
            taken = offset + sheet.width(label, size, True)
        else:
            size = sheet.fit(label, 7.5, offset - taken - 2, True)
            taken = offset
        sheet.write(_LEFT + offset, sheet.y - _HEADER / 2 - 7.5 * _CAP / 2, label, size,
                    bold=True, color=sheet.heading, align=align)
    sheet.y -= _HEADER


def _lines(sheet: _Sheet, grid: _Grid, rows: list[_Row], closing: float) -> None:
    """The lines of the document. One stays whole on its page, with its codes and
    its discounts; the last with what closes the document; the header of the table
    and the delivery note a line comes from are said again on every page."""
    labels = [(sheet.t(key), offset, align) for key, offset, align in grid.columns]
    note = ""

    def new_page() -> None:
        _table_header(sheet, labels)
        if note:
            _note_heading(sheet, note)

    # Not a header alone at the foot of the first page. A line of half a page
    # may well begin there: it is not worth a page that is half empty.
    first = _height(_line_strips(sheet, grid, rows[0])) if rows else 0
    sheet.ensure(_HEADER + min(first, 40) + (_NOTE if rows and rows[0].note else 0))
    _table_header(sheet, labels)
    sheet.on_new_page = new_page
    for i, row in enumerate(rows):
        strips = _line_strips(sheet, grid, row)
        begins = bool(row.note) and row.note != note
        if note and not row.note:
            # Of no delivery note at all (the carriage of the month): under the
            # last heading it would read as part of that one.
            sheet.line(_LEFT, sheet.y - 0.8, _RIGHT)
            sheet.y -= 1.6
        if row.note != note:
            note = ""  # a page that starts here is not of the note that has ended
        height = _height(strips) + (_NOTE if begins else 0)
        whole = height + (closing if row is rows[-1] else 0)
        if whole <= sheet.capacity:
            sheet.ensure(whole)
        elif height <= sheet.capacity:
            sheet.ensure(height)
        if begins:
            _note_heading(sheet, row.note)
        note = row.note
        _strips(sheet, strips, _ZEBRA if i % 2 else None)
    sheet.on_new_page = None
    sheet.line(_LEFT, sheet.y, _RIGHT)
    sheet.y -= 5


_NOTE = 7.0


def _note_heading(sheet: _Sheet, note: str) -> None:
    """The delivery note the lines below come from."""
    size = 8.0
    sheet.block(_LEFT, sheet.y - 5.6, 0.9, 3.8, sheet.accent)
    sheet.write(_LEFT + 3, sheet.y - 4.7, sheet.rows(note, size, _ROOM - 6, True)[0], size,
                bold=True)
    sheet.y -= _NOTE


def _height(strips: list[_Strip]) -> float:
    return _ABOVE + sum(step for step, _ in strips) + _BELOW


def _strips(sheet: _Sheet, strips: list[_Strip], shade: _Rgb | None) -> None:
    """Draw one line, over as many pages as a very long one needs."""
    at = 0
    while at < len(strips):
        if sheet.y - _ABOVE - _BELOW < sheet.bottom - 1e-6:
            sheet.ensure(_ABOVE + _BELOW)
        top, y = sheet.y, sheet.y - _ABOVE
        while at < len(strips):
            step, draw = strips[at]
            if y - step - _BELOW < sheet.bottom - 1e-6 and y != top - _ABOVE:
                break
            y -= step
            draw(y)
            at += 1
        sheet.y = y - _BELOW
        if shade is not None:
            sheet.tint(_LEFT, sheet.y, _ROOM, top - sheet.y, shade)
        if at < len(strips):
            sheet.ensure(_HIGH)


def _line_strips(sheet: _Sheet, grid: _Grid, row: _Row) -> list[_Strip]:
    """The rows of text a line of the document takes."""
    names = [key for key, _, _ in grid.columns]
    at = names.index("doc.description")
    x = _LEFT + grid.columns[at][1]
    code = sheet.rows(row.code, 8.5, grid.columns[at][1] - 5) if at and row.code else []
    texts = [(text, 8.5, _INK, 3.9) for text in sheet.rows(row.description, 8.5,
                                                         grid.description)]
    texts += [(text, 7.0, _MUTED, 3.3)
              for text in _packed(row.codes, sheet.body, 7, grid.description * sheet.mm)]
    texts += [("", 8.5, _INK, 3.9)] * (len(code) - len(texts))

    def strip(i: int, text: str, size: float, color: _Rgb) -> Callable[[float], None]:
        def draw(y: float) -> None:
            if i < len(code):
                sheet.write(_LEFT + grid.columns[0][1], y, code[i], 8.5, color=_SOFT)
            if i == 0:
                _cells(sheet, grid, at, y, row.cells)
            sheet.write(x, y, text, size, color=color)
        return draw

    strips = [(0.0 if i == 0 else step, strip(i, text, size, color))
              for i, (text, size, color, step) in enumerate(texts)]
    for label, amount in row.adjustments:
        for i, text in enumerate(sheet.rows(label, 8, grid.description)):
            strips.append((4.0, _adjustment(sheet, grid, x, text, amount if i == 0 else "")))
    return strips


def _adjustment(sheet: _Sheet, grid: _Grid, x: float, text: str,
                amount: str) -> Callable[[float], None]:
    def draw(y: float) -> None:
        sheet.write(x, y, text, 8, color=_MUTED)
        sheet.write(_LEFT + grid.columns[-1][1], y, amount, 8, color=_MUTED, align="r")
    return draw


def _cells(sheet: _Sheet, grid: _Grid, at: int, y: float, cells: Iterable[str]) -> None:
    """The figures of a line; one too long for its column is written smaller."""
    taken = grid.columns[at][1] + grid.description
    for (key, offset, _), cell in zip(grid.columns[at + 1:], cells, strict=True):
        size = sheet.fit(cell, 8.5, offset - taken - 1.5)
        sheet.write(_LEFT + offset, y, cell, size, align="r",
                    color=_INK if key in ("doc.line_total", "doc.quantity") else _SOFT)
        taken = offset


# ── the figures at the end ──────────────────────────────────────────────────

#: Where the totals start: the summary of the VAT is on their left.
_TOTALS = 104.0
_BLOCK = 12.0


def _vat_rows(sheet: _Sheet, document: _Document) -> list[tuple[str, list[str], str, str]]:
    return [(rate, sheet.rows(reason, 7, 52) if reason else [], taxable, tax)
            for rate, reason, taxable, tax in document.vat]


def _vat_height(sheet: _Sheet, document: _Document) -> float:
    if not document.vat:
        return 0.0
    return _HEADER + sum(5.8 + 3.2 * len(reason)
                         for _, reason, _, _ in _vat_rows(sheet, document))


def _total_rows(sheet: _Sheet, document: _Document) -> list[tuple[list[str], str, bool]]:
    room = _ROOM - _TOTALS
    return [(sheet.rows(label, 9, room - 9 - sheet.width(amount, 9, strong), strong), amount,
             strong) for label, amount, strong in document.totals]


def _totals_height(sheet: _Sheet, document: _Document) -> float:
    if document.due is None:
        return 0.0
    return sum(5.4 + 4.0 * (len(label) - 1) for label, *_ in _total_rows(sheet, document)) \
        + (1.5 if document.totals else 0) + _BLOCK


def _summary(sheet: _Sheet, document: _Document) -> None:
    """The VAT rate by rate on the left, the totals on the right."""
    if document.due is None:
        return
    tall = _vat_height(sheet, document) > sheet.capacity
    sheet.ensure(max(0 if tall else _vat_height(sheet, document),
                     _totals_height(sheet, document)))
    top = sheet.y
    if tall:
        # Some twenty natures on one document: a table of its own, after the totals.
        _totals(sheet, document)
        sheet.y -= 7
        _vat_table(sheet, document)
        sheet.y -= 7
        return
    _vat_table(sheet, document)
    lowest = sheet.y
    sheet.y = top
    _totals(sheet, document)
    sheet.y = min(lowest, sheet.y) - 7


def _vat_table(sheet: _Sheet, document: _Document) -> None:
    if not document.vat:
        return
    width = _TOTALS - 8
    columns = [(sheet.t("doc.vat_summary"), 3.0, "l", 34.0), (sheet.t("doc.taxable"), 70.0, "r", 28.0),
               (sheet.t("doc.vat"), width - 3, "r", 21.0)]

    def header() -> None:
        sheet.tint(_LEFT, sheet.y - _HEADER, width, _HEADER, sheet.light, 1.2)
        for label, offset, align, room in columns:
            sheet.write(_LEFT + offset, sheet.y - _HEADER / 2 - 7.5 * _CAP / 2, label,
                        sheet.fit(label, 7.5, room, True), bold=True, color=sheet.heading,
                        align=align)
        sheet.y -= _HEADER

    header()
    sheet.on_new_page = header
    for rate, reason, taxable, tax in _vat_rows(sheet, document):
        height = 5.8 + 3.2 * len(reason)
        sheet.ensure(height)
        y = sheet.y - 4.1
        sheet.write(_LEFT + 3, y, rate, 8.5)
        sheet.write(_LEFT + 70, y, taxable, sheet.fit(taxable, 8.5, 38), align="r")
        sheet.write(_LEFT + width - 3, y, tax, sheet.fit(tax, 8.5, 21), align="r")
        for i, row in enumerate(reason):
            sheet.write(_LEFT + 3, y - 3.4 - 3.2 * i, row, 7, color=_MUTED)
        sheet.y -= height
        sheet.line(_LEFT, sheet.y, _LEFT + width)
    sheet.on_new_page = None


def _totals(sheet: _Sheet, document: _Document) -> None:
    """The rows that make the total, and the total in the coloured block."""
    if document.due is None:
        return
    x, y = _LEFT + _TOTALS, sheet.y
    for labels, amount, strong in _total_rows(sheet, document):
        for i, row in enumerate(labels):
            sheet.write(x + 4, y - 3.9 - 4.0 * i, row, 9, bold=strong,
                        color=_INK if strong else _SOFT)
        y -= 5.4 + 4.0 * (len(labels) - 1)
        sheet.write(_RIGHT - 4, y + 1.5, amount, 9, bold=strong, align="r")
    if document.totals:
        y -= 1.5
    label, amount = document.due
    width = _ROOM - _TOTALS
    sheet.block(x, y - _BLOCK, width, _BLOCK, sheet.accent, 2)
    size = sheet.fit(amount, 14, width - 30, True)
    sheet.write(_RIGHT - 4, y - _BLOCK / 2 - size * _CAP / 2, amount, size, bold=True,
                color=sheet.on_accent, align="r")
    room = width - 12 - sheet.width(amount, size, True)
    size = sheet.fit(label, 9.5, room, True, least=8)
    names = sheet.rows(label, size, room, True)
    if len(names) > 3:
        names, size = [label], sheet.fit(label, 8, room, True)
    first = y - _BLOCK / 2 - size * _CAP / 2 + 1.7 * (len(names) - 1)
    for i, row in enumerate(names):
        sheet.write(x + 4, first - 3.4 * i, row, size, bold=True, color=sheet.on_accent)
    sheet.y = y - _BLOCK


def _payments(sheet: _Sheet, payments: list[_Instalment]) -> None:
    """One row per instalment: how, by when, where to, how much."""
    if not payments:
        return
    with_account = any(p.account for p in payments)
    labels = [(sheet.t("doc.payment"), 3.0, "l"), (sheet.t("doc.due_date"), 66.0, "l")]
    if with_account:
        labels.append(("IBAN", 92.0, "l"))
    labels.append((sheet.t("doc.line_total"), 175.0, "r"))

    def means(payment: _Instalment) -> list[str]:
        return sheet.rows(payment.means, 8.5, 59 - sheet.width(payment.code, 7) - 2)

    def account(payment: _Instalment) -> list[str]:
        return [*payment.account[:1],
                *_packed(payment.account[1:], sheet.body, 7, 56 * sheet.mm)]

    def height(payment: _Instalment) -> float:
        return 6.2 + 3.7 * (max(len(means(payment)), len(account(payment)), 1) - 1)

    def header() -> None:
        _table_header(sheet, labels)

    whole = _HEADER + sum(height(p) for p in payments)
    sheet.ensure(whole if whole <= sheet.capacity else _HEADER + height(payments[0]))
    header()
    sheet.on_new_page = header
    for payment in payments:
        sheet.ensure(height(payment))
        y = sheet.y - 4.2
        words = means(payment)
        for i, row in enumerate(words):
            sheet.write(_LEFT + 3, y - 3.7 * i, row, 8.5)
        last = y - 3.7 * (len(words) - 1)
        sheet.write(_LEFT + 3 + sheet.width(words[-1], 8.5) + 1.8, last, payment.code, 7,
                    color=_MUTED)
        sheet.write(_LEFT + 66, y, payment.due, 8.5)
        for i, row in enumerate(account(payment)):
            sheet.write(_LEFT + 92, y - 3.7 * i, row, 7 if i else sheet.fit(row, 8.5, 56),
                        color=_MUTED if i else _INK)
        sheet.write(_LEFT + 175, y, payment.amount,
                    sheet.fit(payment.amount, 8.5, 25 if with_account else 80), align="r")
        sheet.y -= height(payment)
        sheet.line(_LEFT, sheet.y, _RIGHT)
    sheet.on_new_page = None
    sheet.y -= 6


def _note_rows(sheet: _Sheet, document: _Document) -> list[tuple[str, list[str]]]:
    return [(label, [row for paragraph in text.splitlines()
                     for row in sheet.rows(paragraph, 8.5, _ROOM)])
            for label, text in document.notes]


def _note_height(rows: list[str], label: str) -> float:
    return (3.6 if label else 0) + 8.5 * _POINT * 1.33 * len(rows) + 3.2


def _notes(sheet: _Sheet, document: _Document) -> None:
    for label, rows in _note_rows(sheet, document):
        _paragraph(sheet, label, rows, 8.5)
    for text in document.statements:
        rows = sheet.rows(text, 8.5, _ROOM - 11, True)
        height = 4.0 * len(rows) + 3.4
        sheet.ensure(height)
        sheet.tint(_LEFT, sheet.y - height, _ROOM, height, sheet.light)
        sheet.block(_LEFT, sheet.y - height, 1.2, height, sheet.accent)
        for i, row in enumerate(rows):
            sheet.write(_LEFT + 5, sheet.y - 4.75 - 4.0 * i, row, 8.5, bold=True)
        sheet.y -= height + 5


_SIGNATURE = 21.0


def _signatures(sheet: _Sheet, document: _Document) -> None:
    """Room to sign: under an offer, or three boxes at the foot of a delivery note."""
    if document.acceptance:
        sheet.ensure(_SIGNATURE)
        sheet.frame(_LEFT, sheet.y - _SIGNATURE, 88, _SIGNATURE)
        sheet.write(_LEFT + 3.5, sheet.y - 4.8, document.acceptance,
                    sheet.fit(document.acceptance, 7.5, 81), color=_MUTED)
        sheet.y -= _SIGNATURE + 5
    if document.signatures:
        sheet.ensure(_SIGNATURE)
        gap = 5.0
        width = (_ROOM - gap * (len(document.signatures) - 1)) / len(document.signatures)
        for i, label in enumerate(document.signatures):
            x = _LEFT + (width + gap) * i
            sheet.frame(x, sheet.bottom, width, _SIGNATURE)
            sheet.write(x + 3.5, sheet.bottom + _SIGNATURE - 4.8, label,
                        sheet.fit(label, 7.5, width - 7), color=_MUTED)
        sheet.y = sheet.bottom


__all__ = ["delivery_pdf", "priced_pdf"]

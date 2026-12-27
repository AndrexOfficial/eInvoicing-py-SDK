"""Le righe di testo di uno scontrino: larghezza della carta, cifre, stampa.

Compone e basta. I numeri li danno i documenti (:mod:`einvoice.receipt`,
:mod:`einvoice.deposits`), le parole il catalogo. Le funzioni pubbliche sono
:func:`~einvoice.receipt.receipt_lines` e :func:`~einvoice.receipt.print_receipt`.
"""
from __future__ import annotations

import contextlib
import textwrap
from collections.abc import Callable, Iterable
from decimal import Decimal
from typing import TYPE_CHECKING

from .i18n import normalize_locale, number_marks, translate
from .money import q2

if TYPE_CHECKING:
    from .models import LineItem
    from .receipt import CommercialDocument

#: Larghezze tipiche in caratteri: 80 mm ≈ 42/48 colonne, 58 mm ≈ 32.
DEFAULT_WIDTH = 42

#: Una descrizione più lunga si interrompe: è quanto ne ammette una fattura
#: (``Descrizione``, String1000), e su carta sono già venti righe.
_DESCRIPTION_LENGTH = 1000

#: Sotto questa larghezza una descrizione non sta accanto al suo importo.
_NARROWEST_LABEL = 8

#: Una stampante esegue i caratteri di controllo: ``ESC p`` in una descrizione
#: apre il cassetto. Un a capo sposta le righe che seguono.
_CONTROLS = dict.fromkeys((*range(0x20), *range(0x7F, 0xA0), 0x2028, 0x2029), " ")

#: Le parole del catalogo nella lingua del documento.
_Words = Callable[[str], str]


# ── cifre ─────────────────────────────────────────────────────────────────


def money(amount: Decimal, mark: str = ".") -> str:
    """L'importo con due decimali e il segno decimale della lingua: ``12,20``."""
    return f"{amount:.2f}".replace(".", mark)


def number(value: Decimal, mark: str = ".") -> str:
    """Una quantità o un'aliquota senza zeri in coda: «2.000» si legge duemila."""
    return f"{value.normalize():f}".replace(".", mark)


# ── righe ─────────────────────────────────────────────────────────────────


def clean(rows: Iterable[str]) -> list[str]:
    """Solo testo: nessun codice che la stampante eseguirebbe."""
    return [row.translate(_CONTROLS) for row in rows]


def wrapped(text: str, width: int) -> list[str]:
    """``text`` intero, su quante righe servono. Si va a capo fra le parole, e
    dentro una parola solo quando è più larga della carta."""
    return textwrap.wrap(text, max(width, 1), break_on_hyphens=False) or [""]


def centred(text: str, width: int) -> list[str]:
    """Il testo centrato, su più righe se non sta su una.

    ``str.center`` non accorcia e non manda a capo: una ragione sociale più larga
    della carta andrebbe a capo dove decide la stampante, a metà di una parola.
    """
    return [row.center(width).rstrip() for row in wrapped(text, width)]


def row(left: str, right: str, width: int) -> str:
    """Etichetta a sinistra, importo a destra, con l'importo intero.

    Se non ci sta tutto si taglia l'etichetta, mai la cifra.
    """
    space = width - len(right) - 1
    if space < 1:
        return right[:width]
    return f"{left[:space]:<{space}} {right}"


def labelled(label: str, value: str, width: int) -> str:
    """``Etichetta: valore`` su una riga, con il **valore** intero.

    Un codice fiscale o un codice lotteria tagliato non vale niente. Le
    etichette cambiano lunghezza con la lingua: si accorcia l'etichetta.
    """
    room = width - len(value) - 1
    if room < 1:
        return value[:width]
    return f"{label[:room]} {value}"


def described(text: str, amount: str, width: int) -> list[str]:
    """Una descrizione intera nella sua colonna, con l'importo sull'ultima riga."""
    if len(text) > _DESCRIPTION_LENGTH:
        text = text[:_DESCRIPTION_LENGTH - 3] + "..."
    room = width - len(amount) - 1
    if room < _NARROWEST_LABEL:
        return [*wrapped(text, width), row("", amount, width)]
    *above, last = wrapped(text, room)
    return [*above, row(last, amount, width)]


def _line_rows(line: LineItem, gross: Decimal, width: int, locale: str, mark: str) -> list[str]:
    """Una riga venduta: prezzo pieno, quantità, e sotto lo sconto. Le cifre a
    destra risommano al totale."""
    unit = line.unit_price * (Decimal("1") + line.vat_rate / Decimal("100"))
    full = q2(unit * line.quantity)
    rows = described(line.description, money(full, mark), width)
    if line.quantity != 1:
        rows.append(f"  {number(line.quantity, mark)} x {money(q2(unit), mark)}"[:width])
    if line.discounts:
        change = gross - full
        label = translate("doc.surcharge" if change > 0 else "doc.discount", locale)
        percents = line.discount_percentages()
        if None not in percents:
            label += " " + "+".join(number(p, mark) for p in percents if p is not None) + "%"
        rows.append(row(f"  {label}", money(change, mark), width))
    return rows


# ── il documento ──────────────────────────────────────────────────────────


def receipt_lines(doc: CommercialDocument, width: int = DEFAULT_WIDTH,
                  locale: str | None = None) -> list[str]:
    """Il documento come righe di testo, larghe al più ``width`` caratteri.

    Nessun codice di controllo, nemmeno se sta in una descrizione o
    nell'intestazione: solo testo. Va bene per l'anteprima a schermo, per un
    allegato, per un test, e sono le stesse righe che :func:`print_receipt`
    manda alla stampante.

    ``locale`` vince su quella del documento; omessa, si stampa nella lingua
    del paese di fatturazione: le parole, i mezzi di pagamento e il segno
    decimale (``12,20`` in italiano, ``12.20`` in inglese). Una descrizione più
    larga della carta va a capo, con l'importo sull'ultima riga.
    """
    lang = normalize_locale(locale) if locale else doc.resolved_locale()
    mark = number_marks(lang)[1]
    rule = "-" * width

    def t(key: str) -> str:
        return translate(key, lang)

    out = _heading(doc, width, t)
    out.append(rule)
    for line in doc.lines:
        out.extend(_line_rows(line, doc.line_gross(line), width, lang, mark))
    out.append(rule)
    out.append(row(t("doc.total"), f"{money(doc.total(), mark)} {doc.currency}", width))
    summaries = doc.vat_summary()
    if summaries:
        out.append("")
        out.append(row(t("doc.taxable"), money(doc.taxable_total(), mark), width))
        out.extend(row(f'  {t("doc.vat")} {number(s.vat_rate, mark)}%', money(s.tax, mark), width)
                   for s in summaries)
    out.extend(_tender_rows(doc, width, t, mark))
    out.append(rule)
    out.extend(_closing(doc, width, t))
    return clean(out)


def _heading(doc: CommercialDocument, width: int, t: _Words) -> list[str]:
    out = centred(doc.merchant, width) if doc.merchant else []
    for detail in doc.merchant_details:
        out.extend(centred(detail, width))
    if out:
        out.append("-" * width)
    out.extend(centred(t("receipt.commercial_document" if doc.fiscal else "receipt.courtesy_copy"), width))
    if doc.kind.reverses:
        # Un reso letto come una vendita è un cliente che paga due volte: il
        # tipo sta sotto il titolo, e subito dopo il documento che rettifica.
        out.extend(centred(t(f"receipt.{doc.kind.value}_title"), width))
        if doc.refers_to is not None:
            out.extend(centred(f'{t("receipt.reference")} {doc.refers_to.number} '
                               f'{doc.refers_to.date:%d/%m/%Y}', width))
    if not doc.fiscal:
        # Il documento fiscale lo emette il registratore: qui si scrive che
        # questa è una copia, invece di lasciarlo dedurre.
        out.extend(centred(t("receipt.not_fiscal"), width))
    return out


def _tender_rows(doc: CommercialDocument, width: int, t: _Words, mark: str) -> list[str]:
    out: list[str] = []
    if doc.payments:
        out.append("")
        for payment in doc.payments:
            label = t(f"pos_method.{payment.method.value}")
            if doc.kind.reverses:
                label = f'{t("receipt.refund")} {label}'
            out.append(row(label, money(payment.amount, mark), width))
        if doc.change() > 0:
            out.append(row(t("receipt.change"), money(doc.change(), mark), width))
    if doc.tips:
        # Sotto i pagamenti e fuori dal totale: la mancia non è corrispettivo.
        out.append("")
        for tip in doc.tips:
            label = f'{t("receipt.tip")} {t(f"pos_method.{tip.method.value}")}'
            out.append(row(label, money(tip.amount, mark), width))
    return out


def _closing(doc: CommercialDocument, width: int, t: _Words) -> list[str]:
    out = [row(f'{t("doc.number")} {doc.number}', doc.date.strftime("%d/%m/%Y"), width)]
    if doc.customer_tax_id:
        out.append(labelled(f'{t("receipt.customer_tax_id")}:', doc.customer_tax_id, width))
    if doc.rt_serial:
        out.append(labelled(t("receipt.device"), doc.rt_serial, width))
    if doc.lottery_code and doc.fully_electronic:
        out.append(labelled(f'{t("receipt.lottery")}:', doc.lottery_code, width))
    for line in doc.footer:
        out.extend(centred(line, width))
    return out


# ── la stampante ──────────────────────────────────────────────────────────


def print_receipt(doc: CommercialDocument, printer, *, width: int = DEFAULT_WIDTH,
                  cut: bool = True, open_drawer: bool = False,
                  locale: str | None = None) -> None:
    """Manda il documento a una stampante ESC/POS già aperta.

    ``printer`` è qualunque oggetto con l'interfaccia di python-escpos:
    ``Network``, ``Usb``, ``Serial``, o il loro ``Dummy()`` che raccoglie i
    byte in memoria. **Non viene importato niente**: chi non stampa non
    installa nulla.

    Le code page restano alla libreria di stampa. Uno scontrino italiano è
    pieno di accenti e di ``€``, e ogni modello li vuole in una tabella
    diversa: per questo la funzione le passa testo e non byte.

    Il cassetto si apre **dopo** il taglio e solo se richiesto.
    """
    lines = receipt_lines(doc, width, locale)
    total = translate("doc.total", locale or doc.resolved_locale())
    title_rows = len(centred(doc.merchant, width)) if doc.merchant else min(len(doc.merchant_details), 1)

    for index, line in enumerate(lines):
        # Il testo è già centrato con gli spazi: chiederlo anche alla stampante
        # sposta l'intestazione a destra.
        _set(printer, align="left", bold=index < title_rows or line.startswith(total))
        printer.text(line + "\n")

    _set(printer, align="left", bold=False)
    if cut:
        printer.cut()
    if open_drawer:
        # Pin 2 è lo standard di fatto; alcune stampanti cablano il 5.
        for pin in (2, 5):
            # Un pin non cablato non è un errore: la stampante lo ignora
            # o solleva, e in entrambi i casi l'altro pin fa il lavoro.
            with contextlib.suppress(Exception):
                printer.cashdraw(pin)


def _set(printer, **kwargs) -> None:
    """``set()`` è opzionale nell'interfaccia: un oggetto che non ce l'ha
    stampa comunque, senza grassetto."""
    setter = getattr(printer, "set", None)
    if setter is None:
        return
    try:
        setter(**kwargs)
    except TypeError:
        setter()

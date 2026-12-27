"""Il PDF: la copia che una persona legge.

L'XML è il documento fiscale; il PDF è quello che si allega a una mail, si
consegna al banco e si ritrova in un archivio tre anni dopo. I due prodotti che
incorporano il pacchetto se lo erano costruito ognuno per conto proprio, con il
risultato prevedibile: due impaginazioni, due traduzioni delle stesse voci, e
due modi di sbagliare i totali.

    from einvoice.pdf import invoice_pdf, receipt_pdf

    open("fattura.pdf", "wb").write(invoice_pdf(invoice, logo="logo.png"))
    open("scontrino.pdf", "wb").write(receipt_pdf(documento))

Restituiscono **byte**, come :func:`~einvoice.build_fattura_xml`: dove finiscano
lo decide chi chiama. Un modulo che scrive file da sé è un modulo che va
riscritto la prima volta che il file deve andare su un bucket.

**La lingua.** Di default quella del paese di fatturazione, con la stessa regola
del resto del pacchetto: chi legge lo scontrino al banco legge la lingua del
posto, non quella di chi ha scritto il software. Si può forzare.

**Il vestito.** :class:`PdfBranding` porta logo, colore, filigrana e avviso; i
dati propri di chi emette (il veicolo, l'agente, il giro di consegna) passano in
``info``, accanto alle parti::

    branding = PdfBranding(logo="logo.png", accent="#0B5FA5", localized_numbers=True)
    document_pdf(ddt, branding=branding,
                 info=[("Veicolo", "AB123CD"), ("Giro", "Bergamo nord")])

**La dipendenza.** ReportLab è un extra (``pip install einvoice[pdf]``), come
``cryptography`` per la firma: il core resta senza dipendenze, e chi non stampa
PDF non se lo porta dietro. Se manca, :class:`PdfUnavailable` lo dice —
distinguere «non è installato» da «il documento è rotto» è la stessa
distinzione che il modulo di firma fa da sempre, e per lo stesso motivo: la
prima è una questione di deploy, la seconda è un dato da correggere.
"""
from __future__ import annotations

import hashlib
import io
import math
import os
import re
import threading
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from decimal import Decimal
from functools import lru_cache
from typing import TYPE_CHECKING, Any

from ._messages import alphabets
from .errors import EInvoiceError, ValidationError
from .i18n import locale_for_country, normalize_locale, number_marks, translate
from .money import D, q2

if TYPE_CHECKING:  # pragma: no cover
    from .models import ArticleCode, Invoice, Party
    from .receipt import CommercialDocument

__all__ = ["PdfUnavailable", "PdfFontUnavailable", "PdfBranding",
           "invoice_pdf", "receipt_pdf", "quote_pdf", "proforma_pdf",
           "delivery_note_pdf", "document_pdf", "needs_unicode_font",
           "locales_without_font", "system_unicode_font", "font_for_text"]

#: Le etichette che i due renderer disegnano davvero. Il catalogo ne ha molte di
#: più — passi di setup, note — che in un PDF non entrano mai, e includerle
#: farebbe risultare «serve un font» anche dove non serve.
_PDF_LABEL_KEYS = (
    "doc.invoice", "doc.number", "doc.date", "doc.seller", "doc.buyer",
    "doc.description", "doc.quantity", "doc.unit_price", "doc.vat",
    "doc.line_total", "doc.taxable", "doc.total", "doc.payment", "doc.notes",
    "doc.kind.quote", "doc.kind.proforma", "doc.kind.delivery_note",
    "doc.kind.credit_note", "doc.kind.debit_note", "doc.kind.simplified_invoice",
    "doc.kind.advance_invoice", "doc.valid_until",
    "doc.acceptance", "doc.proforma_disclaimer", "doc.due_date",
    "doc.withholding", "doc.stamp_duty_virtual", "doc.amount_due", "doc.references",
    "doc.ref.invoice", "doc.ref.delivery_note", "doc.ref.order", "doc.ref.contract",
    "doc.destination", "doc.transport_reason", "doc.transport_by", "doc.carrier",
    "doc.packages", "doc.goods_appearance", "doc.gross_weight", "doc.net_weight",
    "doc.transport_start", "doc.freight", "doc.code", "doc.unit",
    "doc.signature_driver", "doc.signature_carrier", "doc.signature_recipient",
    "doc.discount", "doc.surcharge", "transport_by.sender", "transport_by.recipient", "transport_by.carrier",
    "freight.paid", "freight.collect",
    *(f"transport_reason.{r}" for r in (
        "sale", "return", "approval", "processing", "consignment",
        "free_of_charge", "loan", "repair", "transfer", "other")),
    "receipt.commercial_document", "receipt.courtesy_copy", "receipt.not_fiscal",
    "receipt.change", "receipt.lottery", "receipt.device",
    *(f"pos_method.{m}" for m in (
        "cash", "card", "meal_voucher", "bank_transfer", "cheque",
        "bankers_draft", "direct_debit", "pagopa", "not_collected", "other")),
)

#: Le etichette che un documento disegna solo a volte: il mezzo di pagamento, il
#: titolo del suo tipo, le voci dell'impaginazione «modern». Contano per sapere
#: in quali lingue si stampa senza un font; al font di un documento si chiedono
#: solo quelle che quel documento scrive.
_OCCASIONAL_LABEL_KEYS = (
    *(f"payment_means.MP{number:02d}" for number in range(1, 24)),
    *(f"doc.kind.{kind}" for kind in (
        "deferred_invoice", "fee_note", "self_invoice", "invoice_integration",
        "vat_warehouse_release", "san_marino_purchase", "invoicing_notice")),
    *(f"doc.about.TD{number}" for number in (16, 17, 18, 19, 20, 21, 23, 26, 27, 29)),
    "doc.page_of", "doc.vat_summary", "doc.taxable_total", "doc.rounding", "doc.transport_means",
)


class PdfUnavailable(EInvoiceError, RuntimeError):
    """L'extra ``[pdf]`` non è installato su questo deploy.

    Distinta da un errore sui dati: qui il documento va benissimo, manca una
    libreria. Chi cattura questa può rispondere «PDF non disponibile su questo
    server» e continuare a emettere l'XML, che è la parte fiscale.
    """


class PdfFontUnavailable(EInvoiceError, RuntimeError):
    """Il documento contiene caratteri che il font in uso non sa disegnare.

    Distinta da :class:`PdfUnavailable`, che riguarda la libreria: qui ReportLab
    c'è, il documento è valido, e manca un font.

    È un errore e non un ripiego silenzioso perché il ripiego silenzioso c'era e
    faceva danni: i font base di ReportLab sono Latin-1, e un nome greco, russo
    o arabo usciva stampato come una fila di punti interrogativi. Una copia di
    cortesia con al posto del nome del cliente è peggio di una copia che non
    esce — quella almeno si nota.

    Si risolve passando un font Unicode:
    ``PdfBranding(font_path="DejaVuSans.ttf")``.
    """


@dataclass
class PdfBranding:
    """Il vestito dell'azienda sul documento.

    ``logo`` accetta un percorso o i byte dell'immagine: chi lo tiene su disco
    e chi lo tiene su un bucket non devono scrivere codice diverso.
    """

    logo: str | bytes | os.PathLike | None = None
    #: Larghezza massima del logo in millimetri. L'altezza segue le proporzioni.
    logo_width_mm: float = 35.0
    #: Righe sotto l'intestazione: indirizzo, contatti, iscrizione REA.
    footer_lines: tuple[str, ...] = ()
    #: Un TrueType Unicode da usare al posto dei font base.
    #:
    #: Serve per tutto ciò che esce da Latin-1 — greco, cirillico, arabo, CJK,
    #: thai — cioè per buona parte delle trentuno lingue in cui il pacchetto sa
    #: già scrivere le etichette. ReportLab non ne spedisce uno adatto (nemmeno
    #: Vera, che si ferma al latino), quindi il file lo mette chi stampa:
    #: ``DejaVuSans.ttf`` è la scelta abituale.
    font_path: str | os.PathLike | None = None
    #: Il colore dell'azienda, nella forma ``#RRGGBB``: titolo, filetto sotto
    #: l'intestazione della tabella, totale. Se su bianco non si legge (un giallo,
    #: un celeste: contrasto sotto 4,5:1) colora solo i filetti e il testo resta
    #: nero. Lo scontrino non lo usa: imita la carta della termica.
    accent: str | None = None
    #: Una scritta diagonale grigio chiaro su ogni pagina («DEMO», «BOZZA»,
    #: «COPIA»). È la prima cosa disegnata: cifre e testi le passano sopra.
    watermark: str | None = None
    #: Un avviso in un riquadro sottile sotto l'intestazione, solo in prima
    #: pagina: «Documento dimostrativo: non valido ai fini fiscali».
    notice: str | None = None
    #: Le cifre come le scrive la lingua del documento: «1.234,56» in italiano,
    #: «1,234.56» in inglese. Spento, «1 234.56» in tutte. Lo scontrino non lo
    #: usa: ripete parola per parola le righe della termica, che hanno sempre il
    #: segno decimale della lingua («1234,56»).
    localized_numbers: bool = False
    #: L'impaginazione dei documenti A4: ``"classic"``, quella di sempre, o
    #: ``"modern"``: testata nel colore dell'azienda, parti in due riquadri, le
    #: righe di ``info`` in una fascia, IVA per aliquota, rate in tabella. Le
    #: cifre e i testi sono gli stessi. Lo scontrino non cambia.
    layout: str = "classic"

    def __post_init__(self) -> None:
        # Qui e non solo al momento di stampare: un colore sbagliato nelle
        # impostazioni si scopre salvandole, non alla prima fattura.
        _accent_rgb(self.accent)
        _checked_layout(self.layout)


#: Le impaginazioni di :attr:`PdfBranding.layout`.
PDF_LAYOUTS: tuple[str, ...] = ("classic", "modern")


def _checked_layout(layout: str) -> str:
    """L'impaginazione, se esiste. Si chiede anche al momento di stampare: il
    branding si può cambiare dopo averlo creato."""
    if layout not in PDF_LAYOUTS:
        raise ValidationError(f"Impaginazione del documento sconosciuta: {layout!r}. "
                              f"Disponibili: {', '.join(PDF_LAYOUTS)}")
    return layout


_Rgb = tuple[float, float, float]

#: Il contrasto minimo del testo normale (WCAG 2, livello AA).
_READABLE_CONTRAST = 4.5


def _accent_rgb(accent: str | None) -> _Rgb | None:
    """Il colore come lo vuole ReportLab, o ``None`` se non è stato scelto."""
    if accent is None or accent == "":
        return None
    match = (re.fullmatch(r"#([0-9a-fA-F]{2})([0-9a-fA-F]{2})([0-9a-fA-F]{2})", accent)
             if isinstance(accent, str) else None)
    if match is None:
        raise ValidationError(f"Colore del documento non valido: {accent!r}. Serve la forma "
                              "#RRGGBB, per esempio #0B5FA5")
    red, green, blue = (int(part, 16) / 255 for part in match.groups())
    return red, green, blue


def _contrast_on_white(rgb: _Rgb) -> float:
    """Il rapporto di contrasto WCAG fra questo colore e la carta bianca."""
    red, green, blue = (c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb)
    return 1.05 / (0.2126 * red + 0.7152 * green + 0.0722 * blue + 0.05)


def _reportlab():
    """Importa ReportLab, o spiega che manca."""
    try:
        from reportlab.lib.units import mm
        from reportlab.pdfgen import canvas
    except ModuleNotFoundError as exc:  # pragma: no cover - dipende dal deploy
        raise PdfUnavailable(
            "La generazione PDF richiede l'extra [pdf]: pip install einvoice[pdf]"
        ) from exc
    return canvas, mm


def _logo_reader(branding: PdfBranding | None):
    """Il logo come oggetto disegnabile, o ``None``.

    Un logo illeggibile **non** ferma il documento: si stampa senza. Una fattura
    che non esce perché il PNG è corrotto è un danno peggiore di una fattura
    senza marchio, e il chiamante non ha modo di accorgersene prima.
    """
    if branding is None or branding.logo is None:
        return None
    try:
        from reportlab.lib.utils import ImageReader

        source: Any = branding.logo
        if isinstance(source, bytes):
            # ImageReader vuole un percorso o un file-like: i byte nudi li
            # accetta solo così, ed è il caso di chi tiene il logo su un bucket.
            source = io.BytesIO(source)
        return ImageReader(source)
    except Exception:
        return None


def _draw_logo(pdf, reader, branding: PdfBranding, x: float, top: float, mm: float) -> float:
    """Disegna il logo e restituisce quanto spazio verticale ha occupato.

    Anche qui l'immagine rotta non ferma il documento, e non è una ripetizione
    del controllo in :func:`_logo_reader`: ``ImageReader`` si costruisce
    volentieri su byte che poi non sa decodificare, e l'errore arriva al
    momento del disegno — cioè a documento già iniziato. Proteggere solo la
    costruzione lasciava scoperto proprio il caso per cui la protezione
    esisteva.
    """
    if reader is None:
        return 0.0
    try:
        width_px, height_px = reader.getSize()
        width = branding.logo_width_mm * mm
        height = width * (height_px / width_px) if width_px else 0
        pdf.drawImage(reader, x, top - height, width=width, height=height,
                      mask="auto", preserveAspectRatio=True, anchor="nw")
    except Exception:
        return 0.0
    return height


@lru_cache(maxsize=1)
def locales_without_font() -> frozenset[str]:
    """Le lingue in cui un PDF esce leggibile **senza** passare un font.

    Calcolata, non scritta a mano: se una traduzione cambia e introduce una
    lettera fuori da Latin-1, l'insieme si aggiorna da sé. Una lista fissa
    direbbe di sì a una lingua che nel frattempo ha smesso di esserlo.

    Oggi sono quattordici su trentuno — le altre diciassette (greco, cirillico,
    arabo, CJK, thai e tutto il latino esteso: polacco, ceco, ungherese,
    rumeno, baltico, maltese…) hanno bisogno di
    :attr:`PdfBranding.font_path`.
    """
    from .i18n import LOCALES, translate

    safe = set()
    for locale in LOCALES:
        text = "".join(translate(key, locale)
                       for key in (*_PDF_LABEL_KEYS, *_OCCASIONAL_LABEL_KEYS))
        if not _missing_glyphs([text], None):
            safe.add(locale)
    return frozenset(safe)


def needs_unicode_font(locale: str | None) -> bool:
    """Se stampare in questa lingua richiede un font Unicode.

    Da chiamare in configurazione, non al momento di stampare: sapere in
    anticipo che per il greco serve un file permette di procurarlo, mentre
    scoprirlo quando il cliente chiede la copia significa non dargliela.
    """
    from .i18n import normalize_locale

    return normalize_locale(locale) not in locales_without_font()


#: Dove cercare un font Unicode quando il chiamante non ne indica uno.
#:
#: Sono i percorsi dei pacchetti di sistema, non font impacchettati qui: un TTF
#: nel wheel sarebbero 700 KB per un caso che la maggior parte delle
#: installazioni non incontra, e una licenza in più da portarsi dietro. Su
#: un'immagine Debian basta ``fonts-dejavu-core``.
SYSTEM_FONT_CANDIDATES: tuple[str, ...] = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/TTF/DejaVuSans.ttf",
    "/usr/local/share/fonts/DejaVuSans.ttf",
    # Noto copre quello che DejaVu non copre: CJK e thai.
    "/usr/share/fonts/truetype/noto/NotoSansThai-Regular.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/Library/Fonts/Arial Unicode.ttf",
    "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
    # Arial Unicode è larga ma vecchia: non ha le lettere romene con la
    # virgola (Ș ș Ț ț, U+0218–021B), quindi su un Mac un documento in romeno
    # non trovava nessun font. L'Arial ordinaria e Times New Roman le hanno.
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "/Library/Fonts/Arial.ttf",
    "/System/Library/Fonts/Supplemental/Times New Roman.ttf",
    "/System/Library/Fonts/Supplemental/Tahoma.ttf",
    "C:\\Windows\\Fonts\\arialuni.ttf",
    "C:\\Windows\\Fonts\\arial.ttf",
    "C:\\Windows\\Fonts\\segoeui.ttf",
    "C:\\Windows\\Fonts\\tahoma.ttf",
)


@lru_cache(maxsize=1)
def system_unicode_font() -> str | None:
    """Il primo font Unicode di sistema, se ce n'è uno.

    Serve perché il pacchetto scrive le etichette in trentuno lingue: pretendere
    che ogni chiamante sappia di dover procurare un font per stampare in greco
    significa che in greco non stampa nessuno. Dove il font c'è — ed è il caso
    di quasi ogni immagine Linux con ``fonts-dejavu-core`` — funziona senza che
    nessuno debba saperlo.

    Resta un ripiego, non una garanzia: `PdfBranding.font_path` ha la
    precedenza, e dove non c'è nulla si solleva invece di stampare punti
    interrogativi.
    """
    return next((path for path in SYSTEM_FONT_CANDIDATES if os.path.isfile(path)), None)


#: Un solo thread alla volta registra un font o chiude un PDF. ReportLab tiene i
#: font in un registro del processo, e li legge con un cursore condiviso quando
#: ne scrive nel file le lettere usate: due PDF chiusi insieme si leggevano il
#: font a vicenda, con un ``IndexError`` o una lettera accentata sbagliata.
_FONT_LOCK = threading.Lock()


def _save(pdf) -> None:
    with _FONT_LOCK:
        pdf.save()


@lru_cache(maxsize=64)
def _font_name(path: str, _modified_ns: int, _size: int) -> str:
    """Il nome del font nel registro di ReportLab, che è uno per processo.

    Viene dal **contenuto** del file: due aziende che caricano ognuna il suo
    ``font.ttf`` hanno due font, e lo stesso file in due cartelle ne ha uno.
    Data e dimensione fanno rileggere un file sostituito.
    """
    with open(path, "rb") as file:
        digest = hashlib.file_digest(file, "sha256").hexdigest()[:16]
    return f"einvoice-{os.path.basename(path)}-{digest}"


def _load_font(path: str | os.PathLike, *, required: bool) -> str | None:
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    try:
        found = os.stat(path)
        name = _font_name(os.path.abspath(path), found.st_mtime_ns, found.st_size)
        with _FONT_LOCK:
            if name not in pdfmetrics.getRegisteredFontNames():
                pdfmetrics.registerFont(TTFont(name, str(path)))
    except Exception as exc:
        if required:
            raise PdfFontUnavailable(f"Font non caricabile: {path} ({exc})") from exc
        # Un font di sistema illeggibile non è un errore del chiamante: si
        # torna ai font base, e se il documento ne aveva bisogno lo dirà il
        # controllo di copertura.
        return None
    return name


def font_for_text(texts: Iterable[str], *,
                  font_path: str | os.PathLike | None = None) -> str | None:
    """Il nome del font ReportLab con cui disegnare questi testi, o ``None``.

    ``None`` significa «i font base bastano»: usa ``Helvetica`` e derivati.
    Altrimenti torna un font già **registrato** in ReportLab, pronto per
    ``canvas.setFont``.

    Serve a chi disegna un PDF proprio invece di usare :func:`invoice_pdf` — un
    layout di ripiego, una ricevuta su misura. Senza, ogni prodotto ricasca nel
    difetto che questo modulo ha appena chiuso: `Helvetica` cablata e il nome
    del cliente stampato come `???` appena esce da Latin-1, senza che niente
    fallisca.

        font = font_for_text([restaurant.name, customer.name])
        c.setFont(font or "Helvetica", 10)

    Solleva :class:`PdfFontUnavailable` se nessun font disponibile copre i
    testi: chi disegna a mano vuole saperlo prima di aprire la pagina, per gli
    stessi motivi per cui lo vuole sapere :func:`invoice_pdf`.
    """
    return _resolve_font(texts, PdfBranding(font_path=font_path) if font_path else None)


def _missing_glyphs(texts: Iterable[str], font: str | None) -> set[str]:
    """I caratteri che questo font non sa disegnare. Non solleva: risponde."""
    missing: set[str] = set()
    if font is None:
        # I font base di ReportLab si disegnano in **WinAnsi (CP1252)**, non in
        # Latin-1: la differenza non è accademica, perché è lì che sta l'euro.
        # `ord(ch) > 0xFF` avrebbe dichiarato indisegnabile il simbolo `€`
        # (U+20AC) — cioè avrebbe rifiutato di stampare un normalissimo
        # scontrino italiano su un'immagine senza font di sistema. Si chiede
        # alla codifica invece di indovinare dal punto di codice.
        for text in texts:
            for ch in text:
                try:
                    ch.encode("cp1252")
                except UnicodeEncodeError:
                    missing.add(ch)
        return missing

    from reportlab.pdfbase import pdfmetrics

    face = getattr(pdfmetrics.getFont(font), "face", None)
    cmap = getattr(face, "charToGlyph", None)
    if cmap is None:
        return missing
    for text in texts:
        missing.update(ch for ch in text if ord(ch) not in cmap and not ch.isspace())
    return missing


def _resolve_font(texts: Iterable[str], branding: PdfBranding | None) -> str | None:
    """Il font con cui disegnare questo documento — scelto, non trovato.

    Prendere il primo font di sistema disponibile non basta: DejaVu, che è
    quello che quasi ogni immagine Linux ha, copre latino, greco, cirillico e
    arabo ma **non** CJK e **non** thai. Un prodotto con l'interfaccia in
    giapponese avrebbe trovato un font, l'avrebbe usato, e avrebbe stampato
    caselle vuote: esattamente il difetto di prima con un passaggio in più.
    Quindi si prova la copertura e si passa al candidato successivo.

    La verifica si fa **prima** di aprire la pagina: un errore a documento
    iniziato lascia un PDF troncato, che è il modo peggiore di fallire.
    """
    texts = list(texts)

    if branding is not None and branding.font_path is not None:
        # Una scelta esplicita non si scavalca: se non basta, lo si dice.
        name = _load_font(branding.font_path, required=True)
        missing = _missing_glyphs(texts, name)
        if missing:
            raise PdfFontUnavailable(
                f"Il font indicato ({branding.font_path}) non sa disegnare "
                f"{_sample(missing)}. Serve un font che copra questo alfabeto."
            )
        return name

    if not _missing_glyphs(texts, None):
        # Tutto dentro Latin-1: i font base bastano e il PDF resta più leggero.
        return None

    tried: list[str] = []
    # Ciò che manca al candidato che ci è andato più vicino: è questo che
    # serve leggere nell'errore, non l'elenco di tutto ciò che esce da Latin-1
    # (che comprendeva lettere che il font provato sapeva disegnare benissimo).
    closest: set[str] | None = None
    for path in SYSTEM_FONT_CANDIDATES:
        if not os.path.isfile(path):
            continue
        name = _load_font(path, required=False)
        if name is None:
            continue
        if os.path.basename(path) not in tried:
            tried.append(os.path.basename(path))
        lacking = _missing_glyphs(texts, name)
        if not lacking:
            return name
        if closest is None or len(lacking) < len(closest):
            closest = lacking

    missing = closest if closest is not None else _missing_glyphs(texts, None)
    trovati = f" Provati senza successo: {', '.join(tried)}." if tried else \
        " Nessun font Unicode di sistema trovato."
    raise PdfFontUnavailable(
        f"Il documento contiene caratteri che nessun font disponibile sa "
        f"disegnare: {_sample(missing)}.{trovati} {_font_advice(tried)}"
    )


#: Il font di ogni pacchetto di sistema che il messaggio consiglia, col nome
#: sotto cui compare fra i candidati. Il primo è anche l'esempio proposto per
#: `PdfBranding.font_path`.
_FONT_PACKAGES: tuple[tuple[str, str], ...] = (
    ("DejaVuSans.ttf", "fonts-dejavu-core per latino/greco/cirillico/arabo"),
    ("NotoSansCJK-Regular.ttc", "fonts-noto-cjk per giapponese e cinese"),
    ("NotoSansThai-Regular.ttf", "fonts-noto-core per il thai"),
)


def _font_advice(tried: Iterable[str]) -> str:
    """Che cosa fare quando nessun font copre il documento.

    Si consiglia solo ciò che non è stato provato. Il testo era fisso, e su
    un'immagine Debian con DejaVu — cioè dove i prodotti girano — diceva
    «Provati senza successo: DejaVuSans.ttf» e subito dopo proponeva
    `font_path='DejaVuSans.ttf'` e `fonts-dejavu-core`: rimandava chi legge al
    font che aveva appena fallito (04/12/2026, visto dalla CI su Linux).
    """
    done = set(tried)
    example = _FONT_PACKAGES[0][0]
    how = (f"PdfBranding(font_path='{example}')" if example not in done
           else "PdfBranding(font_path=...)")
    packages = [label for font, label in _FONT_PACKAGES if font not in done]
    install = (f", oppure installalo nel sistema (su Debian: {', '.join(packages)})"
               if packages else "")
    return (f"Passa un TrueType che copra questo alfabeto con {how}{install}. "
            "Senza, al posto del testo uscirebbero punti interrogativi.")


def _sample(missing: set[str]) -> str:
    return alphabets(sorted(missing))


@dataclass(frozen=True)
class _Figures:
    """Come si scrivono le cifre: ``1 234.56``, o come le scrive la lingua."""

    group: str = " "
    decimal: str = "."

    def money(self, amount: Decimal, decimals: int = 2) -> str:
        return f"{amount:,.{decimals}f}".translate({ord(","): self.group, ord("."): self.decimal})

    def price(self, value: Decimal) -> str:
        """A unit price: two decimals, or the three or four its price list gives it.

        ``3.333`` printed «3.33» beside 10 pieces and 33.33 does not add up. A net
        price worked out of a VAT-included one has six decimals nobody agreed on:
        that one is still rounded to the cent.
        """
        decimals = -int(D(value).normalize().as_tuple().exponent)
        return self.money(D(value), decimals) if decimals in (3, 4) else self.money(q2(value))

    def quantity(self, value: Decimal) -> str:
        """``10`` for 10, 10.0 and 1E+1 alike; ``5.5`` stays ``5.5``.

        ``:g`` kept the zeros of a ``Decimal``: a quantity read from a warehouse
        with three decimals was printed «2.000», which in Italian is two thousand.
        """
        return f"{D(value).normalize():f}".replace(".", self.decimal)

    def rate(self, value: Decimal) -> str:
        return f"{self.quantity(value)}%"


def _figures(branding: PdfBranding | None, locale: str) -> _Figures:
    if branding is None or not branding.localized_numbers:
        return _Figures()
    return _Figures(*number_marks(locale))


def _resolve_locale(explicit: str | None, country: str | None) -> str:
    return normalize_locale(explicit) if explicit else locale_for_country(country or "IT")


_REF_KEY = {"invoice": "doc.ref.invoice", "ddt": "doc.ref.delivery_note",
            "order": "doc.ref.order", "contract": "doc.ref.contract"}

_TOP = 275.0          # mm: first baseline of a page
_BOTTOM = 32.0        # mm: below this a new page starts (room for the footer)


def _date(value) -> str:
    return f"{value:%d/%m/%Y}" if value else ""


def _payment_text(payment, t, amount: str = "") -> str:
    """«RiBa (MP12) · Scadenza 28/02/2027 · 189,22 EUR».

    The code stays beside the word: an accountant matches on "MP12", a person
    on «RiBa». Up to 0.12.1 the codes a till does not know came out «Altro».
    """
    code = payment.means.value
    parts = [f"{t(f'payment_means.{code}')} ({code})"]
    if payment.due_date:
        parts.append(f"{t('doc.due_date')} {_date(payment.due_date)}")
    if amount:
        parts.append(amount)
    account = getattr(payment, "account", None)
    if account is not None and account.iban:
        parts.append(f"IBAN {''.join(account.iban.split()).upper()}")
        if account.bic:
            parts.append(f"BIC {account.bic}")
    return " · ".join(parts)


def _payment_amounts(doc) -> list[Decimal]:
    """What each payment asks for, the figure the XML carries: its amount, or
    all that is due when it has none."""
    whole = doc.total_payable()
    return [q2(p.amount if p.amount is not None else whole) for p in doc.payments]


def _payment_texts(doc, t, figures: _Figures) -> list[str]:
    """One row per payment. The amount is written where the total does not say
    it already: on the instalments, and on a payment of only a part."""
    due, several = q2(doc.total_payable()), len(doc.payments) > 1
    return [_payment_text(p, t, f"{figures.money(amount)} {doc.currency}"
                          if amount != due or (several and p.amount is not None) else "")
            for p, amount in zip(doc.payments, _payment_amounts(doc), strict=True)]


def _reference_texts(refs, t) -> list[str]:
    """«Fattura N. 12 — 01/09/2026», «DDT N. 3 — 28/08/2026»."""
    out = []
    for ref in refs:
        label = t(_REF_KEY[ref.kind]) if ref.kind in _REF_KEY else ref.kind
        out.append(" ".join(p for p in (label, t("doc.number"), ref.doc_id,
                                        f"— {_date(ref.date)}" if ref.date else "") if p))
    return out


def _references(sheet: _Sheet, t, texts: list[str]) -> None:
    """The documents this one cites, in a row, none of them broken in two."""
    if not texts:
        return
    first, *others = texts
    for row in _packed([f"{t('doc.references')}: {first}", *others], sheet.body, 8.5,
                       sheet.right - sheet.left, between="; "):
        sheet.text(row, size=8.5)
    sheet.down(2)


def _issuer(doc) -> Party:
    """Who writes the document: the seller, or the buyer of a self-invoice. In
    whose language, seen from whose country, under whose name."""
    return doc.issuer() if hasattr(doc, "issuer") else doc.seller


def _party_rows(party, home: str | None = None, *, named_ids: bool = False) -> list[str]:
    """What identifies a party on paper: name, address, tax identifiers.

    The country is printed when the address is abroad from ``home`` (the
    issuer's country): a cross-border buyer without it is an address the
    courier cannot use. ``named_ids`` says which number is which for an Italian
    party, «P.IVA» and «C.F.», as every Italian document does.
    """
    rows = [party.display_name() if hasattr(party, "display_name") else party.name]
    address = getattr(party, "address", None)
    if address is not None:
        if getattr(address, "street", None):
            rows.append(address.street)
        town = " ".join(str(x) for x in (address.postcode, address.city) if x)
        if getattr(address, "province", None):
            town = f"{town} ({address.province})"
        if home and address.country and address.country != home:
            town = f"{town} — {address.country}"
        if town.strip():
            rows.append(town.strip())
    ids = []
    italian = named_ids and party.country_code == "IT"
    if party.vat_number:
        bare = party.normalized_vat() if hasattr(party, "normalized_vat") else party.vat_number
        ids.append(f"P.IVA IT{bare}" if italian else f"{party.country_code} {bare}")
    if getattr(party, "tax_code", None) and party.tax_code != party.vat_number:
        ids.append(f"C.F. {party.tax_code}" if italian else party.tax_code)
    if ids:
        rows.append(" · ".join(ids))
    return [r for r in rows if r]


def _wrap(text: str, font: str, size: float, width: float) -> list[str]:
    """The rows of ``text``, none wider than ``width``.

    ``simpleSplit`` breaks at spaces only: a long code or an address without
    them went on over the next column, or off the page. Such a word is broken
    after its last ``-``, ``/``, ``.`` or ``_`` that fits, or where the room ends.
    """
    from reportlab.lib.utils import simpleSplit
    from reportlab.pdfbase.pdfmetrics import stringWidth

    def fitting(row: str, start: int) -> int:
        """How many characters from ``start`` stay within ``width``, at least one.
        Doubling and then halving: measuring from the end of the word instead,
        one of 100,000 characters took minutes."""
        low, high = 1, 64
        while start + high < len(row) and stringWidth(row[start:start + high], font, size) <= width:
            low, high = high, high * 2
        high = min(high, len(row) - start)
        while low < high:
            middle = (low + high + 1) // 2
            if stringWidth(row[start:start + middle], font, size) <= width:
                low = middle
            else:
                high = middle - 1
        return low

    out: list[str] = []
    for row in simpleSplit(text, font, size, width) or [""]:
        start = 0
        while (end := start + fitting(row, start)) < len(row):
            cut = max(row.rfind(mark, start, end) + 1 for mark in "-/._")
            end = cut if cut > start else end
            out.append(row[start:end])
            start = end
        out.append(row[start:])
    return out


def _packed(items: Iterable[str], font: str, size: float, width: float,
            between: str = " · ") -> list[str]:
    """«a · b · c» on as many rows as it takes, never breaking an item that fits
    on one: «EAN» at the end of a row and its digits on the next are not a code."""
    from reportlab.pdfbase.pdfmetrics import stringWidth

    rows: list[str] = []
    for item in items:
        joined = f"{rows[-1]}{between}{item}" if rows else item
        if rows and stringWidth(joined, font, size) <= width:
            rows[-1] = joined
        else:
            rows += _wrap(item, font, size, width)
    return rows


def _one_line(text: str | None) -> str:
    return " ".join((text or "").split())


def _draw_watermark(pdf, text: str, font: str, width: float, height: float) -> None:
    """Light grey words along the diagonal, drawn before anything else.

    On a receipt, which is a strip, they repeat along the paper: once on the
    diagonal of a metre of roll they would be a vertical line.
    """
    if not text:
        return
    from reportlab.pdfbase.pdfmetrics import stringWidth

    ratio = 297 / 210
    times = max(1, round(height / (width * ratio)))
    block = height / times
    slope = min(block, width * ratio)
    size = min(0.22 * width, 0.72 * math.hypot(width, slope) / stringWidth(text, font, 1))
    for i in range(times):
        pdf.saveState()
        pdf.setFillGray(0.92)
        pdf.setFont(font, size)
        pdf.translate(width / 2, height - block * (i + 0.5))
        pdf.rotate(math.degrees(math.atan2(slope, width)))
        pdf.drawCentredString(0, -0.35 * size, text)
        pdf.restoreState()


class _Sheet:
    """A4 pages with a cursor: text that does not fit starts a new page.

    The table header is redrawn on every page it continues onto — a second page
    of numbers without column names is a page nobody can read. ``running`` is
    what the pages after the first say of the document they belong to, and
    ``pages`` how many they are; a document of one page carries neither.
    """

    def __init__(self, pdf, mm, fonts, branding: PdfBranding, *,
                 running: str = "", pages: int = 1):
        self.pdf, self.mm = pdf, mm
        self.body, self.bold = fonts
        self.branding = branding
        self.left, self.right = 18 * mm, 192 * mm
        self.y = _TOP * mm
        self.on_new_page: Callable[[], None] | None = None
        self.running, self.pages, self.page = running, pages, 1
        self.accent = _accent_rgb(branding.accent)
        self.accent_reads = (self.accent is not None
                             and _contrast_on_white(self.accent) >= _READABLE_CONTRAST)
        self._start_page()

    def _start_page(self) -> None:
        mm = self.mm
        _draw_watermark(self.pdf, _one_line(self.branding.watermark), self.bold, 210 * mm, 297 * mm)
        if self.pages > 1:
            self.pdf.setFont(self.body, 8)
            y = (_TOP + 9) * mm
            if self.page > 1:
                self.pdf.drawString(self.left, y, _wrap(self.running, self.body, 8, 155 * mm)[0])
            self.pdf.drawRightString(self.right, y, f"{self.page}/{self.pages}")

    def ensure(self, height_mm: float) -> None:
        # The tolerance is for the rounding of many small steps: a row that was
        # measured with the ones above it must not end up alone on a new page.
        if self.y - height_mm * self.mm < _BOTTOM * self.mm - 1e-6:
            _draw_footer(self.pdf, self.branding, self.left, self.mm, self.body)
            self.pdf.showPage()
            self.page += 1
            self._start_page()
            self.y = _TOP * self.mm
            if self.on_new_page is not None:
                self.on_new_page()

    def down(self, step_mm: float) -> None:
        self.y -= step_mm * self.mm

    def rule(self, x: float) -> None:
        """A line from ``x`` to the right margin, in the company's colour."""
        if self.accent is not None:
            self.pdf.setStrokeColorRGB(*self.accent)
        self.pdf.line(x, self.y, self.right, self.y)
        if self.accent is not None:
            self.pdf.setStrokeColorRGB(0, 0, 0)

    @contextmanager
    def accented(self, wanted: bool = True) -> Iterator[None]:
        """Text in the company's colour, when it can be read on white."""
        accent = self.accent if wanted and self.accent_reads else None
        if accent is not None:
            self.pdf.setFillColorRGB(*accent)
        yield
        if accent is not None:
            self.pdf.setFillColorRGB(0, 0, 0)

    def text(self, value: str, *, size: float = 9, bold: bool = False,
             x: float | None = None, width_mm: float | None = None,
             leading_mm: float = 4.2) -> None:
        """Wrapped text at the cursor; the cursor moves below it."""
        font = self.bold if bold else self.body
        x = self.left if x is None else x
        width = (width_mm * self.mm) if width_mm else (self.right - x)
        for row in _wrap(value, font, size, width):
            self.ensure(leading_mm)
            self.pdf.setFont(font, size)
            self.pdf.drawString(x, self.y, row)
            self.down(leading_mm)

    def labelled(self, label: str, value: str, *, size: float = 8.5) -> None:
        self.text(f"{label}: {value}", size=size)

    def finish(self) -> None:
        _draw_footer(self.pdf, self.branding, self.left, self.mm, self.body)
        self.pdf.showPage()


def _compose(draw: Callable[[_Sheet], None], *, branding: PdfBranding | None, logo,
             texts: Iterable[str], running: str, author: str) -> bytes:
    """The document as bytes: ``draw`` puts it on the sheet.

    A document of more than one page is drawn twice, because each page says
    «2/3» and the 3 is known only at the end. ``running`` is its name there and
    in the title of the PDF, which a viewer shows as the name of the window.
    """
    canvas, mm = _reportlab()
    if branding is None:
        branding = PdfBranding(logo=logo)
    elif logo is not None:
        branding = replace(branding, logo=logo)
    custom_font = _resolve_font([*texts, running, author, *branding.footer_lines,
                                 _one_line(branding.watermark), _one_line(branding.notice)],
                                branding)
    fonts = (custom_font or "Helvetica", custom_font or "Helvetica-Bold")
    pages = 1
    while True:
        buffer = io.BytesIO()
        pdf = canvas.Canvas(buffer, pagesize=(210 * mm, 297 * mm))
        pdf.setTitle(running)
        pdf.setAuthor(author)
        pdf.setCreator("einvoice")
        sheet = _Sheet(pdf, mm, fonts, branding, running=f"{running} · {author}", pages=pages)
        draw(sheet)
        sheet.finish()
        _save(pdf)
        if sheet.page == pages:
            return buffer.getvalue()
        pages = sheet.page


def _heading(sheet: _Sheet, title: str, meta: list[str], subtitle: str | None = None) -> None:
    """Logo, title on the left, number/date/validity on the right, the notice below."""
    mm = sheet.mm
    logo_height = _draw_logo(sheet.pdf, _logo_reader(sheet.branding), sheet.branding,
                             sheet.left, sheet.y, mm)
    if logo_height:
        sheet.down(logo_height / mm + 6)
    sheet.pdf.setFont(sheet.bold, _size_beside(sheet, title, sheet.bold, 16, meta[:1]))
    with sheet.accented():
        sheet.pdf.drawString(sheet.left, sheet.y, title)
    top = sheet.y
    sheet.pdf.setFont(sheet.body, 10)
    for row in meta:
        sheet.pdf.drawRightString(sheet.right, sheet.y, row)
        sheet.down(5)
    if subtitle:
        sheet.pdf.setFont(sheet.body, _size_beside(sheet, subtitle, sheet.body, 8, meta[1:2]))
        sheet.pdf.drawString(sheet.left, top - 5 * mm, subtitle)
    sheet.y = min(sheet.y, top - 5 * mm) - 6 * mm
    notice = _one_line(sheet.branding.notice)
    if notice:
        frame = sheet.y + 6 * mm
        bottom = _draw_notice(sheet.pdf, notice, sheet.body, 8.5, sheet.left, frame,
                              sheet.right - sheet.left, mm)
        sheet.y = bottom - 7 * mm


def _size_beside(sheet: _Sheet, text: str, font: str, size: float, beside: list[str]) -> float:
    """The size at which ``text`` leaves room, on its row, to the one on the right."""
    from reportlab.pdfbase.pdfmetrics import stringWidth

    taken = max((stringWidth(row, sheet.body, 10) + 4 * sheet.mm for row in beside), default=0)
    wide = stringWidth(text, font, size)
    return min(size, size * max(sheet.right - sheet.left - taken, 1) / wide) if wide else size


def _draw_notice(pdf, notice: str, font: str, size: float, x: float, top: float,
                 width: float, mm: float) -> float:
    """The notice in its thin frame, from ``top`` down; returns where it ends."""
    rows = _wrap(notice, font, size, width - 5 * mm)
    bottom = top - _notice_height(len(rows), size)
    pdf.saveState()
    pdf.setLineWidth(0.5)
    pdf.rect(x, bottom, width, top - bottom, stroke=1, fill=0)
    pdf.restoreState()
    pdf.setFont(font, size)
    for i, row in enumerate(rows):
        pdf.drawString(x + 2.5 * mm, top - size * (1.35 + 1.3 * i), row)
    return bottom


def _notice_height(rows: int, size: float) -> float:
    return size * (1.3 * rows + 0.75)


def _info_rows(info: Sequence[tuple[str, str]]) -> list[tuple[str, str]]:
    """The rows of the caller that have something to say."""
    out = []
    for item in info:
        if isinstance(item, str) or not isinstance(item, Iterable) or len(pair := tuple(item)) != 2:
            raise ValidationError("Le righe in più del documento (info) sono coppie "
                                  f"(etichetta, valore): {item!r} non lo è")
        label, value = (_one_line(str(part)) if part is not None else "" for part in pair)
        if value:
            out.append((label, value))
    return out


#: Where the rows of ``info`` stand: on the right of the parties, whose names
#: then have this much less room.
_INFO_LEFT = 104.0
_PARTY_WIDTH = 98.0


def _parties(sheet: _Sheet, blocks: list[tuple[str, list[str]]],
             info: list[tuple[str, str]]) -> None:
    beside = _info_column(sheet, info) if info else None
    page = sheet.page
    for label, rows in blocks:
        sheet.ensure(4.5 + 4.2 * len(rows))
        sheet.text(label, size=9, bold=True, leading_mm=4.5)
        for row in rows:
            sheet.text(row, size=9, width_mm=None if beside is None else _PARTY_WIDTH)
        sheet.down(3)
    if beside is not None and sheet.page == page:
        sheet.y = min(sheet.y, beside)
    elif info and beside is None:
        for label, value in info:
            sheet.text(f"{label}: {value}" if label else value, size=8.5)
        sheet.down(3)


def _info_column(sheet: _Sheet, info: list[tuple[str, str]]) -> float | None:
    """Label and value in two columns on the right half; the cursor stays put.

    Returns where the column ends, or ``None`` when the page has no room for it:
    then the rows go under the parties, at full width.
    """
    from reportlab.pdfbase.pdfmetrics import stringWidth

    mm, size, step = sheet.mm, 8.5, 4.2 * sheet.mm
    x = sheet.left + _INFO_LEFT * mm
    room = sheet.right - x
    labels = min(max(stringWidth(label, sheet.bold, size) for label, _ in info), 0.45 * room)
    gap = 3 * mm if labels else 0
    rows = [(_wrap(label, sheet.bold, size, max(labels, size)),
             _wrap(value, sheet.body, size, room - labels - gap)) for label, value in info]
    heights = [max(len(label), len(value)) * step + 0.6 * mm for label, value in rows]
    if sum(heights) > sheet.y - _BOTTOM * mm:
        return None
    y = sheet.y
    for (label, value), height in zip(rows, heights, strict=True):
        for font, column, words in ((sheet.bold, x, label), (sheet.body, x + labels + gap, value)):
            sheet.pdf.setFont(font, size)
            for i, row in enumerate(words):
                sheet.pdf.drawString(column, y - i * step, row)
        y -= height
    return y - 3 * mm


@dataclass
class _Row:
    """One line of a document, as the table draws it."""

    description: str
    #: The cells on the right of the description, right-aligned.
    cells: list[str]
    #: What the code column of a delivery note shows.
    code: str = ""
    #: The codes of the article, small under the description.
    codes: list[str] = field(default_factory=list)
    #: Under the line: discounts and surcharges, with their amounts.
    adjustments: list[tuple[str, str]] = field(default_factory=list)
    #: The delivery note it comes from: printed above the first of its lines.
    note: str = ""


_Column = tuple[str, int, str]
_COLUMNS_PRICED: tuple[_Column, ...] = (
    ("doc.description", 0, "l"), ("doc.quantity", 104, "r"), ("doc.unit_price", 128, "r"),
    ("doc.vat", 144, "r"), ("doc.line_total", 174, "r"))
_COLUMNS_DDT: tuple[_Column, ...] = (
    ("doc.code", 0, "l"), ("doc.description", 26, "l"), ("doc.unit", 140, "r"),
    ("doc.quantity", 174, "r"))
_COLUMNS_DDT_PRICED: tuple[_Column, ...] = (
    ("doc.code", 0, "l"), ("doc.description", 22, "l"), ("doc.unit", 96, "r"),
    ("doc.quantity", 110, "r"), ("doc.unit_price", 132, "r"), ("doc.vat", 146, "r"),
    ("doc.line_total", 174, "r"))


def _table(sheet: _Sheet, t, columns: Sequence[_Column], rows: list[_Row],
           description_width_mm: float, closing_mm: float) -> None:
    """The lines. One line stays on one page, with its codes and its discounts:
    a «— Sconto 5%» alone at the top of a page says nothing. The last one stays
    with what closes the document (``closing_mm``: the totals, the signatures),
    for the same reason: a page with a signature and no goods proves nothing."""
    mm, pdf = sheet.mm, sheet.pdf
    at = next(i for i, (key, _, _) in enumerate(columns) if key == "doc.description")
    description_x = sheet.left + columns[at][1] * mm
    room = description_width_mm * mm

    def header() -> None:
        pdf.setFont(sheet.bold, 8)
        for key, offset, align in columns:
            x = sheet.left + offset * mm
            (pdf.drawString if align == "l" else pdf.drawRightString)(x, sheet.y, t(key))
        sheet.down(2)
        sheet.rule(sheet.left)
        sheet.down(5)

    note = again = ""

    def note_heading() -> None:
        pdf.setFont(sheet.bold, 7.5)
        pdf.drawString(description_x, sheet.y, _wrap(note, sheet.bold, 7.5, room)[0])
        sheet.down(5.2)

    def new_page() -> None:
        header()
        if again:
            note_heading()

    sheet.ensure(12)
    header()
    sheet.on_new_page = new_page
    for row in rows:
        closing = closing_mm if row is rows[-1] else 0
        begins = bool(row.note) and row.note != note
        # A page that starts halfway through a delivery note says which one.
        again = "" if row.note != note else note
        if note and row.note != note:
            # Also before a line of no delivery note at all (the carriage of the
            # month): under the last heading it would read as part of that one.
            sheet.down(1.4)
        note = row.note
        names = [(text, 8.0) for text in _wrap(row.description, sheet.body, 8, room)]
        names += [(text, 7.0) for text in _packed(row.codes, sheet.body, 7, room)]
        code = _wrap(row.code, sheet.body, 8, (columns[at][1] - 2) * mm) if row.code else []
        names += [("", 8.0)] * (len(code) - len(names))
        code += [""] * (len(names) - len(code))
        # From one row to the next: closer when the next is in small, wider
        # after the last one, that ends the line of the document — and wider
        # still where the codes made it a block of its own.
        steps = [3.6 if size < 8 else 4.2 for _, size in names[1:]] + [4.6]
        adjustments = [(text, amount if i == 0 else "")
                       for label, amount in row.adjustments
                       for i, text in enumerate(_wrap(label, sheet.body, 8, room))]
        after = 1.2 if row.codes else 0.0
        height = sum(steps) + 4.6 * len(adjustments) + (5.2 if begins else 0)
        if height + after + closing < _TOP - _BOTTOM - 13:
            sheet.ensure(height + (after + closing if closing else 0))
        if begins:
            note_heading()
        again = note
        for i, ((text, size), piece, step) in enumerate(zip(names, code, steps, strict=True)):
            sheet.ensure(step)  # only a text longer than a page needs it here
            pdf.setFont(sheet.body, 8)
            if piece:
                pdf.drawString(sheet.left, sheet.y, piece)
            if i == 0:
                _cells(sheet, columns, at, room, row.cells)
            if size < 8:
                pdf.setFont(sheet.body, size)
                pdf.setFillGray(0.35)
            pdf.drawString(description_x, sheet.y, text)
            if size < 8:
                pdf.setFillGray(0)
            sheet.down(step)
        for text, amount in adjustments:
            sheet.ensure(4.6)
            pdf.setFont(sheet.body, 8)
            pdf.drawString(description_x, sheet.y, text)
            pdf.drawRightString(sheet.left + columns[-1][1] * mm, sheet.y, amount)
            sheet.down(4.6)
        sheet.down(after)
    sheet.on_new_page = None


def _cells(sheet: _Sheet, columns: Sequence[_Column], at: int, room: float,
           cells: list[str]) -> None:
    """The figures of a line. One too long for its column is drawn smaller: over
    the description, neither of the two could be read."""
    from reportlab.pdfbase.pdfmetrics import stringWidth

    mm = sheet.mm
    taken = columns[at][1] * mm + room
    for (_, offset, _align), cell in zip(columns[at + 1:], cells, strict=True):
        wide = stringWidth(cell, sheet.body, 8)
        size = min(8.0, 8.0 * (offset * mm - taken - 1.5 * mm) / wide) if wide else 8.0
        sheet.pdf.setFont(sheet.body, size)
        sheet.pdf.drawRightString(sheet.left + offset * mm, sheet.y, cell)
        taken = offset * mm
    sheet.pdf.setFont(sheet.body, 8)


def _totals(sheet: _Sheet, t, doc, currency: str, figures: _Figures) -> None:
    from reportlab.pdfbase.pdfmetrics import stringWidth

    mm = sheet.mm
    stamp = D(doc.stamp_duty) if doc.stamp_duty else None
    withheld = doc.withholding_total() if doc.withholdings else None
    rows = [(t("doc.surcharge" if ac.is_charge else "doc.discount")
             + (f" — {ac.reason}" if ac.reason else ""), figures.money(q2(ac.signed)), False)
            for ac in doc.allowances_charges]
    rows += [(t("doc.taxable"), figures.money(doc.taxable_total()), False),
             (t("doc.vat"), figures.money(doc.tax_total()), False)]
    rows.append((t("doc.total"), f"{figures.money(q2(doc.total_document()))} {currency}", True))
    if withheld:
        rows.append((t("doc.withholding"), figures.money(-withheld), False))
        rows.append((t("doc.amount_due"), f"{figures.money(q2(doc.total_payable()))} {currency}", True))

    def style(strong: bool) -> tuple[str, float]:
        return (sheet.bold, 11) if strong else (sheet.body, 9)

    # The labels give way to the figures: a total above the million, with its
    # currency, was printed over the word «TOTALE».
    widest = max(stringWidth(amount, *style(strong)) for _, amount, strong in rows)
    label_x = min(sheet.left + 144 * mm, sheet.right - widest - 3 * mm)
    wrapped = [(_wrap(label, *style(strong), label_x - sheet.left), amount, strong)
               for label, amount, strong in rows]
    sheet.ensure(8 + 5.5 * len(rows) + 4.2 * sum(len(label) - 1 for label, _, _ in wrapped))
    sheet.down(1)
    sheet.rule(sheet.left + 110 * mm)
    sheet.down(6)
    for (*above, last), amount, strong in wrapped:
        sheet.pdf.setFont(*style(strong))
        for text in above:
            sheet.pdf.drawRightString(label_x, sheet.y, text)
            sheet.down(4.2)
        with sheet.accented(strong):
            sheet.pdf.drawRightString(label_x, sheet.y, last)
            sheet.pdf.drawRightString(sheet.right, sheet.y, amount)
        sheet.down(6 if strong else 5)
    sheet.down(4)
    if stamp:
        # Under the totals, not among them: the issuer pays the bollo, and a
        # row between the VAT and the total read as part of what is due (up to
        # 0.12.0 it was, in the total too). A recharged bollo is a line above.
        sheet.labelled(t("doc.stamp_duty_virtual"), f"{figures.money(q2(stamp))} {currency}")
        sheet.down(2)


def _codes(codes: Iterable[ArticleCode], t) -> list[str]:
    """«Codice DEM-FR-001», «PRODUTTORE DEMO-85020», «EAN 0000000000017».

    The type is printed as the document carries it; only ``INTERNO``, that is
    the seller's own, is called «Codice» in the language of the document.
    """
    return [f"{t('doc.code') if code.kind.upper() == 'INTERNO' else code.kind} {code.value}"
            for code in codes]


def _amount_before_discounts(line) -> Decimal:
    # With a discount the line shows quantity × price and the discount row
    # below it, so the column adds up to the taxable amount; showing the
    # net total above a "−24.00" read as a second deduction.
    return q2(line.unit_price * line.quantity) if line.discounts else line.total


def _adjustments(line, t, figures: _Figures) -> list[tuple[str, str]]:
    """One row per discount or surcharge.

    Without it a reader sees 12 × 38.00 next to 432.00 and has no way to tell a
    discount from an arithmetic error. The percentage is the one the line bears
    out, and is not repeated when the reason already says one («50%+10%»).
    """
    out = []
    for d, percent in zip(line.discounts, line.discount_percentages(), strict=True):
        words = [t("doc.surcharge" if d.is_charge else "doc.discount")]
        if percent is not None and "%" not in (d.reason or ""):
            words.append(figures.rate(percent))
        if d.reason:
            words.append(d.reason)
        out.append((f"— {' '.join(words)}", figures.money(q2(d.signed))))
    return out


def _priced_rows(doc, t, figures: _Figures) -> list[_Row]:
    rows: list[_Row] = []
    notes = _notes_of_lines(getattr(doc, "references", []), len(doc.lines), t)
    for line, note in zip(doc.lines, notes, strict=True):
        quantity = " ".join(x for x in (figures.quantity(line.quantity), line.unit_of_measure) if x)
        rows.append(_Row(
            line.description,
            [quantity, figures.price(line.unit_price), figures.rate(line.vat_rate),
             figures.money(_amount_before_discounts(line))],
            codes=_codes(line.all_article_codes(), t),
            adjustments=_adjustments(line, t, figures), note=note))
    return rows


def _notes_of_lines(references, count: int, t) -> list[str]:
    """For each line, the delivery note it comes from: what a customer checks a
    deferred invoice against. Known only when the reference says its lines."""
    out = [""] * count
    for ref in references:
        for number in (ref.line_numbers if ref.kind == "ddt" else ()):
            if 1 <= number <= count:
                text = _reference_texts([ref], t)[0]
                out[number - 1] = f"{out[number - 1]}; {text}" if out[number - 1] else text
    return out


def _line_texts(lines, t) -> list[str]:
    """What the lines of a document will write — asked of the font first."""
    out = []
    for line in lines:
        out += [line.description, line.unit_of_measure or "", *_codes(line.all_article_codes(), t),
                *(d.reason or "" for d in line.discounts)]
    return out


def _priced_texts(t, doc, extra: list[str]) -> list[str]:
    """Every string a priced document will draw — asked of the font first."""
    return [
        *(t(k) for k in _PDF_LABEL_KEYS),
        *(row for party in (doc.seller, doc.buyer)
          for row in _party_rows(party, _issuer(doc).country_code)),
        *_line_texts(doc.lines, t),
        *(ac.reason or "" for ac in doc.allowances_charges),
        doc.number, getattr(doc, "causale", None) or "", getattr(doc, "notes", None) or "",
        doc.currency, *extra,
    ]


def _priced_pdf(doc, *, title: str, meta: list[str], closing: list[str], acceptance: bool,
                branding, logo, locale, info: Sequence[tuple[str, str]],
                subtitle: str | None = None) -> bytes:
    lang = _resolve_locale(locale, doc.seller.country_code)
    figures = _figures(branding, lang)

    def t(key: str, **params: object) -> str:
        return translate(key, lang, **params)

    references = _reference_texts(getattr(doc, "references", []), t)
    beside = _info_rows(info)
    home = _issuer(doc).country_code
    if branding is not None and _checked_layout(branding.layout) == "modern":
        from ._pdf_modern import priced_pdf

        return priced_pdf(doc, title=title, about=subtitle, meta=meta, info=beside,
                          references=references, closing=closing, acceptance=acceptance,
                          branding=branding, logo=logo, t=t, figures=figures)
    payments = _payment_texts(doc, t, figures)

    def draw(sheet: _Sheet) -> None:
        _heading(sheet, title, meta, subtitle)
        _parties(sheet, [(t("doc.seller"), _party_rows(doc.seller, home)),
                         (t("doc.buyer"), _party_rows(doc.buyer, home))], beside)
        _references(sheet, t, references)
        closing_rows = len(doc.allowances_charges) + (5 if doc.withholdings else 3)
        _table(sheet, t, _COLUMNS_PRICED, _priced_rows(doc, t, figures), description_width_mm=84,
               closing_mm=8 + 5.5 * closing_rows)
        _totals(sheet, t, doc, doc.currency, figures)
        for payment in payments:
            sheet.labelled(t("doc.payment"), payment)
        causale = getattr(doc, "causale", None)
        if causale:
            sheet.labelled(t("doc.notes"), causale)
        notes = getattr(doc, "notes", None)
        if notes:
            # Terms and conditions of an offer: a paragraph, not a «Causale».
            sheet.down(2)
            sheet.text(notes, size=8.5)
        if acceptance:
            sheet.ensure(22)
            sheet.down(10)
            sheet.text(t("doc.acceptance"), size=9)
            sheet.down(6)
            sheet.pdf.line(sheet.left, sheet.y, sheet.left + 80 * sheet.mm, sheet.y)
            sheet.down(4)
        for row in closing:
            sheet.down(2)
            sheet.text(row, size=8.5, bold=True)

    return _compose(draw, branding=branding, logo=logo, running=" · ".join([f"{title} {meta[0]}", *meta[1:2]]),
                    author=_party_rows(_issuer(doc))[0],
                    texts=_priced_texts(t, doc, [title, subtitle or "", *meta, *closing,
                                                 *references, *payments,
                                                 *(part for row in beside for part in row)]))


#: The title of the types that are not simply «FATTURA» (``doc.kind.*``).
_TITLE_OF_TYPE = {
    "TD02": "advance_invoice", "TD03": "advance_invoice", "TD06": "fee_note",
    "TD16": "invoice_integration", "TD18": "invoice_integration",
    "TD20": "self_invoice", "TD21": "self_invoice",
    "TD22": "vat_warehouse_release", "TD23": "vat_warehouse_release",
    "TD24": "deferred_invoice", "TD25": "deferred_invoice",
    "TD28": "san_marino_purchase", "TD29": "invoicing_notice",
}
#: The types whose title says less than the type does: one more line under it.
_TYPES_WITH_ABOUT = frozenset({"TD16", "TD17", "TD18", "TD19", "TD20", "TD21", "TD23", "TD26",
                               "TD27", "TD29"})


def _invoice_title(invoice: Invoice) -> tuple[str, str | None]:
    """The keys of the title and of the line under it, by ``TipoDocumento``.

    TD17 and TD19 are one of two documents, which the type alone does not tell
    apart: the buyer completes the invoice of a supplier established in the EU,
    and writes the whole invoice itself for one outside (Agenzia delle Entrate,
    guida alla compilazione delle fatture elettroniche e dell'esterometro).
    """
    kind = invoice.document_type
    about = f"doc.about.{kind.value}" if kind.value in _TYPES_WITH_ABOUT else None
    if kind.is_credit_note:
        return "doc.kind.credit_note", None
    if kind.is_debit_note:
        return "doc.kind.debit_note", None
    if kind.is_simplified:
        return "doc.kind.simplified_invoice", None
    if kind.value in ("TD17", "TD19"):
        from .countries import EU_COUNTRIES

        return ("doc.kind.invoice_integration" if invoice.seller.country_code in EU_COUNTRIES
                else "doc.kind.self_invoice"), about
    title = _TITLE_OF_TYPE.get(kind.value)
    return f"doc.kind.{title}" if title else "doc.invoice", about


def invoice_pdf(invoice: Invoice, *, branding: PdfBranding | None = None,
                logo: str | bytes | os.PathLike | None = None,
                locale: str | None = None, info: Sequence[tuple[str, str]] = ()) -> bytes:
    """La fattura — o la nota di credito, o di debito — come PDF A4.

    Non è il documento fiscale — quello è l'XML — ed è la copia leggibile che
    gli sta accanto. I numeri vengono da :meth:`~einvoice.Invoice.vat_summary`,
    gli stessi che finiscono nell'XML: ricalcolarli qui avrebbe prodotto un PDF
    che dice una cifra e un XML che ne dice un'altra sulla stessa vendita.

    The title follows the document type, from «FATTURA DIFFERITA» (TD24, TD25) to
    «AUTOFATTURA»: a credit note used to come out headed «FATTURA», which is the
    one word it must not carry. The language is that of who issues the document,
    unless ``locale`` says otherwise: the self-invoice for an American supplier
    is written in Italian by the Italian who bought.

    ``info`` porta le righe che solo chi emette conosce, come coppie (etichetta,
    valore): il veicolo, l'agente, l'ordine del cliente. Stanno accanto alle
    parti; una riga senza valore non si stampa. Sotto la descrizione di ogni
    riga escono i codici dell'articolo, e sopra le righe di una fattura
    differita il DDT da cui vengono.
    """
    lang = _resolve_locale(locale, invoice.issuer().country_code)
    title, about = _invoice_title(invoice)
    meta = [f'{translate("doc.number", lang)} {invoice.number}',
            f'{translate("doc.date", lang)}: {_date(invoice.date)}']
    return _priced_pdf(invoice, title=translate(title, lang), meta=meta, closing=[],
                       acceptance=False, branding=branding, logo=logo, locale=lang, info=info,
                       subtitle=translate(about, lang) if about else None)


def quote_pdf(quote, *, branding: PdfBranding | None = None,
              logo: str | bytes | os.PathLike | None = None,
              locale: str | None = None, info: Sequence[tuple[str, str]] = ()) -> bytes:
    """Il preventivo: le stesse righe e gli stessi totali della fattura che
    diventerà, la validità, e lo spazio per l'accettazione."""
    lang = _resolve_locale(locale, quote.seller.country_code)
    meta = [f'{translate("doc.number", lang)} {quote.number}',
            f'{translate("doc.date", lang)}: {_date(quote.date)}']
    if quote.valid_until:
        meta.append(f'{translate("doc.valid_until", lang)}: {_date(quote.valid_until)}')
    return _priced_pdf(quote, title=translate("doc.kind.quote", lang), meta=meta,
                       closing=[], acceptance=True, branding=branding, logo=logo, locale=lang,
                       info=info)


def proforma_pdf(proforma, *, branding: PdfBranding | None = None,
                 logo: str | bytes | os.PathLike | None = None,
                 locale: str | None = None, info: Sequence[tuple[str, str]] = ()) -> bytes:
    """La pro forma, con la dichiarazione che non è una fattura — scritta sul
    documento, non affidata a chi lo consegna."""
    lang = _resolve_locale(locale, proforma.seller.country_code)
    meta = [f'{translate("doc.number", lang)} {proforma.number}',
            f'{translate("doc.date", lang)}: {_date(proforma.date)}']
    return _priced_pdf(proforma, title=translate("doc.kind.proforma", lang), meta=meta,
                       closing=[translate("doc.proforma_disclaimer", lang)],
                       acceptance=False, branding=branding, logo=logo, locale=lang, info=info)


def _travel(transport, t, figures: _Figures) -> list[tuple[str, str]]:
    """How the goods travel, as label and value; the vehicle has no label."""
    reason = t(f"transport_reason.{transport.reason.value}")
    if transport.reason_text:
        reason = (transport.reason_text if transport.reason.value == "other"
                  else f"{reason} — {transport.reason_text}")
    travel = [(t("doc.transport_reason"), reason),
              (t("doc.transport_by"), t(f"transport_by.{transport.by.value}"))]
    if transport.freight is not None:
        travel.append((t("doc.freight"), t(f"freight.{transport.freight.value}")))
    if transport.start is not None:
        travel.append((t("doc.transport_start"), f"{transport.start:%d/%m/%Y %H:%M}"))
    if transport.packages is not None:
        travel.append((t("doc.packages"), str(transport.packages)))
    if transport.goods_appearance:
        travel.append((t("doc.goods_appearance"), transport.goods_appearance))
    unit = transport.weight_unit or ""
    for key, weight in (("doc.gross_weight", transport.gross_weight),
                        ("doc.net_weight", transport.net_weight)):
        if weight is not None:
            travel.append((t(key), f"{figures.quantity(weight)} {unit}".strip()))
    if transport.means:
        travel.append(("", transport.means))
    if transport.incoterm:
        travel.append(("Incoterms", transport.incoterm))
    return travel


def _transport_parties(transport, t, home: str | None, *,
                       named_ids: bool = False) -> list[tuple[str, list[str]]]:
    """Where the goods go when it is not the buyer's address, and who carries them."""
    blocks = []
    if transport.delivery_address is not None:
        a = transport.delivery_address
        rows = [a.street, " ".join(x for x in (a.postcode, a.city) if x)
                + (f" ({a.province})" if a.province else "")]
        blocks.append((t("doc.destination"), [r for r in rows if r]))
    if transport.carrier is not None:
        carrier = transport.carrier
        blocks.append((t("doc.carrier"), _party_rows(carrier, home, named_ids=named_ids) + (
            [carrier.license_number] if carrier.license_number else [])))
    return blocks


def delivery_note_pdf(note, *, branding: PdfBranding | None = None,
                      logo: str | bytes | os.PathLike | None = None,
                      locale: str | None = None, info: Sequence[tuple[str, str]] = ()) -> bytes:
    """Il DDT: chi, cosa, quanto, come viaggia — e le firme.

    The layout every Italian delivery note has, because it answers the
    questions a driver stopped at a check and a warehouse receiving the goods
    both ask: sender and recipient, destination, reason, who carries it,
    packages, weight, appearance, when the transport started. Prices appear
    only on a *DDT valorizzato*, where every line has one. ``info``: see
    :func:`invoice_pdf`.
    """
    lang = _resolve_locale(locale, note.seller.country_code)
    figures = _figures(branding, lang)

    def t(key: str, **params: object) -> str:
        return translate(key, lang, **params)

    travel = _travel(note.transport, t, figures)
    home = note.seller.country_code
    modern = branding is not None and _checked_layout(branding.layout) == "modern"
    blocks = [(t("doc.seller"), _party_rows(note.seller, home, named_ids=modern)),
              (t("doc.buyer"), _party_rows(note.buyer, home, named_ids=modern)),
              *_transport_parties(note.transport, t, home, named_ids=modern)]

    priced = bool(note.lines) and all(ln.priced for ln in note.lines)
    table_rows = []
    for ln in note.lines:
        codes = ln.all_article_codes()
        cells = [ln.unit_of_measure or "", figures.quantity(ln.quantity)]
        if priced:
            cells += [figures.price(ln.unit_price), figures.rate(ln.vat_rate),
                      figures.money(_amount_before_discounts(ln))]
        table_rows.append(_Row(ln.description, cells, code=codes[0].value if codes else "",
                               codes=_codes(codes[1:], t),
                               adjustments=_adjustments(ln, t, figures) if priced else []))
    references = _reference_texts(note.references, t)
    signatures = [t("doc.signature_driver"), t("doc.signature_carrier"),
                  t("doc.signature_recipient")]
    title = t("doc.kind.delivery_note")
    meta = [f'{t("doc.number")} {note.number}', f'{t("doc.date")}: {_date(note.date)}']
    legal = "D.P.R. 472/1996" if note.seller.country_code == "IT" else None
    beside = _info_rows(info)
    if branding is not None and modern:
        from ._pdf_modern import delivery_pdf

        return delivery_pdf(note, title=title, about=legal, meta=meta, parties=blocks,
                            travel=travel, info=beside, references=references, rows=table_rows,
                            priced=priced, signatures=signatures, branding=branding, logo=logo,
                            t=t, figures=figures)

    def draw(sheet: _Sheet) -> None:
        _heading(sheet, title, meta, subtitle=legal)
        _parties(sheet, blocks, beside)
        for label, value in travel:
            sheet.text(f"{label}: {value}" if label else value, size=8.5)
        sheet.down(2)
        _references(sheet, t, references)
        # The description stops short of the unit: with 72 and 110 mm, as it had
        # up to 0.12.1, a long one was printed over it.
        _table(sheet, t, _COLUMNS_DDT_PRICED if priced else _COLUMNS_DDT, table_rows,
               description_width_mm=62 if priced else 100, closing_mm=14)
        sheet.down(4)
        if note.notes:
            sheet.labelled(t("doc.notes"), note.notes)

        mm = sheet.mm
        # The block takes 17 mm, 7 of them from the blank above the footer (which
        # starts at 14 mm): asking for 24 left the goods on one page and the
        # signatures alone on the next.
        sheet.ensure(10)
        sheet.down(12)
        third = (sheet.right - sheet.left) / 3
        for i, label in enumerate(signatures):
            x = sheet.left + i * third
            sheet.pdf.line(x, sheet.y, x + third - 8 * mm, sheet.y)
            sheet.pdf.setFont(sheet.body, 7.5)
            sheet.pdf.drawString(x, sheet.y - 4 * mm, label)
        sheet.down(8)

    texts = [title, *meta, *(t(k) for k in _PDF_LABEL_KEYS), *references, *signatures,
             *(part for row in (*travel, *beside) for part in row),
             *(r for _, rows in blocks for r in rows), *_line_texts(note.lines, t),
             note.notes or ""]
    return _compose(draw, branding=branding, logo=logo, texts=texts,
                    running=" · ".join([f"{title} {meta[0]}", meta[1]]),
                    author=_party_rows(note.seller)[0])


def document_pdf(document, *, branding: PdfBranding | None = None,
                 logo: str | bytes | os.PathLike | None = None,
                 locale: str | None = None, info: Sequence[tuple[str, str]] = ()) -> bytes:
    """Any A4 document as a PDF (invoice, credit note, quote, pro forma, delivery
    note): one call for a host that stores them side by side and prints whichever
    the operator opens. ``info``: see :func:`invoice_pdf`. A receipt has its own
    paper: :func:`receipt_pdf`."""
    from .documents import DeliveryNote, ProForma, Quote
    from .models import Invoice as _Invoice
    from .receipt import CommercialDocument

    if isinstance(document, _Invoice):
        return invoice_pdf(document, branding=branding, logo=logo, locale=locale, info=info)
    if isinstance(document, Quote):
        return quote_pdf(document, branding=branding, logo=logo, locale=locale, info=info)
    if isinstance(document, ProForma):
        return proforma_pdf(document, branding=branding, logo=logo, locale=locale, info=info)
    if isinstance(document, DeliveryNote):
        return delivery_note_pdf(document, branding=branding, logo=logo, locale=locale, info=info)
    if isinstance(document, CommercialDocument):
        raise _NotAnA4Document("Uno scontrino si stampa sulla sua carta: usare receipt_pdf(doc)")
    raise _NotAnA4Document(f"document_pdf stampa Invoice, Quote, ProForma, DeliveryNote: "
                           f"ricevuto {type(document).__name__}")


class _NotAnA4Document(ValidationError, TypeError):
    """Resta un ``TypeError``: chi lo intercettava lo intercetta ancora."""


def receipt_pdf(doc: CommercialDocument, *, branding: PdfBranding | None = None,
                logo: str | bytes | os.PathLike | None = None,
                locale: str | None = None, width_mm: float = 80.0,
                columns: int = 42) -> bytes:
    """Lo scontrino come PDF, sulla stessa carta della termica.

    La pagina è **alta quanto serve** e larga come il rotolo: un A4 con dieci
    centimetri di testo in alto e il resto bianco non è la stessa cosa, né da
    guardare né da ristampare.

    Il testo è quello di :func:`~einvoice.receipt.receipt_lines`, riga per riga:
    così l'anteprima a schermo, la stampa sulla termica e questo PDF dicono le
    stesse identiche parole. Comporre un secondo layout qui sarebbe stato il
    modo più veloce per farli divergere. Di :class:`PdfBranding` usa il logo, il
    font, la filigrana e l'avviso, che sono fuori da quel testo.
    """
    from .receipt import receipt_lines

    canvas, mm = _reportlab()
    if branding is None:
        branding = PdfBranding(logo=logo)
    elif logo is not None:
        # `replace`, and not the fields one by one: written that way the copy
        # had forgotten the font, and a Greek receipt with a logo did not print.
        branding = replace(branding, logo=logo)
    _accent_rgb(branding.accent)

    lang = normalize_locale(locale) if locale else doc.resolved_locale()
    lines = receipt_lines(doc, columns, lang)
    watermark, notice = _one_line(branding.watermark), _one_line(branding.notice)

    custom_font = _resolve_font([*lines, watermark, notice], branding)
    font, size = custom_font or "Courier", 8.5
    leading = size * 1.25
    margin = 4 * mm
    reader = _logo_reader(branding)
    logo_space = 0.0
    if reader is not None:
        try:
            width_px, height_px = reader.getSize()
        except Exception:
            reader, width_px, height_px = None, 0, 0
        if reader is not None:
            logo_width = min(branding.logo_width_mm, width_mm - 8) * mm
            logo_space = (logo_width * (height_px / width_px) if width_px else 0) + 3 * mm

    framed = width_mm * mm - 2 * margin
    notice_font = custom_font or "Helvetica"
    notice_space = (_notice_height(len(_wrap(notice, notice_font, 7, framed - 5 * mm)), 7) + 2 * mm
                    if notice else 0.0)
    height = margin * 2 + logo_space + notice_space + leading * (len(lines) + 1)
    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=(width_mm * mm, height))
    _draw_watermark(pdf, watermark, custom_font or "Helvetica-Bold", width_mm * mm, height)

    y = height - margin
    if reader is not None:
        drawn = _draw_logo(pdf, reader, PdfBranding(logo=branding.logo,
                                                    logo_width_mm=min(branding.logo_width_mm,
                                                                      width_mm - 8)),
                           (width_mm * mm - min(branding.logo_width_mm, width_mm - 8) * mm) / 2,
                           y, mm)
        y -= drawn + 3 * mm
    if notice:
        y = _draw_notice(pdf, notice, notice_font, 7, margin, y, framed, mm) - 2 * mm

    pdf.setFont(font, size)
    for line in lines:
        y -= leading
        pdf.drawString(margin, y, line)

    pdf.showPage()
    _save(pdf)
    return buffer.getvalue()


def _draw_footer(pdf, branding: PdfBranding, left: float, mm: float,
                 font: str = "Helvetica") -> None:
    if not branding.footer_lines:
        return
    y = 14 * mm
    pdf.setFont(font, 7)
    for row in branding.footer_lines:
        pdf.drawString(left, y, row[:130])
        y -= 3.5 * mm

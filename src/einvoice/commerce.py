"""Ciò che un'attività emette oltre alla fattura semplice.

Un negozio, un ristorante, un artigiano non emettono «una fattura»: prendono un
acconto e poi fatturano il saldo, fanno una fattura al banco a chi la chiede
dopo lo scontrino, riprendono indietro della merce, addebitano una spesa che
avevano dimenticato. Ognuna di queste cose è un documento con le sue regole, e
ognuna è un modo noto di sbagliare i conti::

    acconto ─► advance_invoice(preventivo)            TD02
    saldo ───► balance_invoice(preventivo, [acconto])  TD01 con lo storno
    al banco ► invoice_from_receipt(scontrino, …)      TD07 se basta, TD01 sennò
    addebito ► debit_note_for(fattura, …)              TD05
    rimborso ► refund(fattura | scontrino, …)          nota di credito | reso

Più due cose che stanno intorno ai documenti: la **numerazione** (dare una
forma al numero e accorgersi di un buco o di un doppione) e gli **incassi di
giornata** (quanto si è venduto, per aliquota e per mezzo di pagamento, al
netto di resi e annulli).

Niente qui apre connessioni o tiene uno stato: una sequenza è il database di
chi incorpora il pacchetto, coi suoi lock. Qui stanno le regole che due
prodotti diversi devono applicare allo stesso modo.
"""
from __future__ import annotations

import copy
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from .documents import ProForma, Quote, _allocate_cents, _net_for_gross, credit_note_for
from .enums import DocumentType, PaymentMeans
from .errors import ValidationError
from .i18n import locale_for_country, translate
from .models import Advisory, DocumentReference, Invoice, LineItem, Party, Payment, VatSummary
from .money import D, q2
from .pos import PosPaymentMethod, link_receipt, payment_means_for
from .receipt import CommercialDocument, ReceiptKind, ReceiptPayment

__all__ = [
    "advance_invoice",
    "balance_invoice",
    "debit_note_for",
    "invoice_from_receipt",
    "simplified_eligibility",
    "refund",
    "NumberFormat",
    "check_sequence",
    "Takings",
    "daily_takings",
]


def _date_text(value: date) -> str:
    return f"{value:%d/%m/%Y}"


def _lines_by_rate(summary: Sequence[VatSummary], gross: Decimal, label: str,
                   *, sign: int = 1) -> list[LineItem]:
    """``gross`` ripartito sulle aliquote di ``summary``, una riga per aliquota.

    Un acconto del 30% su un conto di cibo al 10% e vino al 22% non è «30% al
    22%»: prenderlo tutto a un'aliquota sposta IVA da una all'altra, e il saldo
    non torna più. Si ripartisce in proporzione a quanto pesa ogni aliquota, al
    centesimo, e ogni riga ha il netto che ridà esattamente la sua quota.
    """
    buckets = [s for s in summary if s.taxable + s.tax > 0]
    if not buckets:
        raise ValidationError("Il documento non ha importi su cui ripartire")
    shares = _allocate_cents(gross, [s.taxable + s.tax for s in buckets])
    lines: list[LineItem] = []
    for bucket, share in zip(buckets, shares, strict=True):
        if share <= 0:
            continue
        rate = f"{bucket.vat_rate.normalize():f}"
        lines.append(LineItem(
            description=label if len(buckets) == 1 else f"{label} ({rate}%)",
            quantity=Decimal(sign), unit_price=_net_for_gross(share, bucket.vat_rate),
            vat_rate=bucket.vat_rate, nature=bucket.nature,
            exemption_reason=bucket.exemption_reason if bucket.nature else None))
    return lines


def _settle(invoice: Invoice, gross: Decimal) -> Invoice:
    """Fa dire al documento esattamente ``gross``.

    A certe aliquote un importo IVA inclusa non ha una scomposizione esatta in
    netto più imposta: 500,00 al 22% e al 10% insieme può uscire 499,99. Chi
    versa un acconto di cinquecento euro deve leggere cinquecento euro, quindi
    il centesimo va nell'arrotondamento del documento invece di cambiare la
    cifra che è passata di mano.
    """
    drift = gross - invoice.total_document()
    if drift:
        invoice.rounding = (invoice.rounding or Decimal("0")) + drift
    return invoice


# ── acconto e saldo ───────────────────────────────────────────────────────


def advance_invoice(document: Quote | ProForma | Invoice, *, number: str, date: date,
                    amount: Decimal | int | str | None = None,
                    percent: Decimal | int | str | None = None,
                    description: str | None = None,
                    payments: Sequence[Payment] | None = None,
                    document_type: DocumentType = DocumentType.ADVANCE) -> Invoice:
    """La fattura d'**acconto** (TD02) su un preventivo, una pro forma o un ordine.

    L'acconto incassato va fatturato quando si incassa: è lì che nasce l'IVA,
    non alla consegna. ``amount`` è l'importo IVA inclusa che il cliente versa;
    ``percent`` la quota del totale del documento. Uno dei due, non entrambi.

    L'importo è ripartito sulle aliquote del documento in proporzione al loro
    peso (:func:`_lines_by_rate`): è ciò che permette a :func:`balance_invoice`
    di stornarlo riga per riga senza spostare imposta fra aliquote.

    :raises ValidationError: nessun importo, entrambi, o un acconto che supera
        il totale del documento.
    """
    if (amount is None) == (percent is None):
        raise ValidationError("Acconto: indicare l'importo OPPURE la percentuale")
    if document_type not in (DocumentType.ADVANCE, DocumentType.ADVANCE_FEE):
        raise ValidationError(f"{document_type.value} non è un tipo di fattura d'acconto")
    summary = document.vat_summary()
    ceiling = q2(sum((s.taxable + s.tax for s in summary), Decimal("0")))
    gross = q2(D(amount)) if amount is not None else q2(ceiling * D(percent) / Decimal("100"))
    if gross <= 0:
        raise ValidationError("Acconto: l'importo deve essere positivo")
    if gross > ceiling:
        raise ValidationError(
            f"Acconto: {gross} supera il totale IVA inclusa del documento ({ceiling})")
    if document.withholdings or document.funds:
        raise ValidationError(
            "Acconto su un documento con ritenuta o cassa previdenziale: l'importo da "
            "solo non dice come ripartirle — comporre la fattura d'acconto a mano")

    locale = locale_for_country(document.seller.country_code)
    label = (description or "").strip() or translate(
        "doc.advance_line", locale, number=document.number, date=_date_text(document.date))
    return _settle(Invoice(
        number=number, date=date,
        seller=copy.deepcopy(document.seller), buyer=copy.deepcopy(document.buyer),
        lines=_lines_by_rate(summary, gross, label),
        document_type=document_type, currency=document.currency, causale=label,
        payments=list(payments) if payments is not None else [],
        references=[r for r in copy.deepcopy(document.references) if r.kind == "order"],
        **_routing(document),
    ), gross)


def _routing(document: object) -> dict[str, Any]:
    """Ciò che dice dove va il documento, quando l'origine è già una fattura."""
    if not isinstance(document, Invoice):
        return {}
    return {
        "transmission_format": document.transmission_format,
        "recipient_code": document.recipient_code, "recipient_pec": document.recipient_pec,
        "split_payment": document.split_payment, "exigibility": document.exigibility,
        "buyer_reference": document.buyer_reference,
    }


def balance_invoice(document: Quote | ProForma | Invoice, advances: Sequence[Invoice], *,
                    number: str, date: date, **overrides: Any) -> Invoice:
    """La fattura di **saldo**: tutto il documento, meno gli acconti già fatturati.

    Porta le righe del preventivo (o della pro forma) per intero e, sotto, una
    riga negativa per ogni aliquota di ogni acconto — «Storno acconto, fattura
    n. …» — così l'imponibile che resta è esattamente ciò che non è ancora
    stato fatturato. Ogni acconto è citato fra le fatture collegate.

    **Acconti più saldo ridanno il totale del documento, al centesimo.**
    L'imposta del saldo si calcola sul suo imponibile, come quella di ogni
    fattura, e arrotondata per conto suo può scostarsi di un centesimo da
    «imposta del preventivo meno imposta degli acconti». Quel centesimo va
    nell'arrotondamento: il cliente che ha letto 2.508,50 sul preventivo paga
    2.508,50 fra acconti e saldo, non 2.508,51.

    È la forma che la prassi italiana chiede e che SdI ricalcola senza
    sorprese: la riga di storno entra nei totali dell'aliquota come ogni altra
    riga. Una quantità negativa a prezzo positivo è valida anche in EN 16931,
    dove il prezzo negativo non lo è.

    :raises ValidationError: un acconto che non è una fattura d'acconto, o
        acconti che su un'aliquota superano ciò che il documento porta.
    """
    if isinstance(document, Invoice):
        invoice = copy.deepcopy(document)
        invoice.number, invoice.date = number, date
        invoice.document_type = overrides.pop("document_type", DocumentType.INVOICE)
        for key, value in overrides.items():
            setattr(invoice, key, value)
    else:
        invoice = document.to_invoice(number=number, date=date, **overrides)

    #: Ciò che il documento vale per intero, prima di togliere gli acconti.
    whole = invoice.total_document()
    locale = locale_for_country(invoice.seller.country_code)
    for advance in advances:
        if advance.document_type not in (DocumentType.ADVANCE, DocumentType.ADVANCE_FEE):
            raise ValidationError(
                f"Saldo: la fattura {advance.number} è di tipo "
                f"{advance.document_type.value}, non una fattura d'acconto (TD02/TD03)")
        if advance.date > date:
            raise ValidationError(
                f"Saldo: l'acconto {advance.number} del {_date_text(advance.date)} è "
                f"successivo alla fattura di saldo ({_date_text(date)})")
        label = translate("doc.advance_deduction", locale, number=advance.number,
                          date=_date_text(advance.date))
        for bucket in advance.vat_summary():
            if bucket.taxable == 0:
                continue
            invoice.lines.append(LineItem(
                description=label, quantity=Decimal("-1"), unit_price=bucket.taxable,
                vat_rate=bucket.vat_rate, nature=bucket.nature,
                exemption_reason=bucket.exemption_reason if bucket.nature else None))
        invoice.references.append(DocumentReference("invoice", advance.number, advance.date))

    for bucket in invoice.vat_summary():
        if bucket.taxable < 0:
            raise ValidationError(
                f"Saldo: gli acconti all'aliquota {bucket.vat_rate.normalize():f}% superano "
                "ciò che il documento porta a quell'aliquota — il saldo sarebbe negativo")
    owed = whole - sum((advance.total_document() for advance in advances), Decimal("0"))
    drift = owed - invoice.total_document()
    if drift and abs(drift) <= Decimal("0.05") * max(len(advances), 1):
        invoice.rounding = (invoice.rounding or Decimal("0")) + drift
    return invoice


# ── nota di debito ────────────────────────────────────────────────────────


def debit_note_for(invoice: Invoice, *, number: str, date: date,
                   lines: Sequence[LineItem] | None = None,
                   amount: Decimal | int | str | None = None,
                   reason: str | None = None,
                   document_type: DocumentType | None = None) -> Invoice:
    """Una **nota di debito** (TD05) su ``invoice``: ciò che mancava.

    Si emette quando la fattura diceva meno del dovuto — una spesa di trasporto
    dimenticata, un prezzo sbagliato per difetto, un interesse di mora. Non è
    una nota di credito col segno cambiato: aumenta ciò che il cliente deve,
    resta sulla radice ``Invoice`` in UBL e porta il codice 383.

    * ``lines`` — le righe da addebitare, così come sono.
    * ``amount`` — un importo IVA inclusa, ripartito sulle aliquote della
      fattura in proporzione al loro peso, come fa la nota di credito.

    Cita la fattura (``DatiFattureCollegate``) e non può precederla. Per una
    fattura semplificata nasce una nota semplificata (TD09).
    """
    if invoice.document_type.corrects_an_earlier_document:
        raise ValidationError(
            "Si addebita su una fattura, non su una nota di credito o di debito")
    if (lines is None) == (amount is None):
        raise ValidationError("Nota di debito: indicare le righe OPPURE l'importo")
    if document_type is None:
        document_type = (DocumentType.SIMPLIFIED_DEBIT_NOTE
                         if invoice.document_type.is_simplified else DocumentType.DEBIT_NOTE)
    if not document_type.is_debit_note:
        raise ValidationError(f"{document_type.value} non è un tipo di nota di debito")
    if date < invoice.date:
        raise ValidationError(
            f"Nota di debito del {_date_text(date)} anteriore alla fattura "
            f"{invoice.number} del {_date_text(invoice.date)}")

    locale = locale_for_country(invoice.seller.country_code)
    causale = (reason or "").strip() or translate(
        "doc.debit_note_causale", locale, number=invoice.number, date=_date_text(invoice.date))
    gross: Decimal | None = None
    if lines is not None:
        if not lines:
            raise ValidationError("Nota di debito: nessuna riga indicata")
        note_lines = [copy.deepcopy(line) for line in lines]
    else:
        gross = q2(D(amount))
        if gross <= 0:
            raise ValidationError("Nota di debito: l'importo deve essere positivo")
        note_lines = _lines_by_rate(invoice.vat_summary(), gross, causale)
    note = Invoice(
        number=number, date=date,
        seller=copy.deepcopy(invoice.seller), buyer=copy.deepcopy(invoice.buyer),
        lines=note_lines, document_type=document_type, currency=invoice.currency,
        causale=causale,
        references=[DocumentReference("invoice", invoice.number, invoice.date)],
        **_routing(invoice),
    )
    return _settle(note, gross) if gross is not None else note


# ── la fattura dopo lo scontrino ──────────────────────────────────────────

#: Il limite della fattura semplificata, IVA inclusa (art. 21-bis DPR 633/72).
SIMPLIFIED_LIMIT = Decimal("400")


def simplified_eligibility(total: Decimal | int | str, *, seller: Party | None = None,
                           buyer: Party | None = None) -> list[Advisory]:
    """Perché una vendita **non** può essere una fattura semplificata.

    Lista vuota = può. La semplificata è la fattura del banco: fino a 400 euro
    IVA inclusa (senza limite per i forfettari), il cliente identificato dal
    solo codice fiscale o partita IVA, niente ritenuta né cassa. Non esiste
    verso la pubblica amministrazione e si emette in Italia.
    """
    out: list[Advisory] = []
    if seller is not None and seller.country_code != "IT":
        out.append(Advisory(
            "simplified_not_italian",
            "La fattura semplificata in formato FSM10 è quella italiana: per un "
            "venditore di un altro paese si emette una fattura ordinaria."))
    uncapped = seller is not None and seller.tax_regime in ("RF19", "RF20")
    if D(total) > SIMPLIFIED_LIMIT and not uncapped:
        out.append(Advisory(
            "simplified_over_limit",
            f"Totale {q2(D(total))} oltre il limite di {SIMPLIFIED_LIMIT} euro della "
            "fattura semplificata: serve una fattura ordinaria."))
    if buyer is not None and not (buyer.vat_number or buyer.tax_code):
        out.append(Advisory(
            "simplified_buyer_unidentified",
            "Il cliente va identificato con la partita IVA o il codice fiscale: è "
            "l'unico dato che la fattura semplificata chiede di lui."))
    return out


def invoice_from_receipt(receipt: CommercialDocument, *, seller: Party, buyer: Party,
                         number: str, date: date, simplified: bool | None = None,
                         **overrides: Any) -> Invoice:
    """La fattura per una vendita **già battuta** in cassa.

    È il cliente che dopo aver pagato chiede la fattura. Le righe sono quelle
    dello scontrino, la fattura lo **cita** — senza quel riferimento lo stesso
    incasso risulta due volte, nei corrispettivi e in fattura — e il totale è
    quello dello scontrino al centesimo: dove il calcolo della fattura (somma
    dei netti) si scosta da quello della cassa (scorporo dal lordo), la
    differenza va nell'arrotondamento invece di cambiare ciò che il cliente ha
    pagato.

    ``simplified`` sceglie il tipo: ``None`` (predefinito) emette una
    semplificata quando si può (:func:`simplified_eligibility`) e il cliente
    non ha un indirizzo, altrimenti un'ordinaria. I pagamenti dello scontrino
    passano in fattura come già incassati.

    :raises ValidationError: uno scontrino di reso o di annullo, o una
        semplificata chiesta dove non è ammessa.
    """
    if receipt.kind is not ReceiptKind.SALE:
        raise ValidationError("Si fattura una vendita, non un reso o un annullo")
    blockers = simplified_eligibility(receipt.total(), seller=seller, buyer=buyer)
    if simplified is None:
        simplified = not blockers and buyer.address is None
    elif simplified and blockers:
        raise ValidationError(f"Fattura semplificata non ammessa: {blockers[0].message}")

    # Solo gli incassi che hanno un codice: «non riscosso» e «altro» non sono
    # una modalità di pagamento, e dichiararne una farebbe risultare pagata —
    # o pagata in un modo inventato — una fattura che non lo è.
    payments = []
    for payment in receipt.payments:
        means: PaymentMeans | None = payment_means_for(payment.method).code
        if means is not None:
            payments.append(Payment(means=means, amount=payment.amount,
                                    due_date=receipt.date, condition="TP02"))
    fields: dict[str, Any] = {
        "number": number, "date": date,
        "seller": copy.deepcopy(seller), "buyer": copy.deepcopy(buyer),
        "lines": copy.deepcopy(receipt.lines), "currency": receipt.currency,
        "document_type": (DocumentType.SIMPLIFIED_INVOICE if simplified
                          else DocumentType.INVOICE),
        "payments": [] if simplified else payments,
    }
    fields.update(overrides)
    invoice = Invoice(**fields)
    drift = receipt.total() - invoice.total_document()
    if drift:
        # Un centesimo, quasi sempre: ed è quello che non tornerebbe alla
        # chiusura se la fattura dicesse un totale diverso dallo scontrino.
        invoice.rounding = (invoice.rounding or Decimal("0")) + drift
    return link_receipt(invoice, receipt.reference())


# ── rimborsi ──────────────────────────────────────────────────────────────


def refund(original: Invoice | CommercialDocument, *, number: str, date: date,
           amount: Decimal | int | str | None = None,
           lines: Mapping[int, Decimal | int | str] | None = None,
           reason: str | None = None, void: bool = False,
           method: PosPaymentMethod | str | None = None,
           already_returned: Sequence[CommercialDocument] = ()) -> Invoice | CommercialDocument:
    """Il documento che serve per restituire dei soldi.

    Un rimborso non è un movimento di cassa: è un documento, e quale dipende da
    cosa si era emesso.

    * Su una **fattura** è una nota di credito (TD04, o TD08 per una
      semplificata): intera, per righe o per importo, vedi
      :func:`~einvoice.documents.credit_note_for`.
    * Su uno **scontrino** è un documento commerciale di reso — o di annullo
      con ``void=True``, per un documento emesso per errore. Per righe, oppure
      tutto ciò che resta da rendere.

    ``method`` è il mezzo con cui i soldi tornano (su uno scontrino): senza,
    il documento di reso non porta pagamenti e li aggiunge la cassa.
    """
    if isinstance(original, Invoice):
        kind = (DocumentType.SIMPLIFIED_CREDIT_NOTE if original.document_type.is_simplified
                else DocumentType.CREDIT_NOTE)
        return credit_note_for(
            original, number=number, date=date,
            amount=D(amount) if amount is not None else None,
            lines={int(i): D(q) for i, q in lines.items()} if lines is not None else None,
            reason=reason, document_type=kind)
    if amount is not None:
        raise ValidationError(
            "Rimborso di uno scontrino per importo: un documento di reso elenca la "
            "merce che torna — indicare le righe (lines=), o annullare il documento")
    if void:
        document = original.void_document(number=number, date=date)
    else:
        document = original.return_document(number=number, date=date, lines=lines,
                                            already_returned=already_returned)
    if method is not None and not void:
        document.payments = [ReceiptPayment(PosPaymentMethod(method), document.total())]
    return document


# ── numerazione ───────────────────────────────────────────────────────────

_PLACEHOLDER = re.compile(r"\{(seq|year|yy|prefix)(?::(\d+))?\}")


@dataclass(frozen=True)
class NumberFormat:
    """La forma di un numero di documento: ``"{seq}/{year}"`` → ``12/2026``.

    Segnaposto: ``{seq}`` (con larghezza facoltativa, ``{seq:4}`` → ``0012``),
    ``{year}``, ``{yy}``, ``{prefix}``. Non assegna numeri — quello lo fa una
    sequenza nel database, sotto lock — ma dà loro la forma e li sa rileggere,
    che è ciò che serve per accorgersi di un buco.

    Una fattura italiana vuole almeno una cifra nel numero e al massimo venti
    caratteri (SdI, controllo 00425): :meth:`format` lo verifica.
    """

    pattern: str = "{seq}/{year}"
    prefix: str = ""

    def format(self, seq: int, year: int) -> str:
        if seq < 1:
            raise ValidationError("Il progressivo parte da 1")

        def fill(match: re.Match[str]) -> str:
            name, width = match.group(1), int(match.group(2) or 0)
            value = {"seq": str(seq), "year": str(year), "yy": f"{year % 100:02d}",
                     "prefix": self.prefix}[name]
            return value.zfill(width) if name == "seq" else value

        number = _PLACEHOLDER.sub(fill, self.pattern)
        if len(number) > 20 or not all(" " <= ch <= "~" for ch in number):
            raise ValidationError(
                f"Numero '{number}': al massimo 20 caratteri ASCII stampabili")
        return number

    def _regex(self) -> re.Pattern[str]:
        parts: list[str] = []
        cursor = 0
        for match in _PLACEHOLDER.finditer(self.pattern):
            parts.append(re.escape(self.pattern[cursor:match.start()]))
            name = match.group(1)
            parts.append({"seq": r"(?P<seq>\d+)", "year": r"(?P<year>\d{4})",
                          "yy": r"(?P<yy>\d{2})", "prefix": re.escape(self.prefix)}[name])
            cursor = match.end()
        parts.append(re.escape(self.pattern[cursor:]))
        return re.compile("".join(parts))

    def parse(self, number: str) -> tuple[int, int | None] | None:
        """``(progressivo, anno)`` di un numero in questa forma, o ``None``."""
        match = self._regex().fullmatch((number or "").strip())
        if match is None or "seq" not in match.groupdict():
            return None
        groups = match.groupdict()
        year = int(groups["year"]) if groups.get("year") else (
            2000 + int(groups["yy"]) if groups.get("yy") else None)
        return int(groups["seq"]), year

    def next(self, last: str | None, year: int) -> str:
        """Il numero dopo ``last`` nell'anno ``year`` (riparte da 1 a ogni anno)."""
        parsed = self.parse(last) if last else None
        if parsed is None or (parsed[1] is not None and parsed[1] != year):
            return self.format(1, year)
        return self.format(parsed[0] + 1, year)


def check_sequence(documents: Iterable[tuple[str, date]], *,
                   fmt: NumberFormat | None = None) -> list[Advisory]:
    """Rilievi su una serie di numeri: buchi, doppioni, date che tornano indietro.

    ``documents`` sono coppie ``(numero, data)``. La numerazione delle fatture
    deve essere progressiva e senza salti dentro l'anno: un buco è la prima
    cosa che un controllo chiede di spiegare, e un doppione è un file che SdI
    scarta (00404). Non solleva mai.
    """
    fmt = fmt or NumberFormat()
    out: list[Advisory] = []
    by_year: dict[int, list[tuple[int, date, str]]] = {}
    for number, issued in documents:
        parsed = fmt.parse(number)
        if parsed is None:
            out.append(Advisory(
                "numbering_unreadable",
                f"Il numero «{number}» non ha la forma «{fmt.pattern}»: non si può "
                "dire a quale progressivo corrisponda."))
            continue
        seq, year = parsed
        by_year.setdefault(year if year is not None else issued.year, []).append(
            (seq, issued, number))

    for year in sorted(by_year):
        entries = sorted(by_year[year])
        seen: dict[int, str] = {}
        for seq, _issued, number in entries:
            if seq in seen:
                out.append(Advisory(
                    "numbering_duplicate",
                    f"Il progressivo {seq} del {year} compare due volte "
                    f"(«{seen[seq]}» e «{number}»)."))
            seen[seq] = number
        ordered = sorted(seen)
        missing = sorted(set(range(1, ordered[-1] + 1)) - set(ordered)) if ordered else []
        if missing:
            shown = ", ".join(str(m) for m in missing[:10]) + ("…" if len(missing) > 10 else "")
            out.append(Advisory(
                "numbering_gap",
                f"Nel {year} mancano i progressivi {shown}: la numerazione deve "
                "essere continua."))
        previous: tuple[int, date, str] | None = None
        for entry in entries:
            if previous is not None and entry[0] != previous[0] and entry[1] < previous[1]:
                out.append(Advisory(
                    "numbering_date_goes_back",
                    f"«{entry[2]}» è del {_date_text(entry[1])}, prima di "
                    f"«{previous[2]}» ({_date_text(previous[1])}): numeri e date "
                    "devono crescere insieme."))
            previous = entry
    return out


# ── incassi di giornata ───────────────────────────────────────────────────


@dataclass
class Takings:
    """Gli incassi di un insieme di documenti commerciali, al netto di resi e annulli."""

    #: Quanti documenti di vendita, di reso e di annullo.
    sales: int = 0
    returns: int = 0
    voids: int = 0
    #: Il totale delle vendite, e ciò che resi e annulli tolgono.
    gross_sales: Decimal = Decimal("0.00")
    returned: Decimal = Decimal("0.00")
    voided: Decimal = Decimal("0.00")
    #: Imponibile e imposta per aliquota, già al netto di resi e annulli.
    vat: list[VatSummary] = field(default_factory=list)
    #: L'incassato per mezzo di pagamento, già al netto dei rimborsi.
    payments: dict[str, Decimal] = field(default_factory=dict)

    @property
    def total(self) -> Decimal:
        """I corrispettivi del periodo: vendite meno resi e annulli."""
        return q2(self.gross_sales - self.returned - self.voided)

    @property
    def taxable(self) -> Decimal:
        return q2(sum((v.taxable for v in self.vat), Decimal("0")))

    @property
    def tax(self) -> Decimal:
        return q2(sum((v.tax for v in self.vat), Decimal("0")))

    @property
    def not_collected(self) -> Decimal:
        """Venduto e non ancora incassato («non riscosso»)."""
        return self.payments.get(PosPaymentMethod.NOT_COLLECTED.value, Decimal("0.00"))

    @property
    def cash(self) -> Decimal:
        """Ciò che deve esserci nel cassetto, fondo cassa escluso."""
        return self.payments.get(PosPaymentMethod.CASH.value, Decimal("0.00"))

    def to_dict(self) -> dict:
        return {
            "sales": self.sales, "returns": self.returns, "voids": self.voids,
            "gross_sales": f"{self.gross_sales:.2f}", "returned": f"{self.returned:.2f}",
            "voided": f"{self.voided:.2f}", "total": f"{self.total:.2f}",
            "taxable": f"{self.taxable:.2f}", "tax": f"{self.tax:.2f}",
            "vat": [{"vat_rate": f"{v.vat_rate:.2f}", "taxable": f"{v.taxable:.2f}",
                     "tax": f"{v.tax:.2f}",
                     "nature": v.nature.value if v.nature else None} for v in self.vat],
            "payments": {k: f"{v:.2f}" for k, v in self.payments.items()},
        }


def daily_takings(documents: Iterable[CommercialDocument]) -> Takings:
    """Gli incassi di una giornata (o di un turno) dai suoi documenti.

    È la chiusura di cassa fatta coi numeri dei documenti stessi: lo scorporo è
    quello di ogni scontrino, sommato — non un nuovo scorporo sul totale del
    giorno, che darebbe un'imposta diversa di qualche centesimo da quella
    stampata ai clienti. I resi e gli annulli tolgono dalla loro aliquota e dal
    mezzo di pagamento con cui i soldi sono tornati.

    Il resto dato al cliente è tolto dal contante: nel cassetto restano i soldi
    della vendita, non quelli che il cliente ha allungato.
    """
    out = Takings()
    buckets: dict[tuple, list] = {}
    order: list[tuple] = []
    for doc in documents:
        sign = Decimal("-1") if doc.kind.reverses else Decimal("1")
        if doc.kind is ReceiptKind.SALE:
            out.sales += 1
            out.gross_sales += doc.total()
        elif doc.kind is ReceiptKind.RETURN:
            out.returns += 1
            out.returned += doc.total()
        else:
            out.voids += 1
            out.voided += doc.total()
        for summary in doc.vat_summary():
            key = (summary.vat_rate, summary.nature)
            if key not in buckets:
                buckets[key] = [Decimal("0"), Decimal("0")]
                order.append(key)
            buckets[key][0] += sign * summary.taxable
            buckets[key][1] += sign * summary.tax
        for payment in doc.payments:
            name = payment.method.value
            out.payments[name] = out.payments.get(name, Decimal("0.00")) + sign * payment.amount
        change = doc.change()
        if change:
            cash = PosPaymentMethod.CASH.value
            out.payments[cash] = out.payments.get(cash, Decimal("0.00")) - change
    out.vat = [VatSummary(rate, q2(buckets[(rate, nature)][0]), q2(buckets[(rate, nature)][1]),
                          nature) for rate, nature in order]
    out.gross_sales, out.returned, out.voided = (
        q2(out.gross_sales), q2(out.returned), q2(out.voided))
    out.payments = {name: q2(value) for name, value in out.payments.items()}
    return out

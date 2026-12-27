"""Il documento commerciale: il pezzo di carta che esce dalla cassa.

Il pacchetto sapeva descrivere una fattura e sapeva **citare** uno scontrino
(:class:`einvoice.pos.ReceiptReference`), ma non sapeva descriverne uno. Chi lo
incorpora finiva quindi a ricalcolare i riepiloghi IVA per conto proprio nel
codice di stampa — e due calcoli IVA sulla stessa vendita divergono, sempre, e
si scoprono al controllo.

**Una cassa e una fattura arrotondano in versi opposti**, ed è la cosa che
questo modulo esiste per rendere esplicita. Il banco vende a prezzi *lordi*: il
totale è quello che il cliente paga, e l'IVA si ricava per scorporo dal
corrispettivo di ogni aliquota. Una fattura si costruisce dal netto in su, riga
per riga, e ogni riga si arrotonda per conto suo. Sulla stessa vendita i due
totali possono differire di un centesimo — non perché uno sbagli, ma perché
sono due calcoli diversi entrambi corretti.

Quel centesimo è reale: è quello che non torna alla chiusura, quando lo stesso
incasso compare nei corrispettivi e in una fattura. Il documento qui usa lo
scorporo, che è ciò che fa una cassa e che fa quadrare il totale stampato con i
soldi ricevuti; :func:`check_receipt` segnala quando la fattura per le stesse
righe direbbe un numero diverso, invece di lasciare che la differenza si scopra
mesi dopo.

    from einvoice.receipt import CommercialDocument, receipt_lines

    doc = CommercialDocument(number="0002-0041", date=date.today(), lines=[...])
    print("\\n".join(receipt_lines(doc, width=42)))

**Sulla stampa.** Questo modulo non apre nessuna connessione. Compone le righe,
e sa *guidare* una stampante ESC/POS già aperta da chi lo chiama —
:func:`print_receipt` accetta qualunque oggetto con l'interfaccia di
`python-escpos <https://python-escpos.readthedocs.io>`_ (``set`` / ``text`` /
``ln`` / ``cut`` / ``cashdraw``) senza importarlo: nessuna dipendenza nuova, e
funziona anche col loro ``Dummy()``, che raccoglie i byte in memoria.

Reimplementare ESC/POS a byte qui dentro sarebbe stato l'errore facile. Il
punto duro di quel protocollo non sono i codici di controllo: sono le **code
page**. Uno scontrino italiano è pieno di `à è ì ò ù` e di `€`, e ogni modello
di stampante li vuole in una tabella diversa; python-escpos ha un meccanismo
apposta (``charcode`` / magic encode) che ci ha messo anni a diventare
affidabile. Rifarlo male significa mojibake su un documento fiscale.

**Non è un documento fiscale.** Un documento commerciale valido esce da un
dispositivo omologato — un RT — che lo numera e lo trasmette. Quello che si
stampa da qui è una copia di cortesia o un preconto, e :attr:`fiscal` di
default è ``False`` proprio per non lasciare quella distinzione all'intuito.
"""
from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date as _date
from decimal import Decimal
from enum import Enum

from ._fields import member
from ._receipt_text import DEFAULT_WIDTH as DEFAULT_WIDTH
from ._receipt_text import print_receipt, receipt_lines
from .enums import VatNature
from .errors import ValidationError
from .i18n import locale_for_country, normalize_locale
from .i18n import translate as translate
from .models import Advisory, Invoice, LineItem, Party, VatSummary
from .money import D, q2
from .pos import PosPaymentMethod, ReceiptReference, cash_limit, validate_lottery_code

__all__ = [
    "ReceiptKind",
    "ReceiptPayment",
    "CommercialDocument",
    "returned_quantities",
    "receipt_lines",
    "print_receipt",
    "check_receipt",
]

_CENT = Decimal("0.01")

#: Fino a quanto due prezzi sono lo stesso prezzo, in lordo per pezzo. Un reso che
#: chiude il centesimo ha un prezzo un po' diverso (:meth:`CommercialDocument.return_document`),
#: e chi rilegge i prezzi da un archivio li ritrova con meno decimali.
_SAME_PRICE = Decimal("0.03")

#: I metodi che, in Italia, rendono lo scontrino idoneo alla lotteria: la
#: lotteria degli scontrini vuole un pagamento **interamente elettronico**.
_ELECTRONIC = frozenset({
    PosPaymentMethod.CARD,
    PosPaymentMethod.DIRECT_DEBIT,
    PosPaymentMethod.PAGOPA,
    PosPaymentMethod.BANK_TRANSFER,
})


class ReceiptKind(str, Enum):
    """I tre documenti commerciali che una cassa emette.

    Un registratore telematico ne conosce tre, e sono tre documenti diversi,
    non uno con il segno cambiato: la **vendita**, il **reso** di merce già
    venduta e l'**annullo** di un documento emesso per errore. Gli ultimi due
    esistono solo in riferimento a un documento di vendita, che citano per
    numero, data e matricola.
    """

    SALE = "sale"
    RETURN = "return"      # reso merce
    VOID = "void"          # annullamento

    @property
    def reverses(self) -> bool:
        """Toglie dagli incassi invece di aggiungere."""
        return self is not ReceiptKind.SALE


@dataclass
class ReceiptPayment:
    """Una tranche di incasso. Uno scontrino può averne più d'una.

    Oltre al metodo e all'importo (IVA inclusa) una tranche può dire:

    * ``count`` — quanti titoli: i buoni pasto ricevuti, che i corrispettivi
      giornalieri trasmettono come ``NumeroTicket`` (Tipi dati 7.1, 4.2.5.2);
    * ``vat_rate`` — a quale aliquota dello scontrino appartiene, quando non è
      ripartita su tutte in proporzione: un buono pasto paga il pasto, non la
      bottiglia al 22%;
    * ``reference`` — il codice del buono riscattato o il numero dell'acconto o
      della caparra, perché chi rilegge sappia da dove vengono quei soldi.
    """

    method: PosPaymentMethod
    amount: Decimal
    count: int | None = None
    vat_rate: Decimal | None = None
    reference: str | None = None

    def __post_init__(self) -> None:
        self.method = member(PosPaymentMethod, self.method, "Mezzo di pagamento")
        self.amount = D(self.amount)
        if self.vat_rate is not None:
            self.vat_rate = D(self.vat_rate)
        if self.count is not None and int(self.count) != self.count:
            raise ValidationError(f"Numero di titoli non intero: {self.count!r}")
        if self.count is not None:
            self.count = int(self.count)


@dataclass
class CommercialDocument:
    """Lo scontrino: prezzi lordi, IVA per scorporo, totale che quadra.

    I numeri **non** sono quelli della fattura, ed è deliberato: vedi il
    docstring del modulo e :func:`check_receipt`, che misura la distanza fra i
    due calcoli invece di far finta che non ci sia.
    """

    number: str
    date: _date
    lines: list[LineItem]
    payments: list[ReceiptPayment] = field(default_factory=list)
    #: Intestazione: ragione sociale e le righe sotto (indirizzo, P.IVA).
    merchant: str = ""
    merchant_details: list[str] = field(default_factory=list)
    #: Matricola del registratore telematico che l'ha emesso.
    rt_serial: str | None = None
    lottery_code: str | None = None
    #: È uscito da un dispositivo omologato. Default ``False``: una copia di
    #: cortesia da una termica non lo è, e il valore predefinito non deve
    #: essere quello che espone a una sanzione.
    fiscal: bool = False
    currency: str = "EUR"
    footer: list[str] = field(default_factory=list)
    #: Il paese di fatturazione. Da qui esce la lingua dello scontrino quando
    #: non se ne passa una esplicita: chi compra al banco legge la lingua del
    #: posto, non quella di chi ha scritto il software.
    country: str = "IT"
    #: Forza la lingua. Un negozio di Bolzano la vorrà diversa dal suo paese.
    locale: str | None = None
    #: Vendita, reso o annullo. Gli importi restano positivi in tutti e tre: è
    #: il tipo a dire in che verso vanno (vedi :meth:`signed_total`).
    kind: ReceiptKind = ReceiptKind.SALE
    #: Il documento di vendita a cui un reso o un annullo si riferisce.
    refers_to: ReceiptReference | None = None
    #: Codice fiscale o partita IVA del cliente, quando lo chiede: è lo
    #: «scontrino parlante» che rende detraibile una spesa.
    customer_tax_id: str | None = None
    #: Le mance: ciò che il cliente lascia **in più**, per liberalità, anche
    #: pagandolo con la carta insieme al conto. Non sono corrispettivo — la base
    #: imponibile è ciò che è dovuto secondo il contratto (art. 13 c.1 DPR
    #: 633/72, dal 2027 art. 27 del testo unico IVA) e la legge chiama la mancia
    #: «liberalità» destinata ai lavoratori (L. 197/2022, art. 1 c.58) — quindi
    #: stanno fuori dal totale, dall'imponibile e dall'IVA, ma restano nei soldi
    #: incassati: :func:`~einvoice.commerce.daily_takings` le somma al loro mezzo
    #: di pagamento e le riporta a parte. Un coperto o un «servizio» che il
    #: cliente deve pagare non è una mancia: è una riga.
    tips: list[ReceiptPayment] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.kind = member(ReceiptKind, self.kind, "Tipo di documento commerciale")

    def resolved_locale(self) -> str:
        """La lingua in cui stampare: quella richiesta, altrimenti quella del
        paese di fatturazione, altrimenti l'inglese."""
        if self.locale:
            return normalize_locale(self.locale)
        return locale_for_country(self.country)

    # ── i numeri ──────────────────────────────────────────────────────
    def line_gross(self, line: LineItem) -> Decimal:
        """Il lordo di una riga, sconti e maggiorazioni compresi.

        Arrotondato **per riga**, perché è per riga che il cliente lo legge, e
        un totale che non è la somma di ciò che sta scritto sopra è un totale
        che verrà contestato.
        """
        net = line.unit_price * line.quantity + sum(
            (d.signed for d in line.discounts), Decimal("0"))
        return q2(net * (Decimal("1") + line.vat_rate / Decimal("100")))

    def total(self) -> Decimal:
        """Il totale lordo — i soldi che cambiano mano."""
        return q2(sum((self.line_gross(line) for line in self.lines), Decimal("0")))

    def vat_summary(self) -> list[VatSummary]:
        """Il riepilogo IVA per **scorporo dal corrispettivo**.

        È il calcolo di una cassa, ed è l'unico che fa quadrare: imponibile e
        imposta di ogni aliquota risommano esattamente al lordo di quella
        aliquota, e i lordi risommano al totale stampato.

        La fattura fa il contrario — parte dai netti di riga e li somma — e sulla
        stessa vendita può arrivare a un centesimo di distanza. Vedi
        :func:`check_receipt`, che quella distanza la misura invece di
        nasconderla.
        """
        buckets: dict[tuple[Decimal, VatNature | None], Decimal] = {}
        order: list[tuple[Decimal, VatNature | None]] = []
        for line in self.lines:
            key = (line.vat_rate, line.nature)
            if key not in buckets:
                buckets[key] = Decimal("0")
                order.append(key)
            buckets[key] += self.line_gross(line)

        summaries: list[VatSummary] = []
        for rate, nature in order:
            gross = q2(buckets[(rate, nature)])
            taxable = q2(gross / (Decimal("1") + rate / Decimal("100")))
            summaries.append(VatSummary(vat_rate=rate, taxable=taxable,
                                        tax=q2(gross - taxable), nature=nature))
        return summaries

    def gross_by_rate(self) -> dict[tuple[Decimal, VatNature | None], Decimal]:
        """Il lordo di ogni aliquota (e natura), nell'ordine in cui compaiono.

        È la cifra da cui la cassa scorpora: imponibile più imposta di
        :meth:`vat_summary`, aliquota per aliquota.
        """
        return {(s.vat_rate, s.nature): q2(s.taxable + s.tax) for s in self.vat_summary()}

    def tips_total(self) -> Decimal:
        """Le mance, fuori dal totale del documento."""
        return q2(sum((t.amount for t in self.tips), Decimal("0")))

    def taxable_total(self) -> Decimal:
        return q2(sum((s.taxable for s in self.vat_summary()), Decimal("0")))

    def tax_total(self) -> Decimal:
        return q2(sum((s.tax for s in self.vat_summary()), Decimal("0")))

    def as_invoice_lines(self) -> Invoice:
        """Le stesse righe viste come fattura, per confrontare i due calcoli.

        Le parti sono segnaposto: serve solo a chiedere a
        :meth:`Invoice.vat_summary` cosa direbbe, e non esce da qui se non
        attraverso :func:`check_receipt`.
        """
        placeholder = Party(name="—", country_code="IT")
        return Invoice(number=self.number, date=self.date, seller=placeholder,
                       buyer=placeholder, lines=self.lines, currency=self.currency)

    def signed_total(self) -> Decimal:
        """Il totale col segno che ha negli incassi: negativo per reso e annullo."""
        return -self.total() if self.kind.reverses else self.total()

    def paid(self) -> Decimal:
        return q2(sum((p.amount for p in self.payments), Decimal("0")))

    def change(self) -> Decimal:
        """Il resto. Zero quando non è stato dato più del dovuto — e sempre
        zero su un reso o un annullo, dove i soldi vanno nell'altro verso."""
        if self.kind.reverses:
            return Decimal("0.00")
        difference = self.paid() - self.total()
        return difference if difference > 0 else Decimal("0.00")

    # ── reso e annullo ────────────────────────────────────────────────
    def void_document(self, *, number: str, date: _date,
                      payments: Sequence[ReceiptPayment] | None = None) -> CommercialDocument:
        """Il documento che **annulla** questo, per intero.

        Si annulla un documento emesso per errore: tutte le righe, lo stesso
        totale, e i soldi tornano come erano arrivati (salvo ``payments``), al
        netto del resto: di una vendita da 122,00 pagata con 150,00 si
        restituiscono 122,00.
        Le mance non passano sull'annullo: non erano corrispettivo, e se vanno
        restituite è un movimento di cassa, non un documento.
        Per la merce che torna indietro dopo una vendita vera c'è
        :meth:`return_document`.
        """
        self._require_sale("annullare")
        return self._reversal(ReceiptKind.VOID, number, date, copy.deepcopy(self.lines),
                              payments if payments is not None else self._kept_payments())

    def return_document(self, *, number: str, date: _date,
                        lines: Mapping[int, Decimal | int | str] | None = None,
                        already_returned: Sequence[CommercialDocument] = (),
                        payments: Sequence[ReceiptPayment] | None = None) -> CommercialDocument:
        """Il documento di **reso** per la merce che torna.

        ``lines={indice: quantità}`` (indici da zero) dice cosa torna; senza,
        torna tutto ciò che non è già stato reso. ``already_returned`` sono i
        resi precedenti sullo stesso documento: senza di essi il secondo reso
        della stessa bottiglia passerebbe, e a fine giornata i corrispettivi
        direbbero che si è restituito più di quanto si è venduto.

        Una riga resa a pezzi restituisce il suo prezzo, al centesimo: 81,10 in
        tre volte sono 27,03, 27,03 e 27,04. Quando la quota di un pezzo non
        torna, il ``unit_price`` della riga resa si scosta di quanto serve.

        :raises ValidationError: una riga che non esiste, o una quantità oltre
            quella ancora rendibile.
        """
        self._require_sale("rendere")
        done = _already_returned(self, already_returned)
        remaining = [line.quantity - back.quantity for line, back in zip(self.lines, done, strict=True)]
        wanted = {i: q for i, q in enumerate(remaining) if q > 0} if lines is None else {
            int(i): D(q) for i, q in lines.items()}
        if not wanted:
            raise ValidationError("Reso: non resta niente da rendere su questo documento")
        returned: list[LineItem] = []
        for index, quantity in sorted(wanted.items()):
            if not 0 <= index < len(self.lines):
                raise ValidationError(f"Reso: la riga {index + 1} non esiste")
            if not Decimal("0") < quantity <= remaining[index]:
                raise ValidationError(
                    f"Reso: quantità {quantity} per la riga {index + 1} fuori da "
                    f"(0, {remaining[index]}]")
            returned.append(self._returned_line(self.lines[index], quantity, done[index]))
        return self._reversal(ReceiptKind.RETURN, number, date, returned,
                              list(payments) if payments is not None else [])

    def _returned_line(self, line: LineItem, quantity: Decimal, done: _Returned) -> LineItem:
        """``quantity`` pezzi di ``line``, col lordo che fa tornare il conto."""
        piece = copy.deepcopy(line)
        ratio = quantity / line.quantity
        piece.quantity = quantity
        for discount in piece.discounts:
            discount.amount = q2(discount.amount * ratio)
        whole, after = self.line_gross(line), done.quantity + quantity
        left = whole - done.gross
        if left * whole < 0:
            left = Decimal("0")  # i resi precedenti hanno già restituito di più
        if after == line.quantity:
            return self._priced_at(piece, left)
        share = whole * after / line.quantity
        if abs(done.gross + self.line_gross(piece) - share) <= _CENT:
            return piece
        low, high = sorted((Decimal("0"), left))
        return self._priced_at(piece, min(max(q2(share) - done.gross, low), high))

    def _priced_at(self, line: LineItem, gross: Decimal) -> LineItem:
        """``line`` col prezzo unitario che dà ``gross``, con i decimali che servono."""
        discounts = sum((d.signed for d in line.discounts), Decimal("0"))
        exact = (gross / (Decimal("1") + line.vat_rate / Decimal("100")) - discounts) / line.quantity
        for places in range(4, 16):
            if self.line_gross(line) == gross:
                break
            line.unit_price = exact.quantize(Decimal(1).scaleb(-places))
        return line

    def _kept_payments(self) -> list[ReceiptPayment]:
        """Le tranche al netto del resto: i soldi rimasti in cassa.

        Il resto è uscito dal cassetto, quindi si toglie dai contanti, a partire
        dall'ultima tranche. Se i contanti non bastano, dall'ultima delle altre.
        """
        kept, change = copy.deepcopy(self.payments), self.change()
        last_first = kept[::-1]
        cash = [p for p in last_first if p.method is PosPaymentMethod.CASH]
        for payment in cash + [p for p in last_first if p.method is not PosPaymentMethod.CASH]:
            given_back = max(min(change, payment.amount), Decimal("0"))
            payment.amount -= given_back
            change -= given_back
        return [now for now, before in zip(kept, self.payments, strict=True)
                if now.amount or not before.amount]

    def _require_sale(self, verb: str) -> None:
        if self.kind is not ReceiptKind.SALE:
            raise ValidationError(
                f"Si può {verb} solo un documento di vendita, non un reso o un annullo")

    def _reversal(self, kind: ReceiptKind, number: str, date: _date,
                  lines: list[LineItem], payments: Sequence[ReceiptPayment]) -> CommercialDocument:
        if date < self.date:
            raise ValidationError(
                f"Il documento del {date:%d/%m/%Y} non può precedere quello che "
                f"rettifica, del {self.date:%d/%m/%Y}")
        return CommercialDocument(
            number=number, date=date, lines=lines, payments=list(payments),
            merchant=self.merchant, merchant_details=list(self.merchant_details),
            rt_serial=self.rt_serial, fiscal=self.fiscal, currency=self.currency,
            footer=list(self.footer), country=self.country, locale=self.locale,
            kind=kind, refers_to=self.reference(), customer_tax_id=self.customer_tax_id)

    # ── l'aggancio alla fattura ───────────────────────────────────────
    def reference(self) -> ReceiptReference:
        """Il riferimento che una fattura successiva deve citare.

        Vedi :func:`einvoice.pos.link_receipt`: senza, la stessa vendita
        risulta due volte — una nei corrispettivi, una in fattura.
        """
        return ReceiptReference(number=self.number, date=self.date,
                                rt_serial=self.rt_serial,
                                lottery_code=self.lottery_code)

    @property
    def fully_electronic(self) -> bool:
        """Tutto l'incasso è elettronico — il requisito della lotteria."""
        return bool(self.payments) and all(p.method in _ELECTRONIC for p in self.payments)


def returned_quantities(sale: CommercialDocument,
                        returns: Sequence[CommercialDocument]) -> list[Decimal]:
    """Quanto è già tornato indietro, riga per riga del documento di vendita.

    I resi non portano l'indice della riga da cui vengono, perché una cassa non
    lo stampa: si riconoscono da descrizione, codice articolo, aliquota e prezzo.
    Il prezzo può scostarsi di tre centesimi al pezzo: 79,99999 contro 80 è lo
    stesso articolo. Fra due righe uguali che costano diverso vale la più vicina.
    Un annullo conta come il reso di tutto.
    """
    return [done.quantity for done in _already_returned(sale, returns)]


@dataclass
class _Returned:
    """Ciò che è già tornato di una riga: i pezzi e i soldi."""

    quantity: Decimal = Decimal("0")
    gross: Decimal = Decimal("0")


def _already_returned(sale: CommercialDocument,
                      returns: Sequence[CommercialDocument]) -> list[_Returned]:
    done = [_Returned() for _ in sale.lines]
    for doc in returns:
        if doc.kind is ReceiptKind.VOID:
            return [_Returned(line.quantity, sale.line_gross(line)) for line in sale.lines]
        if doc.kind is not ReceiptKind.RETURN:
            continue
        for returned in doc.lines:
            left, gross = returned.quantity, doc.line_gross(returned)
            for index in _same_article(sale, returned):
                taken = min(sale.lines[index].quantity - done[index].quantity, left)
                if taken <= 0:
                    continue
                share = q2(gross * taken / left)
                done[index].quantity += taken
                done[index].gross += share
                left, gross = left - taken, gross - share
    return done


def _same_article(sale: CommercialDocument, returned: LineItem) -> list[int]:
    """Le righe di vendita da cui può venire ``returned``, dalla più vicina nel prezzo."""
    def article(line: LineItem) -> tuple[str, str | None, Decimal]:
        return line.description, line.main_article_code(), line.vat_rate

    def distance(index: int) -> Decimal:
        apart = abs(sale.lines[index].unit_price - returned.unit_price)
        return apart * (1 + returned.vat_rate / 100) * min(returned.quantity, Decimal("1"))

    wanted = article(returned)
    alike = [i for i, line in enumerate(sale.lines) if article(line) == wanted and distance(i) <= _SAME_PRICE]
    return sorted(alike, key=distance)


def check_receipt(doc: CommercialDocument) -> list[Advisory]:
    """Rilievi sul documento. Non solleva mai, come :meth:`Invoice.check`."""
    out: list[Advisory] = []

    if not doc.lines:
        out.append(Advisory("receipt_no_lines", "Documento senza righe: non c'è niente da vendere."))

    if doc.kind.reverses and doc.refers_to is None:
        out.append(Advisory(
            "receipt_reversal_without_reference",
            "Reso o annullo senza il documento di vendita a cui si riferisce: un "
            "registratore telematico lo rifiuta, e senza quel riferimento non si "
            "può dire quale incasso viene tolto.",
        ))
    if doc.kind.reverses and doc.payments and doc.paid() > doc.total():
        out.append(Advisory(
            "receipt_refund_exceeds_total",
            f"Rimborsato {q2(doc.paid())} a fronte di un documento da "
            f"{q2(doc.total())}: si restituisce al massimo ciò che si era incassato.",
        ))

    if doc.kind is ReceiptKind.SALE and doc.payments and doc.paid() < doc.total():
        # Le tranche non incassate (non riscosso, omaggio, sconto a pagare,
        # buoni, acconti) chiudono il conto quanto i contanti: stanno già in
        # ``paid()``, e qui conta che il conto sia chiuso.
        out.append(Advisory(
            "receipt_underpaid",
            f"Incassato {q2(doc.paid())} a fronte di {q2(doc.total())}: "
            "manca una tranche di pagamento, oppure il totale è sbagliato.",
        ))

    if doc.lottery_code:
        if not validate_lottery_code(doc.lottery_code):
            out.append(Advisory(
                "receipt_lottery_code_malformed",
                "Codice lotteria: attesi 8 caratteri alfanumerici maiuscoli.",
            ))
        elif not doc.fully_electronic:
            # Stamparlo su un incasso in contanti promette al cliente una
            # partecipazione che non ci sarà.
            out.append(Advisory(
                "receipt_lottery_needs_electronic_payment",
                "Codice lotteria su uno scontrino non interamente elettronico: "
                "la lotteria degli scontrini richiede il pagamento cashless, e "
                "stamparlo qui promette una partecipazione che non avverrà.",
            ))

    if doc.lines:
        # Il confronto è sul TOTALE, non sull'imposta: i due calcoli possono
        # concordare al centesimo sull'IVA e discordare sull'imponibile, e il
        # numero che qualcuno noterà è quello in fondo allo scontrino.
        invoice_total = q2(doc.as_invoice_lines().total_document())
        if invoice_total != doc.total():
            delta = invoice_total - doc.total()
            out.append(Advisory(
                "receipt_invoice_total_drift",
                f"La fattura per queste stesse righe totalizzerebbe "
                f"{q2(invoice_total)} invece di {q2(doc.total())} "
                f"({delta:+.2f}): la cassa scorpora dal lordo, la fattura somma i "
                "netti di riga arrotondati. Nessuno dei due sbaglia, ma è il "
                "centesimo che non torna alla chiusura quando la stessa vendita "
                "finisce sia nei corrispettivi sia in fattura.",
            ))

    if doc.fiscal and not doc.rt_serial:
        out.append(Advisory(
            "receipt_fiscal_without_device",
            "Documento dichiarato fiscale ma senza matricola del registratore: "
            "un documento commerciale valido esce da un dispositivo omologato, "
            "e la matricola è come si dimostra quale.",
        ))
    out.extend(_cash_advisories(doc))
    out.extend(_tender_advisories(doc))
    return out


def _cash_advisories(doc: CommercialDocument) -> list[Advisory]:
    """Troppi contanti per un'operazione sola, in entrata o in uscita."""
    limit = cash_limit(doc.date) if (doc.country or "").upper() == "IT" else None
    cash = sum((p.amount for p in doc._kept_payments() if p.method is PosPaymentMethod.CASH), Decimal("0"))
    if limit is None or cash < limit:
        return []
    return [Advisory(
        "receipt_cash_limit",
        f"Contanti per {q2(cash)} euro: fra soggetti diversi il trasferimento in contanti è "
        f"vietato da {limit} euro in su, anche diviso in più tranche (art. 49 D.Lgs. 231/2007). "
        "Per i turisti stranieri vale un limite più alto, con una procedura apposita.",
    )]


def _tender_advisories(doc: CommercialDocument) -> list[Advisory]:
    """Rilievi sui modi di chiudere il conto che non sono contanti o carta."""
    out: list[Advisory] = []
    vouchers = [p for p in doc.payments if p.method is PosPaymentMethod.MEAL_VOUCHER]
    if any(p.count is None for p in vouchers):
        out.append(Advisory(
            "receipt_meal_voucher_count",
            "Buoni pasto senza il numero dei titoli: i corrispettivi giornalieri "
            "trasmettono anche quanti buoni sono stati ricevuti (NumeroTicket, Tipi "
            "dati per i corrispettivi 7.1, campo 4.2.5.2).",
        ))
    voucher_total = q2(sum((p.amount for p in vouchers), Decimal("0")))
    if vouchers and voucher_total > doc.total():
        out.append(Advisory(
            "receipt_meal_voucher_exceeds_total",
            f"Buoni pasto per {q2(voucher_total)} su un documento da "
            f"{q2(doc.total())}: un buono pasto non dà resto.",
        ))
    gross = doc.gross_by_rate()
    rates = {rate for rate, _nature in gross}
    for payment in doc.payments:
        if payment.vat_rate is not None and payment.vat_rate not in rates:
            out.append(Advisory(
                "receipt_payment_rate_missing",
                f"Una tranche di {q2(payment.amount)} è attribuita all'aliquota "
                f"{payment.vat_rate:g}%, che sul documento non c'è: verrà ripartita "
                "sulle aliquote presenti.",
            ))
    if doc.tips and doc.kind.reverses:
        out.append(Advisory(
            "receipt_tip_on_reversal",
            "Mance su un reso o un annullo: la mancia non è corrispettivo e non si "
            "rettifica con un documento commerciale.",
        ))
    if any(t.amount <= 0 for t in doc.tips):
        out.append(Advisory(
            "receipt_tip_not_positive",
            "Mancia a zero o negativa: una mancia è una somma lasciata in più.",
        ))
    return out

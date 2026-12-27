"""Caparra e acconto: i soldi versati prima, e cosa diventano.

Una prenotazione per un evento, l'iscrizione a un corso, il tavolo per
capodanno: il cliente versa qualcosa prima. Che documento serve dipende da
**cosa** ha versato, e la differenza è di natura, non di nome.

* **Caparra confirmatoria** (art. 1385 c.c.): non anticipa il prezzo, garantisce
  il contratto. Se chi l'ha versata non adempie, chi l'ha ricevuta recede e la
  trattiene; se non adempie chi l'ha ricevuta, l'altro recede ed esige il
  doppio. Ha funzione **risarcitoria**, non è il corrispettivo di niente, e per
  questo è **fuori dal campo dell'IVA**: nessuna fattura, nessuno scontrino
  quando la si incassa, quando la si restituisce, quando la si trattiene.
  Con il contratto definitivo è imputata al prezzo e diventa parte del
  corrispettivo: l'IVA si paga allora, sul prezzo intero.
* **Acconto**: è il prezzo, pagato prima. L'operazione si considera effettuata,
  per quella parte, alla data del pagamento: fattura d'acconto (TD02) o
  documento commerciale, con l'IVA, subito.
* **Caparra con funzione anche di acconto**: se le parti attribuiscono
  espressamente alla somma, oltre alla funzione di garanzia, quella di anticipo
  del prezzo, è soggetta a IVA al pagamento come un acconto.

Nel dubbio la somma è un acconto: la giurisprudenza citata dall'Agenzia la
considera anticipo del prezzo, non caparra, perché non si può presumere che le
parti si siano assoggettate a una pena. Per questo :class:`Deposit` non ha un
tipo predefinito: lo sceglie chi conosce il contratto.

**Fonti** (lette l'8 dicembre 2026):

* Agenzia delle Entrate, **Risoluzione n. 197/E del 1° agosto 2007**, «Contratti
  preliminari — Dazione di somme a titolo di acconto o di caparra
  confirmatoria»: la caparra confirmatoria «non costituisce il corrispettivo di
  una prestazione di servizi o di una cessione di beni, in quanto assolve […]
  una funzione risarcitoria» e «non è, quindi, soggetta a IVA per mancanza del
  presupposto oggettivo di cui agli articoli 2 e 3 del DPR 633/1972»;
  l'acconto «assume rilevanza ai fini IVA con il conseguente obbligo […] di
  emettere la relativa fattura»; la caparra che le parti dichiarano anche
  acconto prezzo è soggetta a IVA al pagamento; al contratto definitivo caparra
  e acconto, imputati alla prestazione, «concorreranno a formare la base
  imponibile».
  https://www.agenziaentrate.gov.it/portale/documents/20143/306379/Risoluzione+n+197+del+1+agosto+2007_ris_197.pdf
* Art. 6 c.4 DPR 633/72 (dal 1° gennaio 2027 art. 24 c.4 del testo unico IVA,
  D.Lgs. 19 gennaio 2026 n. 10): pagamento anticipato = operazione effettuata
  per l'importo pagato.
* Art. 26 c.2 DPR 633/72 (dal 2027 art. 92 c.2 del testo unico): l'operazione
  che viene meno per risoluzione e simili dà diritto alla variazione in
  diminuzione — la nota di credito di un acconto che si restituisce.
* Art. 15 c.1 n.1 DPR 633/72 (dal 2027 art. 29 del testo unico): le penalità per
  inadempimento del cessionario non concorrono alla base imponibile.

**Cosa non è codificato.** Un *acconto* trattenuto per la disdetta del cliente:
la Risoluzione 197/E parla della caparra, e per un anticipo del prezzo già
tassato la legge non dice se trattenerlo lo trasformi in penale (con nota di
credito) o lo lasci corrispettivo. :func:`forfeit_deposit` chiede la scelta in
modo esplicito, senza un valore predefinito. Non è modellata la caparra
penitenziale (art. 1386 c.c.), che è il prezzo del recesso e non un
risarcimento.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date as _date
from decimal import Decimal
from enum import Enum
from typing import Any, Literal

from ._fields import member
from ._receipt_text import centred, clean, money, row
from .errors import ValidationError
from .i18n import locale_for_country, normalize_locale, number_marks, translate
from .models import Invoice, LineItem
from .money import D, q2
from .pos import PosPaymentMethod
from .receipt import CommercialDocument, ReceiptPayment

__all__ = [
    "DepositKind",
    "Deposit",
    "DepositRefund",
    "DepositForfeit",
    "collect_deposit",
    "deposit_payment",
    "refund_deposit",
    "forfeit_deposit",
    "deposit_lines",
]


class DepositKind(str, Enum):
    """Che cosa ha versato il cliente: garanzia, prezzo, o tutte e due."""

    #: Caparra confirmatoria pura: fuori campo IVA (Ris. 197/E/2007).
    CONFIRMATORY = "confirmatory"
    #: Acconto: anticipo del prezzo, IVA al pagamento (art. 6 c.4 DPR 633/72).
    ADVANCE = "advance"
    #: Caparra dichiarata anche acconto prezzo: IVA al pagamento (Ris. 197/E/2007).
    CONFIRMATORY_ADVANCE = "confirmatory_advance"

    @property
    def taxed_on_payment(self) -> bool:
        """Se l'incasso va documentato con l'IVA adesso."""
        return self is not DepositKind.CONFIRMATORY


@dataclass
class Deposit:
    """Una somma versata prima della prestazione.

    ``amount`` è ciò che il cliente ha versato. ``kind`` non ha un valore
    predefinito di proposito: dipende dal contratto, e nel dubbio la somma è un
    acconto (vedi il docstring del modulo). ``refers_to`` è la prenotazione, il
    contratto, l'ordine a cui si riferisce.
    """

    number: str
    date: _date
    amount: Decimal
    kind: DepositKind
    method: PosPaymentMethod | None = None
    payer: str | None = None
    refers_to: str | None = None
    description: str | None = None
    currency: str = "EUR"
    #: Intestazione della ricevuta, come per lo scontrino.
    merchant: str = ""
    merchant_details: list[str] = field(default_factory=list)
    country: str = "IT"
    locale: str | None = None

    def __post_init__(self) -> None:
        self.amount = D(self.amount)
        self.kind = member(DepositKind, self.kind, "Tipo di caparra o acconto")
        if self.method is not None:
            self.method = member(PosPaymentMethod, self.method, "Mezzo di pagamento")

    def validate(self) -> None:
        if not (self.number or "").strip():
            raise ValidationError("Caparra/acconto: numero della ricevuta mancante")
        if self.amount <= 0 or self.amount != q2(self.amount):
            raise ValidationError(
                f"Caparra/acconto: importo {self.amount} non valido (positivo, al centesimo)")


@dataclass
class DepositRefund:
    """La restituzione di una caparra confirmatoria: una ricevuta, non un documento fiscale.

    ``returned`` è la parte di caparra che torna; ``damages`` ciò che si paga
    in più quando la si restituisce **al doppio** (art. 1385 c.2 c.c.: è
    inadempiente chi l'ha ricevuta). Il doppio è risarcimento quanto la caparra:
    fuori campo IVA anch'esso. ``amount`` è il totale che esce di cassa.
    """

    number: str
    date: _date
    deposit_number: str
    deposit_date: _date
    returned: Decimal
    damages: Decimal = Decimal("0.00")
    method: PosPaymentMethod | None = None
    reason: str | None = None
    currency: str = "EUR"

    @property
    def amount(self) -> Decimal:
        return q2(self.returned + self.damages)


@dataclass
class DepositForfeit:
    """Ciò che si trattiene quando il cliente disdice o non si presenta.

    ``document`` è il documento fiscale che serve, se ne serve uno: per la
    caparra confirmatoria nessuno (la somma trattenuta è risarcimento, fuori
    campo IVA); per un acconto trattenuto come penale, la nota di credito o il
    reso dell'acconto, perché l'operazione è venuta meno (art. 26 c.2 DPR
    633/72) e la penale non è base imponibile (art. 15 c.1 n.1).
    """

    number: str
    date: _date
    deposit_number: str
    deposit_date: _date
    amount: Decimal
    kind: DepositKind
    out_of_scope: bool
    document: Invoice | CommercialDocument | None = None
    reason: str | None = None
    currency: str = "EUR"


def collect_deposit(deposit: Deposit, *, sale: Any = None, number: str | None = None,
                    date: _date | None = None,
                    **kwargs: Any) -> Invoice | CommercialDocument | None:
    """Il documento fiscale da emettere quando si **incassa** ``deposit``.

    * Caparra confirmatoria: ``None``. Non è un corrispettivo; basta la ricevuta
      (:func:`deposit_lines`), che non va al registratore né a SdI.
    * Acconto, o caparra che è anche acconto: il documento dell'acconto, con
      l'IVA, ripartito sulle aliquote di ``sale`` —
      :func:`~einvoice.commerce.advance_invoice` (TD02) se ``sale`` è un
      preventivo, una pro forma o una fattura; il documento commerciale
      :func:`~einvoice.commerce.advance_receipt` se è uno scontrino (o le sue
      righe). ``number`` e ``date`` sono quelli del documento fiscale; la data,
      se omessa, è quella dell'incasso. ``kwargs`` passa al costruttore
      (``payments=``, ``merchant=``, …).
    """
    from .commerce import advance_invoice, advance_receipt
    from .documents import ProForma, Quote

    deposit.validate()
    if not deposit.kind.taxed_on_payment:
        return None
    if sale is None or number is None:
        raise ValidationError(
            "Acconto: per documentarlo servono la vendita a cui si riferisce (sale=) e il "
            "numero del documento (number=)")
    when = date or deposit.date
    if isinstance(sale, (Quote, ProForma, Invoice)):
        return advance_invoice(sale, number=number, date=when, amount=deposit.amount, **kwargs)
    if isinstance(sale, CommercialDocument) or (
            isinstance(sale, Sequence) and all(isinstance(x, LineItem) for x in sale)):
        if deposit.method is not None and "payments" not in kwargs:
            kwargs["payments"] = [ReceiptPayment(deposit.method, deposit.amount,
                                                 reference=deposit.number)]
        return advance_receipt(sale, number=number, date=when, amount=deposit.amount,
                               reference=deposit.refers_to, **kwargs)
    raise TypeError(f"{type(sale).__name__}: non è una vendita da cui ricavare l'acconto")


def deposit_payment(deposit: Deposit) -> ReceiptPayment:
    """La tranche con cui la caparra entra nello scontrino del **saldo**.

    Al contratto definitivo la caparra confirmatoria è imputata al prezzo: lo
    scontrino (o la fattura) del saldo porta il prezzo intero, con l'IVA sul
    prezzo intero, e la caparra è una parte del pagamento, col mezzo con cui era
    stata versata. Per un acconto la strada è un'altra — l'acconto era già
    tassato: :func:`~einvoice.commerce.balance_receipt` o
    :func:`~einvoice.commerce.balance_invoice`.
    """
    if deposit.kind.taxed_on_payment:
        raise ValidationError(
            "Un acconto non si imputa come pagamento: è già stato tassato, si deduce nel "
            "saldo (balance_receipt o balance_invoice)")
    return ReceiptPayment(deposit.method or PosPaymentMethod.OTHER, deposit.amount,
                          reference=deposit.number)


def refund_deposit(deposit: Deposit, *, number: str, date: _date,
                   amount: Decimal | int | str | None = None,
                   method: PosPaymentMethod | str | None = None, doubled: bool = False,
                   reason: str | None = None,
                   already_refunded: Sequence[DepositRefund] = ()) -> DepositRefund:
    """La restituzione di una caparra confirmatoria: nessun documento fiscale.

    ``amount`` è la parte di caparra che torna (predefinita: tutto ciò che non
    è ancora tornato). Con ``doubled=True`` si restituisce anche altrettanto a
    titolo di risarcimento (art. 1385 c.2 c.c.). Le restituzioni precedenti
    vanno in ``already_refunded``: la somma di ciò che torna non supera mai la
    caparra.

    :raises ValidationError: un acconto (si rimborsa con la nota di credito o
        il reso del suo documento), un importo oltre ciò che resta, una data
        anteriore alla caparra.
    """
    deposit.validate()
    if deposit.kind.taxed_on_payment:
        raise ValidationError(
            "Un acconto si rimborsa attraverso il suo documento fiscale: refund() della "
            "fattura d'acconto o dello scontrino che l'ha incassato")
    if date < deposit.date:
        raise ValidationError(
            f"Restituzione del {date:%d/%m/%Y} anteriore alla caparra del "
            f"{deposit.date:%d/%m/%Y}")
    for previous in already_refunded:
        if previous.deposit_number != deposit.number or previous.deposit_date != deposit.date:
            raise ValidationError(
                f"La restituzione {previous.number} riguarda un'altra caparra")
    left = q2(deposit.amount - sum((r.returned for r in already_refunded), Decimal("0")))
    if left <= 0:
        raise ValidationError(f"La caparra {deposit.number} è già stata restituita per intero")
    returned = left if amount is None else q2(D(amount))
    if returned <= 0:
        raise ValidationError("Restituzione: l'importo deve essere positivo")
    if returned > left:
        raise ValidationError(
            f"Restituzione: {returned} supera ciò che resta della caparra ({left})")
    return DepositRefund(
        number=number, date=date, deposit_number=deposit.number, deposit_date=deposit.date,
        returned=returned, damages=returned if doubled else Decimal("0.00"),
        method=PosPaymentMethod(method) if method is not None else deposit.method,
        reason=reason, currency=deposit.currency)


def forfeit_deposit(deposit: Deposit, *, number: str, date: _date,
                    reason: str | None = None,
                    advance_document: Invoice | CommercialDocument | None = None,
                    treatment: Literal["penalty", "keep_taxed"] | None = None,
                    document_number: str | None = None,
                    already_credited: Sequence[Invoice] = ()) -> DepositForfeit:
    """La somma trattenuta per disdetta o mancata presentazione (no-show).

    * **Caparra confirmatoria**: la si trattiene come risarcimento; fuori campo
      IVA, nessun documento fiscale (Ris. 197/E/2007). ``treatment`` non serve.
    * **Acconto** (o caparra che è anche acconto): era già tassato, e la legge
      non dice da sola cosa diventa. ``treatment`` lo sceglie, esplicitamente:

      - ``"keep_taxed"`` — resta il corrispettivo che era: nessun documento;
      - ``"penalty"`` — l'operazione è venuta meno e la somma resta come
        penale: si storna l'acconto (nota di credito sulla fattura d'acconto,
        o reso dello scontrino d'acconto, ``advance_document``, col numero
        ``document_number``) e la penale è fuori dalla base imponibile (art. 15
        c.1 n.1 DPR 633/72). Nessun soldo torna al cliente: il documento di
        storno non porta pagamenti.
    """
    from .documents import credit_note_for

    deposit.validate()
    if date < deposit.date:
        raise ValidationError(
            f"Trattenuta del {date:%d/%m/%Y} anteriore alla caparra del {deposit.date:%d/%m/%Y}")
    fields: dict[str, Any] = {
        "number": number, "date": date, "deposit_number": deposit.number,
        "deposit_date": deposit.date, "amount": deposit.amount, "kind": deposit.kind,
        "reason": reason, "currency": deposit.currency,
    }
    if not deposit.kind.taxed_on_payment:
        return DepositForfeit(out_of_scope=True, **fields)
    if treatment not in ("penalty", "keep_taxed"):
        raise ValidationError(
            "Acconto trattenuto: scegliere treatment='penalty' (si storna l'acconto e la "
            "penale resta fuori campo) oppure treatment='keep_taxed' (resta corrispettivo)")
    if treatment == "keep_taxed":
        return DepositForfeit(out_of_scope=False, **fields)
    if advance_document is None or document_number is None:
        raise ValidationError(
            "Acconto trattenuto come penale: servono il documento dell'acconto "
            "(advance_document=) e il numero dello storno (document_number=)")
    document: Invoice | CommercialDocument
    if isinstance(advance_document, Invoice):
        document = credit_note_for(advance_document, number=document_number, date=date,
                                   reason=reason, already_credited=already_credited)
    else:
        # Un reso, non un annullo: l'acconto non era un errore, è venuta meno
        # l'operazione. Nessun pagamento: i soldi restano come penale.
        document = advance_document.return_document(number=document_number, date=date,
                                                     payments=[])
    return DepositForfeit(out_of_scope=True, document=document, **fields)


#: L'etichetta stampata di ogni tipo: l'acconto ha già la sua parola nel catalogo.
_KIND_LABEL = {
    DepositKind.CONFIRMATORY: "deposit.kind.confirmatory",
    DepositKind.ADVANCE: "doc.advance",
    DepositKind.CONFIRMATORY_ADVANCE: "deposit.kind.confirmatory_advance",
}


def deposit_lines(record: Deposit | DepositRefund | DepositForfeit, width: int = 42,
                  locale: str | None = None, *, merchant: str = "",
                  merchant_details: Sequence[str] = ()) -> list[str]:
    """La ricevuta non fiscale di una caparra: incasso, restituzione o trattenuta.

    Dice cosa è (caparra confirmatoria, acconto), quanto, e che **non** è un
    documento fiscale. Per un acconto la ricevuta può accompagnare il documento
    fiscale, non sostituirlo.
    """
    if isinstance(record, Deposit):
        lang = normalize_locale(locale or record.locale or locale_for_country(record.country))
        merchant = merchant or record.merchant
        merchant_details = merchant_details or record.merchant_details
    else:
        lang = normalize_locale(locale) if locale else locale_for_country("IT")
    mark = number_marks(lang)[1]

    def t(key: str) -> str:
        return translate(key, lang)

    out: list[str] = []
    rule = "-" * width
    for heading in (merchant, *merchant_details):
        out.extend(centred(heading, width) if heading else [])
    if out:
        out.append(rule)
    if isinstance(record, Deposit):
        title, kind, amount = "deposit.receipt_title", record.kind, record.amount
        currency, number, day = record.currency, record.number, record.date
    elif isinstance(record, DepositRefund):
        title, kind, amount = "deposit.refund_title", DepositKind.CONFIRMATORY, record.amount
        currency, number, day = record.currency, record.number, record.date
    else:
        title, kind, amount = "deposit.forfeit_title", record.kind, record.amount
        currency, number, day = record.currency, record.number, record.date
    for key in (title, _KIND_LABEL[kind], "receipt.not_fiscal"):
        out.extend(centred(t(key), width))
    out.append(rule)
    if isinstance(record, Deposit):
        if record.refers_to:
            out.append(row(t("receipt.reference"), record.refers_to, width))
        if record.payer:
            out.append(record.payer[:width])
    else:
        out.append(row(t("receipt.reference"),
                        f"{record.deposit_number} {record.deposit_date:%d/%m/%Y}", width))
    out.append(row(t("doc.total"), f"{money(amount, mark)} {currency}", width))
    if isinstance(record, DepositRefund) and record.damages:
        out.append(row(t("deposit.damages"), money(record.damages, mark), width))
    method = getattr(record, "method", None)
    if method is not None:
        out.append(row(t(f"pos_method.{method.value}"), money(amount, mark), width))
    out.append(rule)
    out.append(row(f'{t("doc.number")} {number}', day.strftime("%d/%m/%Y"), width))
    return clean(out)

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
from dataclasses import dataclass, field, fields, replace
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from ._notice import notice
from .documents import (
    ProForma,
    Quote,
    _allocate_cents,
    _cites,
    _net_for_gross,
    _settle,
    credit_balance,
    credit_note_for,
)
from .documents import _money as _note_money
from .enums import DocumentType, PaymentMeans, VatNature
from .errors import ValidationError
from .i18n import locale_for_country, translate
from .models import Advisory, DocumentReference, Invoice, LineItem, Party, Payment, VatSummary
from .money import D, q2
from .pos import RT_FIELD_BY_POS, PosPaymentMethod, link_receipt, payment_means_for
from .receipt import CommercialDocument, ReceiptKind, ReceiptPayment

if TYPE_CHECKING:
    from .deposits import Deposit, DepositRefund

__all__ = [
    "advance_invoice",
    "balance_invoice",
    "advance_receipt",
    "balance_receipt",
    "debit_note_for",
    "invoice_from_receipt",
    "simplified_eligibility",
    "refund",
    "plan_refund",
    "Refund",
    "NumberFormat",
    "check_sequence",
    "Takings",
    "daily_takings",
    "RegisterRate",
    "RegisterTotals",
    "MEAL_VOUCHER_OPTION_RATE",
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
                    number: str, date: date, advance_credits: Sequence[Invoice] = (),
                    **overrides: Any) -> Invoice:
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

    ``advance_credits`` sono le note di credito emesse sugli acconti (un
    acconto restituito in tutto o in parte): si deduce solo ciò che dell'acconto
    resta, aliquota per aliquota, e un acconto stornato per intero non si
    deduce né si cita — per il cliente non c'è più.

    :raises ValidationError: un acconto che non è una fattura d'acconto, una
        nota che non cita nessuno degli acconti, o acconti che su un'aliquota
        superano ciò che il documento porta.
    """
    for note in advance_credits:
        if not any(_cites(note, advance) for advance in advances):
            raise ValidationError(
                f"Saldo: la nota {note.number} non cita nessuno degli acconti dedotti")
    if isinstance(document, Invoice):
        overrides.setdefault("document_type", DocumentType.INVOICE)
        known = {f.name for f in fields(Invoice)}
        for name in sorted(overrides.keys() - known):
            notice(f"Saldo: la fattura non ha il campo {name}, e il valore non finisce da nessuna parte")
        invoice = replace(copy.deepcopy(document), number=number, date=date,
                          **{name: value for name, value in overrides.items() if name in known})
    else:
        invoice = document.to_invoice(number=number, date=date, **overrides)

    #: Ciò che il documento vale per intero, prima di togliere gli acconti.
    whole = invoice.total_document()
    locale = locale_for_country(invoice.seller.country_code)
    deducted = Decimal("0")
    deductions: list[LineItem] = []
    for advance in advances:
        if advance.document_type not in (DocumentType.ADVANCE, DocumentType.ADVANCE_FEE):
            raise ValidationError(
                f"Saldo: la fattura {advance.number} è di tipo "
                f"{advance.document_type.value}, non una fattura d'acconto (TD02/TD03)")
        if advance.date > date:
            raise ValidationError(
                f"Saldo: l'acconto {advance.number} del {_date_text(advance.date)} è "
                f"successivo alla fattura di saldo ({_date_text(date)})")
        left = credit_balance(advance, [n for n in advance_credits if _cites(n, advance)])
        if left.fully_credited:
            continue
        label = translate("doc.advance_deduction", locale, number=advance.number,
                          date=_date_text(advance.date))
        reasons = {(s.vat_rate, s.nature): s.exemption_reason for s in advance.vat_summary()}
        for rate in left.rates:
            if rate.taxable == 0:
                continue
            deductions.append(LineItem(
                description=label, quantity=Decimal("-1"), unit_price=rate.taxable,
                vat_rate=rate.vat_rate, nature=rate.nature,
                exemption_reason=reasons.get((rate.vat_rate, rate.nature)) if rate.nature
                else None))
            invoice.lines.append(deductions[-1])
        invoice.references.append(DocumentReference("invoice", advance.number, advance.date))
        deducted += left.total

    # Every advance is split across the rates on its own, each share rounded to
    # the cent. Advances that together take the whole document (30% and then
    # the remaining 70%, an annual fee paid in instalments) can therefore have
    # taken a cent more than the document carries at one rate and a cent less
    # at another: one fully prepaid quote in five with two or more rates could
    # not be closed at all. That cent is already invoiced and cannot move; the
    # deduction at that rate stops at zero, and the cent of total it leaves goes
    # into the rounding below, like any other cent of drift.
    tolerance = Decimal("0.01") * max(len(advances), 1)
    for bucket in invoice.vat_summary():
        if bucket.taxable >= 0:
            continue
        excess = -bucket.taxable
        trimmable = next((ln for ln in reversed(deductions)
                          if ln.vat_rate == bucket.vat_rate and ln.nature == bucket.nature
                          and ln.unit_price >= excess), None)
        if excess > tolerance or trimmable is None:
            raise ValidationError(
                f"Saldo: gli acconti all'aliquota {bucket.vat_rate.normalize():f}% superano "
                "ciò che il documento porta a quell'aliquota — il saldo sarebbe negativo")
        trimmable.unit_price -= excess
        if trimmable.unit_price == 0:
            invoice.lines.remove(trimmable)
    owed = whole - deducted
    drift = owed - invoice.total_document()
    if drift and abs(drift) <= Decimal("0.05") * max(len(advances), 1):
        invoice.rounding = (invoice.rounding or Decimal("0")) + drift
    return invoice


def _sale_gross(sale: CommercialDocument | Sequence[LineItem]) -> dict[tuple[Decimal, VatNature | None], Decimal]:
    if isinstance(sale, CommercialDocument):
        return sale.gross_by_rate()
    return CommercialDocument(number="-", date=date.min, lines=list(sale)).gross_by_rate()


def _receipt_fields(sale: CommercialDocument | Sequence[LineItem]) -> dict[str, Any]:
    """Intestazione e paese dello scontrino da cui si parte, se è uno scontrino."""
    if not isinstance(sale, CommercialDocument):
        return {}
    return {"merchant": sale.merchant, "merchant_details": list(sale.merchant_details),
            "rt_serial": sale.rt_serial, "fiscal": sale.fiscal, "currency": sale.currency,
            "footer": list(sale.footer), "country": sale.country, "locale": sale.locale}


def _gross_lines(amounts: Mapping[tuple[Decimal, VatNature | None], Decimal],
                 label: str) -> list[LineItem]:
    """Una riga per aliquota, col lordo esatto: lo scontrino lo ristampa identico."""
    lines = []
    for (rate, nature), gross in amounts.items():
        if gross <= 0:
            continue
        text = label if len(amounts) == 1 else f"{label} ({rate.normalize():f}%)"
        lines.append(LineItem.from_gross(text, Decimal("1"), gross, rate, nature=nature))
    return lines


def advance_receipt(sale: CommercialDocument | Sequence[LineItem], *, number: str, date: date,
                    amount: Decimal | int | str | None = None,
                    percent: Decimal | int | str | None = None,
                    description: str | None = None,
                    payments: Sequence[ReceiptPayment] = (),
                    reference: str | None = None, **fields: Any) -> CommercialDocument:
    """Il documento commerciale dell'**acconto** incassato al banco.

    È la controparte di :func:`advance_invoice` per chi non chiede la fattura:
    la prenotazione di una cena, l'iscrizione a un corso. L'acconto è un
    corrispettivo pagato prima, e l'operazione si considera effettuata per
    quella parte alla data del pagamento (art. 6 c.4 DPR 633/72, dal 2027 art.
    24 c.4 del testo unico IVA): si documenta adesso, con l'IVA.

    ``sale`` è ciò che si venderà — il preconto, o le sue righe — e l'acconto
    è ripartito sulle sue aliquote in proporzione, al centesimo, con una riga
    per aliquota il cui lordo è esatto. ``reference`` (la prenotazione,
    l'ordine) finisce nella descrizione.
    """
    if (amount is None) == (percent is None):
        raise ValidationError("Acconto: indicare l'importo OPPURE la percentuale")
    gross_by_rate = _sale_gross(sale)
    ceiling = q2(sum(gross_by_rate.values(), Decimal("0")))
    gross = q2(D(amount)) if amount is not None else q2(ceiling * D(percent) / Decimal("100"))
    if gross <= 0:
        raise ValidationError("Acconto: l'importo deve essere positivo")
    if gross > ceiling:
        raise ValidationError(f"Acconto: {gross} supera il totale del conto ({ceiling})")
    keys = [k for k, v in gross_by_rate.items() if v > 0]
    shares = _allocate_cents(gross, [gross_by_rate[k] for k in keys])
    base = _receipt_fields(sale)
    locale = locale_for_country(base.get("country") or fields.get("country") or "IT")
    label = (description or "").strip() or translate("doc.advance", locale)
    if reference:
        label = f"{label} {reference}"
    base.update(fields)
    return CommercialDocument(number=number, date=date,
                              lines=_gross_lines(dict(zip(keys, shares, strict=True)), label),
                              payments=list(payments), **base)


def balance_receipt(sale: CommercialDocument | Sequence[LineItem],
                    advances: Sequence[CommercialDocument], *, number: str, date: date,
                    description: str | None = None,
                    payments: Sequence[ReceiptPayment] = (), **fields: Any) -> CommercialDocument:
    """Il documento commerciale del **saldo**: il conto meno gli acconti già battuti.

    Ogni acconto è già stato certificato, con la sua IVA, dal suo documento
    commerciale: il saldo porta solo ciò che resta, aliquota per aliquota, così
    che acconti più saldo ridiano il conto al centesimo e nessuna parte sia
    tassata due volte. Il dettaglio dei piatti resta sul preconto.

    :raises ValidationError: un acconto che non è una vendita, acconti che a
        un'aliquota superano il conto, o niente da saldare.
    """
    remaining = dict(_sale_gross(sale))
    for advance in advances:
        if advance.kind is not ReceiptKind.SALE:
            raise ValidationError(
                f"Saldo: il documento {advance.number} non è un documento di vendita")
        for key, gross in advance.gross_by_rate().items():
            remaining[key] = remaining.get(key, Decimal("0")) - gross
    for (rate, _nature), gross in remaining.items():
        if gross < 0:
            raise ValidationError(
                f"Saldo: gli acconti all'aliquota {rate.normalize():f}% superano il conto")
    if not any(gross > 0 for gross in remaining.values()):
        raise ValidationError("Saldo: gli acconti coprono già tutto il conto")
    base = _receipt_fields(sale)
    locale = locale_for_country(base.get("country") or fields.get("country") or "IT")
    label = (description or "").strip() or translate("doc.balance_line", locale)
    base.update(fields)
    return CommercialDocument(number=number, date=date,
                              lines=_gross_lines({k: q2(v) for k, v in remaining.items()}, label),
                              payments=list(payments), **base)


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

#: Il limite della fattura semplificata, IVA inclusa (art. 21-bis DPR 633/72; dal
#: 2027 art. 73 del testo unico IVA, D.Lgs. 10/2026).
SIMPLIFIED_LIMIT = Decimal("400")

#: Quanto può scostarsi, per aliquota, una fattura dal suo scontrino: i prezzi IVA
#: inclusa scorporati danno qualche centesimo, mai di più.
_CENTS_PER_RATE = Decimal("0.05")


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
    if abs(drift) > _CENTS_PER_RATE * max(len(invoice.vat_summary()), 1):
        raise ValidationError(
            f"Fattura da scontrino: il documento commerciale è di {receipt.total()}, la "
            f"fattura con i campi indicati è di {invoice.total_document()}. Le due cifre "
            "descrivono lo stesso incasso e devono coincidere")
    if drift:
        # Un centesimo, quasi sempre: ed è quello che non tornerebbe alla
        # chiusura se la fattura dicesse un totale diverso dallo scontrino.
        invoice.rounding = (invoice.rounding or Decimal("0")) + drift
    return link_receipt(invoice, receipt.reference())


# ── rimborsi ──────────────────────────────────────────────────────────────


@dataclass
class Refund:
    """Un rimborso: il documento che lo giustifica, i soldi, e come tornano.

    ``document`` è il documento fiscale — una nota di credito o un documento
    commerciale di reso o di annullo — oppure ``None`` quando non ne serve
    nessuno: la caparra confirmatoria restituita non era un corrispettivo, e
    allora c'è solo ``record``, la ricevuta della restituzione.

    ``method`` è il mezzo con cui i soldi tornano. Sullo scontrino di reso
    diventa il pagamento del documento; su una nota di credito non si scrive —
    la nota è uno storno, non un incasso — e resta qui per la cassa e per la
    contabilità di chi incorpora il pacchetto.
    """

    document: Invoice | CommercialDocument | None
    record: DepositRefund | None
    amount: Decimal
    method: PosPaymentMethod | None = None

    @property
    def fiscal(self) -> bool:
        """Se il rimborso passa da un documento fiscale."""
        return self.document is not None

    @property
    def kind(self) -> str:
        """``credit_note``, ``return``, ``void`` o ``deposit_refund``."""
        if isinstance(self.document, Invoice):
            return "credit_note"
        if isinstance(self.document, CommercialDocument):
            return self.document.kind.value
        return "deposit_refund"


def _paid_cap(paid: Decimal | int | str | None, before: Decimal, now: Decimal) -> None:
    if paid is None:
        return
    cap = q2(D(paid))
    if q2(before + now) > cap:
        raise ValidationError(
            f"Rimborso: {q2(now)} oltre ai {q2(before)} già restituiti supera il pagato ({cap})")


def plan_refund(original: Invoice | CommercialDocument | Deposit, *, number: str, date: date,
                amount: Decimal | int | str | None = None,
                lines: Mapping[int, Decimal | int | str] | None = None,
                reason: str | None = None, void: bool = False,
                method: PosPaymentMethod | str | None = None,
                already_refunded: Sequence[Invoice | CommercialDocument | DepositRefund] = (),
                already_returned: Sequence[CommercialDocument] = (),
                paid: Decimal | int | str | None = None,
                doubled: bool = False) -> Refund:
    """Il rimborso di ``original``, col documento giusto scelto da sé.

    * **Fattura** (anche d'acconto, TD02/TD03, e semplificata): una nota di
      credito — TD04, o TD08 sulla semplificata — intera, per righe o per
      importo, vedi :func:`~einvoice.documents.credit_note_for`. Le note già
      emesse vanno in ``already_refunded``: la nuova non porta mai la somma
      delle note oltre la fattura, in soldi, per aliquota o per riga.
    * **Scontrino**: un documento commerciale di reso — per righe, oppure tutto
      ciò che resta da rendere — o di annullo con ``void=True``. I resi
      precedenti vanno in ``already_refunded`` (o, come prima, in
      ``already_returned``). Un documento già reso in parte non si annulla: si
      rende il resto.
    * **Caparra confirmatoria** (:class:`~einvoice.deposits.Deposit`): nessun
      documento fiscale, perché la caparra non era un corrispettivo
      (Risoluzione AdE 197/E del 1° agosto 2007); solo la ricevuta della
      restituzione (:class:`~einvoice.deposits.DepositRefund`), anche al
      doppio con ``doubled=True``. Un **acconto** invece si rimborsa attraverso
      il suo documento: la fattura d'acconto o lo scontrino che l'ha incassato.

    ``paid`` è quanto il cliente ha davvero versato, quando è meno del
    documento: i rimborsi, sommati, non lo superano.

    :raises ValidationError: ciò che il documento non permette (più del
        residuo, righe che non ci sono, un annullo dopo un reso, un acconto
        passato come caparra, …).
    """
    from . import deposits as _deposits

    chosen = PosPaymentMethod(method) if method is not None else None
    if isinstance(original, Invoice):
        if void:
            raise ValidationError(
                "Una fattura non si annulla: la si storna con una nota di credito")
        notes = []
        for previous in already_refunded:
            if not isinstance(previous, Invoice):
                raise ValidationError(
                    "Rimborso di una fattura: i rimborsi precedenti sono le sue note di credito")
            notes.append(previous)
        note = credit_note_for(
            original, number=number, date=date,
            amount=D(amount) if amount is not None else None,
            lines={int(i): D(q) for i, q in lines.items()} if lines is not None else None,
            reason=reason, already_credited=notes)
        money = _note_money(note)
        before = sum((_note_money(n) for n in notes if n.document_type.is_credit_note),
                     Decimal("0"))
        _paid_cap(paid, before, money)
        return Refund(note, None, money, chosen)

    if isinstance(original, CommercialDocument):
        if amount is not None:
            raise ValidationError(
                "Rimborso di uno scontrino per importo: un documento di reso elenca la "
                "merce che torna — indicare le righe (lines=), o annullare il documento")
        previous_docs = list(already_returned)
        for previous in already_refunded:
            if not isinstance(previous, CommercialDocument):
                raise ValidationError(
                    "Rimborso di uno scontrino: i rimborsi precedenti sono i suoi resi e annulli")
            previous_docs.append(previous)
        reversals = [d for d in previous_docs if d.kind.reverses]
        if void:
            if reversals:
                raise ValidationError(
                    "Il documento è già stato reso in tutto o in parte: non si annulla, si "
                    "rende ciò che resta")
            document = original.void_document(
                number=number, date=date,
                payments=[ReceiptPayment(chosen, original.total())] if chosen else None)
        else:
            document = original.return_document(number=number, date=date, lines=lines,
                                                already_returned=reversals)
            if chosen is not None:
                document.payments = [ReceiptPayment(chosen, document.total())]
        before = sum((d.total() for d in reversals), Decimal("0"))
        _paid_cap(paid, before, document.total())
        return Refund(document, None, document.total(), chosen)

    if isinstance(original, _deposits.Deposit):
        records = []
        for previous in already_refunded:
            if not isinstance(previous, _deposits.DepositRefund):
                raise ValidationError(
                    "Restituzione di una caparra: i rimborsi precedenti sono le sue ricevute "
                    "di restituzione")
            records.append(previous)
        record = _deposits.refund_deposit(original, number=number, date=date,
                                amount=amount, method=chosen, doubled=doubled,
                                reason=reason, already_refunded=records)
        _paid_cap(paid, sum((r.amount for r in records), Decimal("0")), record.amount)
        return Refund(None, record, record.amount, record.method)

    raise TypeError(f"{type(original).__name__}: non è un documento che si rimborsa")


def refund(original: Invoice | CommercialDocument | Deposit, *, number: str, date: date,
           amount: Decimal | int | str | None = None,
           lines: Mapping[int, Decimal | int | str] | None = None,
           reason: str | None = None, void: bool = False,
           method: PosPaymentMethod | str | None = None,
           already_returned: Sequence[CommercialDocument] = (),
           already_refunded: Sequence[Invoice | CommercialDocument | DepositRefund] = (),
           paid: Decimal | int | str | None = None,
           doubled: bool = False) -> Invoice | CommercialDocument | DepositRefund:
    """Il documento che serve per restituire dei soldi.

    Un rimborso non è un movimento di cassa: è un documento, e quale dipende da
    cosa si era emesso. È :func:`plan_refund` che restituisce solo il documento:
    una nota di credito (TD04, TD08 su una semplificata), un documento
    commerciale di reso o di annullo, oppure — per la caparra confirmatoria,
    che non era un corrispettivo — la ricevuta non fiscale della restituzione.

    ``method`` è il mezzo con cui i soldi tornano: sullo scontrino diventa il
    pagamento del reso (senza, lo aggiunge la cassa); per sapere il mezzo anche
    quando il documento è una nota di credito, usare :func:`plan_refund`.
    """
    plan = plan_refund(original, number=number, date=date, amount=amount, lines=lines,
                       reason=reason, void=void, method=method,
                       already_refunded=already_refunded, already_returned=already_returned,
                       paid=paid, doubled=doubled)
    if plan.document is not None:
        return plan.document
    if plan.record is None:  # pragma: no cover - plan_refund dà sempre l'uno o l'altro
        raise ValidationError("Rimborso senza documento né ricevuta")
    return plan.record


# ── numerazione ───────────────────────────────────────────────────────────

_PLACEHOLDER = re.compile(r"\{(seq|year|yy|prefix)(?::(\d{1,6}))?\}")
#: ``Numero`` in FatturaPA: String20.
_NUMBER_LENGTH = 20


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

    def __post_init__(self) -> None:
        names = [m.group(1) for m in _PLACEHOLDER.finditer(self.pattern)]
        if "seq" not in names or len(names) != len(set(names)):
            raise ValidationError(
                "Forma dei numeri: serve {seq} una volta, e nessun segnaposto due volte")
        if set(_PLACEHOLDER.sub("", self.pattern)) & set("{}"):
            raise ValidationError(
                "Forma dei numeri: i segnaposto sono {seq}, {seq:4}, {year}, {yy} e {prefix}")
        if any(int(m.group(2) or 0) > _NUMBER_LENGTH for m in _PLACEHOLDER.finditer(self.pattern)):
            raise ValidationError(
                f"Forma dei numeri: al massimo {_NUMBER_LENGTH} cifre per il progressivo")

    def format(self, seq: int, year: int) -> str:
        if seq < 1:
            raise ValidationError("Il progressivo parte da 1")

        def fill(match: re.Match[str]) -> str:
            name, width = match.group(1), int(match.group(2) or 0)
            value = {"seq": str(seq), "year": str(year), "yy": f"{year % 100:02d}",
                     "prefix": self.prefix}[name]
            return value.zfill(width) if name == "seq" else value

        number = _PLACEHOLDER.sub(fill, self.pattern)
        if len(number) > _NUMBER_LENGTH or not all(" " <= ch <= "~" for ch in number):
            raise ValidationError(
                f"Numero '{number}': al massimo {_NUMBER_LENGTH} caratteri ASCII stampabili")
        return number

    def _regex(self) -> re.Pattern[str]:
        parts: list[str] = []
        cursor = 0
        for match in _PLACEHOLDER.finditer(self.pattern):
            parts.append(re.escape(self.pattern[cursor:match.start()]))
            name = match.group(1)
            parts.append({"seq": rf"(?P<seq>[0-9]{{1,{_NUMBER_LENGTH}}})",
                          "year": r"(?P<year>[0-9]{4})", "yy": r"(?P<yy>[0-9]{2})",
                          "prefix": re.escape(self.prefix)}[name])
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


def _missing(ordered: Sequence[int], limit: int) -> list[int]:
    """I primi ``limit`` numeri che mancano, da 1 all'ultimo di ``ordered``."""
    out: list[int] = []
    previous = 0
    for number in ordered:
        out.extend(range(previous + 1, min(number, previous + 1 + limit - len(out))))
        if len(out) == limit:
            break
        previous = number
    return out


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
        missing = _missing(sorted(seen), 11)
        if missing:
            shown = ", ".join(map(str, missing[:10])) + ("…" if len(missing) > 10 else "")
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

#: Con l'«opzione per i buoni pasto» del registratore i buoni si accettano
#: solo su operazioni a questa aliquota, e il loro valore al netto dell'IVA va
#: nel ``NonRiscossoServizi`` del suo riepilogo, con ``RifNormativo``
#: ``TICKET`` (Specifiche tecniche RT v11.2, §2.7.1, verificate l'8/12/2026).
MEAL_VOUCHER_OPTION_RATE = Decimal("10")


@dataclass(frozen=True)
class RegisterRate:
    """Un blocco ``Riepilogo`` dei corrispettivi giornalieri, per aliquota o natura.

    I nomi dei campi sono quelli dell'«Allegato – Tipi Dati per i
    Corrispettivi» 7.1 dell'Agenzia delle Entrate: tutti **al netto dell'IVA**,
    come il tracciato li vuole (4.1.6–4.1.14).

    ``taxable`` è l'``ImportoParziale``: il venduto meno resi, annulli, beni in
    sospeso (acconti e buoni monouso già tassati), servizi non riscossi e non
    riscosso seguito da fattura; l'omaggio ci resta dentro. ``tax`` è
    l'``Imposta`` calcolata su quell'importo, come dice il campo 4.1.1.2 — non
    la somma degli scorpori stampati sugli scontrini, che è
    :attr:`Takings.vat`. ``amount`` è l'``Ammontare``, la somma dei campi da
    4.1.6 a 4.1.13 (``TotaleDaFattureRT`` e ``NonRiscossoDCRaSSN`` qui sono
    sempre zero: il pacchetto non emette fatture dal registratore né distinte
    per il SSN).
    """

    vat_rate: Decimal
    nature: VatNature | None
    taxable: Decimal
    returns: Decimal = Decimal("0.00")
    voids: Decimal = Decimal("0.00")
    goods_pending: Decimal = Decimal("0.00")
    not_collected_services: Decimal = Decimal("0.00")
    not_collected_invoiced: Decimal = Decimal("0.00")
    gifts: Decimal = Decimal("0.00")
    #: ``RifNormativo``: ``TICKET`` quando i buoni pasto sono nel non riscosso.
    legal_reference: str | None = None

    @property
    def tax(self) -> Decimal:
        if self.nature is not None:
            return Decimal("0.00")
        return q2(self.taxable * self.vat_rate / Decimal("100"))

    @property
    def amount(self) -> Decimal:
        return q2(self.taxable + self.returns + self.voids + self.goods_pending
                  + self.not_collected_services + self.not_collected_invoiced)

    def to_dict(self) -> dict[str, Any]:
        return {
            "vat_rate": f"{self.vat_rate:.2f}", "nature": self.nature.value if self.nature else None,
            "Ammontare": f"{self.amount:.2f}", "ImportoParziale": f"{self.taxable:.2f}",
            "Imposta": f"{self.tax:.2f}", "TotaleAmmontareResi": f"{self.returns:.2f}",
            "TotaleAmmontareAnnulli": f"{self.voids:.2f}",
            "BeniInSospeso": f"{self.goods_pending:.2f}",
            "NonRiscossoServizi": f"{self.not_collected_services:.2f}",
            "NonRiscossoFatture": f"{self.not_collected_invoiced:.2f}",
            "NonRiscossoOmaggio": f"{self.gifts:.2f}", "RifNormativo": self.legal_reference,
        }


@dataclass(frozen=True)
class RegisterTotals:
    """Il blocco ``Totali`` dei corrispettivi giornalieri, e i riepiloghi.

    Gli importi dei pagamenti sono **al lordo dell'IVA** (4.2.2–4.2.5) e
    riguardano i documenti di vendita: come il registratore conti i soldi
    restituiti con un reso le specifiche non lo dicono, e il pacchetto non lo
    inventa — i rimborsi stanno in :attr:`Takings.payments`. ``cheques`` non ha
    un campo nel tracciato XML: il documento di chiusura lo stampa come «Totale
    Assegni» (ST RT v11.2, §2.7.1). Le mance non ci sono: non sono
    corrispettivo.
    """

    documents: int
    cash: Decimal
    electronic: Decimal
    discount_at_payment: Decimal
    tickets: Decimal
    ticket_count: int
    cheques: Decimal
    rates: tuple[RegisterRate, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "NumeroDocCommerciali": self.documents,
            "PagatoContanti": f"{self.cash:.2f}", "PagatoElettronico": f"{self.electronic:.2f}",
            "ScontoApagare": f"{self.discount_at_payment:.2f}",
            "PagatoTicket": f"{self.tickets:.2f}", "NumeroTicket": self.ticket_count,
            "cheques": f"{self.cheques:.2f}",
            "Riepilogo": [r.to_dict() for r in self.rates],
        }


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
    #: L'incassato per mezzo di pagamento, già al netto dei rimborsi, **mance
    #: comprese**: sono soldi entrati da quel mezzo.
    payments: dict[str, Decimal] = field(default_factory=dict)
    #: Le mance per mezzo di pagamento, fuori dai corrispettivi.
    tips: dict[str, Decimal] = field(default_factory=dict)
    #: I dati dei corrispettivi giornalieri come li trasmette il registratore.
    register: RegisterTotals | None = None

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
    def tips_total(self) -> Decimal:
        """Le mance del periodo: soldi incassati che non sono corrispettivo."""
        return q2(sum(self.tips.values(), Decimal("0")))

    @property
    def not_collected(self) -> Decimal:
        """Venduto e non ancora incassato («non riscosso»)."""
        return self.payments.get(PosPaymentMethod.NOT_COLLECTED.value, Decimal("0.00"))

    @property
    def uncollected(self) -> Decimal:
        """Tutto ciò che ha chiuso un conto senza un incasso del giorno: non
        riscosso di ogni tipo, omaggi, sconti a pagare, buoni e acconti."""
        return q2(sum((amount for name, amount in self.payments.items()
                       if not PosPaymentMethod(name).collected), Decimal("0")))

    @property
    def collected(self) -> Decimal:
        """I soldi del giorno (e i buoni pasto da fatturare), mance comprese."""
        return q2(sum((amount for name, amount in self.payments.items()
                       if PosPaymentMethod(name).collected), Decimal("0")))

    @property
    def cash(self) -> Decimal:
        """Ciò che deve esserci nel cassetto, fondo cassa escluso (mance in
        contanti comprese, finché non vengono consegnate al personale)."""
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
            "tips": {k: f"{v:.2f}" for k, v in self.tips.items()},
            "tips_total": f"{self.tips_total:.2f}",
            "register": self.register.to_dict() if self.register is not None else None,
        }


_Key = tuple[Decimal, VatNature | None]


def _tranche_by_rate(doc: CommercialDocument, payment: ReceiptPayment,
                     gross: dict[_Key, Decimal], meal_voucher_option: bool) -> dict[_Key, Decimal]:
    """Una tranche ripartita sulle aliquote dello scontrino, al centesimo.

    Sull'aliquota indicata dalla tranche (``vat_rate``) quando lo scontrino ce
    l'ha; per i buoni pasto, con l'opzione del registratore, sul 10%; sennò in
    proporzione al lordo di ogni aliquota. Mai oltre il lordo dell'aliquota:
    un buono che supera ciò che paga non toglie imponibile che non c'è.
    """
    keys = [k for k, value in gross.items() if value > 0]
    if not keys:
        return {}
    wanted: Decimal | None = payment.vat_rate
    if wanted is None and meal_voucher_option and payment.method is PosPaymentMethod.MEAL_VOUCHER:
        wanted = MEAL_VOUCHER_OPTION_RATE
    if wanted is not None:
        pinned = [k for k in keys if q2(k[0]) == q2(wanted)]
        keys = pinned or keys
    amount = min(q2(payment.amount), q2(sum((gross[k] for k in keys), Decimal("0"))))
    shares = _allocate_cents(amount, [gross[k] for k in keys])
    return {k: min(share, gross[k]) for k, share in zip(keys, shares, strict=True)}


def _net(gross: Decimal, key: _Key) -> Decimal:
    rate, nature = key
    if nature is not None or rate == 0:
        return q2(gross)
    return q2(gross / (Decimal("1") + rate / Decimal("100")))


def _register(documents: Sequence[CommercialDocument], meal_voucher_option: bool) -> RegisterTotals:
    fields = ("taxable", "returns", "voids", "goods_pending", "not_collected_services",
              "not_collected_invoiced", "gifts")
    rates: dict[_Key, dict[str, Decimal]] = {}
    tickets_flag: set[_Key] = set()
    totals = {"cash": Decimal("0"), "electronic": Decimal("0"), "discount": Decimal("0"),
              "tickets": Decimal("0"), "cheques": Decimal("0")}
    ticket_count = 0
    exclusion = {
        PosPaymentMethod.SINGLE_PURPOSE_VOUCHER: "goods_pending",
        PosPaymentMethod.ADVANCE_PAID: "goods_pending",
        PosPaymentMethod.NOT_COLLECTED_SERVICES: "not_collected_services",
        PosPaymentMethod.NOT_COLLECTED_INVOICED: "not_collected_invoiced",
    }
    for doc in documents:
        nets = {(s.vat_rate, s.nature): s.taxable for s in doc.vat_summary()}
        for key in nets:
            rates.setdefault(key, dict.fromkeys(fields, Decimal("0")))
        if doc.kind is ReceiptKind.RETURN:
            for key, net in nets.items():
                rates[key]["returns"] += net
                rates[key]["taxable"] -= net
            continue
        if doc.kind is ReceiptKind.VOID:
            for key, net in nets.items():
                rates[key]["voids"] += net
                rates[key]["taxable"] -= net
            continue
        gross = doc.gross_by_rate()
        excluded: dict[_Key, Decimal] = dict.fromkeys(nets, Decimal("0"))
        for payment in doc.payments:
            field_name = RT_FIELD_BY_POS.get(payment.method)
            method = payment.method
            if field_name == "PagatoContanti":
                totals["cash"] += payment.amount
            elif field_name == "PagatoElettronico":
                totals["electronic"] += payment.amount
            elif field_name == "ScontoApagare":
                totals["discount"] += payment.amount
            elif field_name == "PagatoTicket":
                totals["tickets"] += payment.amount
                ticket_count += payment.count or 0
            elif method in (PosPaymentMethod.CHEQUE, PosPaymentMethod.BANKERS_DRAFT):
                totals["cheques"] += payment.amount
            target = exclusion.get(method)
            if method is PosPaymentMethod.MEAL_VOUCHER and meal_voucher_option:
                target = "not_collected_services"
            if method is PosPaymentMethod.GIFT:
                target = "gifts"
            if target is None:
                continue
            for key, share in _tranche_by_rate(doc, payment, gross, meal_voucher_option).items():
                net = min(_net(share, key), nets[key] - excluded[key]) if target != "gifts" \
                    else min(_net(share, key), nets[key])
                if net <= 0:
                    continue
                rates[key][target] += net
                if target != "gifts":
                    excluded[key] += net
                if method is PosPaymentMethod.MEAL_VOUCHER:
                    tickets_flag.add(key)
        totals["cash"] -= doc.change()
        for key, net in nets.items():
            rates[key]["taxable"] += net - excluded[key]
    return RegisterTotals(
        documents=len(documents), cash=q2(totals["cash"]), electronic=q2(totals["electronic"]),
        discount_at_payment=q2(totals["discount"]), tickets=q2(totals["tickets"]),
        ticket_count=ticket_count, cheques=q2(totals["cheques"]),
        rates=tuple(RegisterRate(
            vat_rate=rate, nature=nature,
            **{name: q2(value) for name, value in values.items()},
            legal_reference="TICKET" if (rate, nature) in tickets_flag else None,
        ) for (rate, nature), values in rates.items()),
    )


def daily_takings(documents: Iterable[CommercialDocument], *,
                  meal_voucher_option: bool = False) -> Takings:
    """Gli incassi di una giornata (o di un turno) dai suoi documenti.

    È la chiusura di cassa fatta coi numeri dei documenti stessi: lo scorporo è
    quello di ogni scontrino, sommato — non un nuovo scorporo sul totale del
    giorno, che darebbe un'imposta diversa di qualche centesimo da quella
    stampata ai clienti. I resi e gli annulli tolgono dalla loro aliquota e dal
    mezzo di pagamento con cui i soldi sono tornati.

    Il resto dato al cliente è tolto dal contante: nel cassetto restano i soldi
    della vendita, non quelli che il cliente ha allungato. Le **mance** entrano
    nei pagamenti del loro mezzo (sono soldi incassati) e in :attr:`Takings.tips`,
    mai nel totale né nell'IVA.

    :attr:`Takings.register` sono gli stessi documenti come li riepiloga il
    registratore telematico nei corrispettivi giornalieri: per aliquota, con il
    non riscosso distinto in beni, servizi e fatture, gli omaggi, i beni in
    sospeso (acconti e buoni monouso), e nei totali contanti, elettronico,
    sconto a pagare (buoni multiuso compresi) e buoni pasto. Con
    ``meal_voucher_option=True`` — l'opzione per i buoni pasto delle specifiche
    RT v11.2 — il valore netto dei buoni esce dall'imponibile del 10% e va nel
    non riscosso servizi con riferimento ``TICKET``.
    """
    docs = list(documents)
    out = Takings()
    buckets: dict[tuple, list] = {}
    order: list[tuple] = []
    for doc in docs:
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
        for tip in doc.tips:
            name = tip.method.value
            out.payments[name] = out.payments.get(name, Decimal("0.00")) + tip.amount
            out.tips[name] = out.tips.get(name, Decimal("0.00")) + tip.amount
        change = doc.change()
        if change:
            cash = PosPaymentMethod.CASH.value
            out.payments[cash] = out.payments.get(cash, Decimal("0.00")) - change
    out.vat = [VatSummary(rate, q2(buckets[(rate, nature)][0]), q2(buckets[(rate, nature)][1]),
                          nature) for rate, nature in order]
    out.gross_sales, out.returned, out.voided = (
        q2(out.gross_sales), q2(out.returned), q2(out.voided))
    out.payments = {name: q2(value) for name, value in out.payments.items()}
    out.tips = {name: q2(value) for name, value in out.tips.items()}
    out.register = _register(docs, meal_voucher_option)
    return out
